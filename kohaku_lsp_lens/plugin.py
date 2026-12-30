import asyncio
import shlex
from pathlib import Path
from typing import cast

from kohakuterrarium.llm.message import TextPart
from kohakuterrarium.modules.plugin.base import (
    BasePlugin,
    PluginBlockError,
    PluginContext,
)
from kohakuterrarium.modules.tool.base import BaseTool, ToolContext, ToolResult

from .access import agent_target, edit_target, host_checks_allowed
from .broker import BROKER, Binding, incomplete
from .models import DiagnosticItem, LensSettings
from .runners import LANG, Check, resolve_target
from .tools import DOCS, LensTool


def commit_directories(command: str) -> list[list[str]]:
    """Return the ordered -C operands of each literal Git commit command."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return []
    targets = []
    head = True
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word and all(c in ";&|()\n" for c in word):
            head = True
            continue
        if not head:
            continue
        if word in {"command", "exec", "env", "!", "then", "do", "else"} or (
            "=" in word and word.split("=", 1)[0].isidentifier()
        ):
            continue
        head = False
        if word.replace("\\", "/").rsplit("/", 1)[-1].lower() not in {"git", "git.exe"}:
            continue
        directories = []
        while index < len(words) and words[index].startswith("-"):
            flag = words[index]
            if flag == "-C" and index + 1 < len(words):
                directories.append(words[index + 1])
            elif flag.startswith("-C") and len(flag) > 2:
                directories.append(flag[2:])
            index += (
                2
                if flag
                in {
                    "-C",
                    "-c",
                    "--git-dir",
                    "--work-tree",
                    "--namespace",
                    "--config-env",
                }
                else 1
            )
        if index < len(words) and words[index] == "commit":
            targets.append(directories)
    return targets


def git_workspace(root: Path) -> Path:
    return next((p for p in (root, *root.parents) if (p / ".git").exists()), root)


def _commit_roots(
    root: Path, command: str, roots: set[Path], ceiling: Path | None
) -> tuple[set[Path], set[Path]]:
    selected: set[Path] = set()
    explicit: set[Path] = set()
    for directories in commit_directories(command):
        if not directories:
            selected.update(roots)
            continue
        target = root
        for value in directories:
            target = target / Path(value).expanduser()
        if ceiling is not None and not target.resolve().is_relative_to(ceiling.resolve()):
            continue
        if not target.is_dir():
            if any("$" in value or "`" in value for value in directories):
                selected.update(roots)
            continue
        project, _ = resolve_target(root, str(target))
        repo = git_workspace(project)
        selected.update(path for path in roots if git_workspace(path) == repo)
        explicit.add(project)
    return selected, explicit


def render(d: DiagnosticItem) -> str:
    return (
        f"{d.path}:{d.line}:{d.column} [{d.source}/{d.code}] {d.message.replace(chr(10), ' ')}"
        + (f"\n  {d.line_text.strip()}" if d.line_text.strip() else "")
    )


class LspLensPlugin(BasePlugin):
    name = "lsp_lens"
    description = (
        "Automatic edit-time diagnostics, commit guard, and lean symbol navigation."
    )
    doc_prefix = "lsp"

    def __init__(self, **options):
        super().__init__()
        self.options = LensSettings.model_validate(options).model_dump(exclude_unset=True)
        self.context: PluginContext | None = None
        self.binding: Binding | None = None
        self.pending: dict[object, tuple[Binding, Path, Check] | str] = {}
        self.bindings: set[Binding] = set()
        self._disabled_roots: set[Path] = set()
        self._cleanups: set[asyncio.Task[None]] = set()
        self._lifecycle = 0

    def options_for_child(
        self, configured: dict, working_dir: str, *, active: bool
    ) -> dict | None:
        if not active:
            return None
        overrides = {k: self.options[k] for k in self.option_schema() if k in self.options}
        return {**configured, **overrides} if overrides else None

    @classmethod
    def option_schema(cls) -> dict:
        return {
            "auto_diagnostics": {
                "type": "boolean",
                "default": True,
                "doc": "Check write and multi_edit automatically",
            },
            "commit_guard": {
                "type": "boolean",
                "default": True,
                "doc": "Stop commits with outstanding errors introduced by this session",
            },
            "timeout_ms": {
                "type": "integer",
                "default": 10000,
                "minimum": 500,
                "maximum": 30000,
                "doc": "Per-file diagnostic timeout",
            },
        }

    def contribute_tools(self) -> list[BaseTool]:
        tools: list[BaseTool] = []
        for name in DOCS:
            tool = cast(LensTool, LensTool(name))
            tool.bind_project = self._attach
            tool.lifecycle = lambda: self._lifecycle
            tools.append(tool)
        return tools

    def doc_topics(self, context: PluginContext | None) -> list[str]:
        return list(DOCS)

    def doc_topic(self, topic: str, context: PluginContext | None) -> str | None:
        return DOCS.get(topic)

    def get_prompt_content(self, context: PluginContext) -> str:
        return (
            "LSP Lens is active globally across all local directories and repositories. "
            "Before reading large code files (>150 lines), call lsp_outline(path) and lsp_read_symbol(path, symbol) "
            "to inspect exact symbols with minimal tokens. After editing or before finishing a task, call "
            "lsp_diagnostics(paths=[...]) on the target file or repository root. Use lsp_navigation to find "
            "definitions or references, lsp_rename for a workspace rename, and lsp_format for a single file. "
            "Preview edits with apply=false and read affected files before apply=true. "
            "Fix STOP errors before committing."
        )

    def _attach(self, root: Path, tool_context: ToolContext | None) -> Binding:
        if self.context is None:
            raise ValueError("LSP Lens is not active")
        c = self.context
        host = c.host_agent
        session = str(
            getattr(getattr(tool_context, "session", None), "session_id", "")
            or getattr(
                getattr(getattr(tool_context, "agent", None), "session_store", None),
                "session_id",
                "",
            )
            or getattr(getattr(host, "session_store", None), "session_id", "")
            or c.session_id
            or f"local:{id(host or self)}"
        )
        binding = BROKER.register(
            self,
            Binding(
                root, session, tool_context.agent_name if tool_context else c.agent_name
            ),
        )
        self.bindings.add(binding)
        return binding

    async def _bind(self, ctx: ToolContext | None) -> Binding | None:
        context, lifecycle = self.context, self._lifecycle
        if context is None:
            return None
        root = await asyncio.to_thread((ctx.working_dir if ctx else context.working_dir).resolve)
        if self.context is not context or self._lifecycle != lifecycle:
            return None
        self.binding = self._attach(root, ctx)
        return self.binding

    async def _finish_disable(self) -> None:
        pending = set(self._cleanups)
        if pending:
            await asyncio.shield(asyncio.gather(*pending))
            self._cleanups.difference_update(pending)
        roots, self._disabled_roots = self._disabled_roots, set()
        await asyncio.gather(*(BROKER.stop_unowned_workspace(root) for root in roots))

    async def on_load(self, context: PluginContext) -> None:
        lifecycle = self._lifecycle
        await self._finish_disable()
        if self._lifecycle != lifecycle:
            return
        self.context = context
        await self._bind(None)

    async def on_agent_start(self) -> None:
        await self._bind(None)

    def _release_bindings(self) -> set[Path]:
        self.binding = None
        self.pending.clear()
        roots = {b.root for b in self.bindings if BROKER.detach(self, b)}
        self.bindings.clear()
        return roots

    def on_disable(self) -> None:
        self._lifecycle += 1
        self.context = None
        roots = self._release_bindings()
        if not roots:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # A synchronous caller can unregister immediately and defer subprocess cleanup.
            self._disabled_roots.update(roots)
        else:
            self._cleanups.update(
                loop.create_task(BROKER.stop_unowned_workspace(root)) for root in roots
            )

    async def on_agent_stop(self) -> None:
        self._lifecycle += 1
        self._disabled_roots.update(self._release_bindings())
        await self._finish_disable()

    async def on_unload(self) -> None:
        self.context = None
        await self.on_agent_stop()

    async def _settings(self) -> LensSettings:
        base = await BROKER.read_settings()
        updates = {k: v for k, v in self.options.items() if k == "timeout_ms"}
        for key in ("auto_diagnostics", "commit_guard"):
            if key in self.options:
                updates[key] = getattr(base, key) and self.options[key]
        return base.model_copy(update=updates)

    async def pre_tool_execute(self, args: dict, **kwargs) -> dict | None:
        tool = kwargs.get("tool_name")
        if tool not in {"write", "multi_edit", "bash"}:
            return None
        lifecycle = self._lifecycle
        settings = await self._settings()
        if lifecycle != self._lifecycle or not settings.enabled:
            return None
        ctx = kwargs.get("context")
        if not host_checks_allowed(ctx):
            value = args.get("path")
            if (
                self.context is not None
                and settings.auto_diagnostics
                and tool in {"write", "multi_edit"}
                and isinstance(value, str)
                and Path(value).suffix.lower() in LANG
            ):
                self.pending[kwargs.get("job_id") or asyncio.current_task()] = (
                    "Host diagnostics are unavailable in this confined context."
                )
            return None
        binding = await self._bind(ctx)
        if binding is None:
            return None
        if tool == "bash":
            if not settings.commit_guard or not isinstance(args.get("command"), str):
                return None
            guard = getattr(ctx, "path_guard", None)
            candidates = {
                b
                for b in self.bindings
                if b.session == binding.session
                and (
                    not guard
                    or guard.mode != "block"
                    or b.root.is_relative_to(Path(guard.cwd))
                )
            }
            roots, projects = await asyncio.to_thread(
                _commit_roots, binding.root, args["command"], {b.root for b in candidates},
                Path(guard.cwd) if guard and guard.mode == "block" else None,
            )
            if not BROKER.attached(self, binding):
                return None
            selected = {b for b in candidates if b.root in roots and BROKER.attached(self, b)}
            for project in projects:
                explicit = Binding(project, binding.session, binding.agent)
                if explicit not in selected and BROKER.blockers(explicit):
                    try:
                        await asyncio.to_thread(agent_target, binding.root, str(project), ctx)
                    except PermissionError:
                        continue
                    if not BROKER.attached(self, binding):
                        return None
                    selected.add(explicit)
            messages = [
                f"{b.root}: {render(d)}"
                for b in sorted(selected, key=lambda b: str(b.root))
                for d in await BROKER.refresh_blockers(b, settings.timeout_ms / 1000)
            ]
            if messages and BROKER.attached(self, binding):
                raise PluginBlockError(
                    "🔴 STOP — fix LSP Lens errors introduced by this session before committing:\n"
                    + "\n".join(messages[: settings.max_blockers])
                )
            return None
        value = args.get("path")
        key = kwargs.get("job_id") or asyncio.current_task()
        if not settings.auto_diagnostics or not isinstance(value, str):
            return None
        if Path(value).suffix.lower() not in LANG:
            return None
        target = await asyncio.to_thread(edit_target, binding.root, value, ctx)
        if target is None or not BROKER.attached(self, binding):
            return None
        root, path = target
        binding = self._attach(root, ctx)
        try:
            before = await BROKER.baseline_or_check(
                binding.root, path, settings.timeout_ms / 1000
            )
        except (OSError, UnicodeError) as exc:
            before = Check([], [], {"input": str(exc)}, 0.0)
        if BROKER.attached(self, binding):
            self.pending[key] = (binding, path, before)
        return None

    async def post_tool_execute(
        self, result: ToolResult, **kwargs
    ) -> ToolResult | None:
        if kwargs.get("tool_name") not in {"write", "multi_edit"}:
            return None
        pending = self.pending.pop(kwargs.get("job_id") or asyncio.current_task(), None)
        if pending is None or not result.success:
            return None
        ctx = kwargs.get("context")
        if isinstance(pending, str) or not host_checks_allowed(ctx):
            reason = (
                pending
                if isinstance(pending, str)
                else "Host authorization changed during the edit."
            )
            note = "\n\n[LSP Lens] Check incomplete: " + reason
            return ToolResult(
                output=result.output + note
                if isinstance(result.output, str)
                else [*result.output, TextPart(text=note)],
                exit_code=result.exit_code,
                error=result.error,
                metadata={
                    **result.metadata,
                    "lsp_lens": {"outcome": "incomplete", "failures": {"host": reason}},
                },
            )
        binding, path, before = pending
        if not BROKER.attached(self, binding):
            return None
        settings = await self._settings()
        if not BROKER.attached(self, binding) or not settings.enabled or not settings.auto_diagnostics:
            return None
        # Creating a manifest can change the project's root during the write itself.
        try:
            try:
                project, resolved = await asyncio.to_thread(
                    agent_target, ctx.working_dir if ctx else binding.root, str(path), ctx
                )
            except PermissionError:
                return None
            if not BROKER.attached(self, binding):
                return None
            if resolved != path:
                raise OSError("File target changed during the edit; retry diagnostics")
            if project != binding.root:
                binding = self._attach(project, ctx)
            after = await BROKER.check(
                binding.root, path, settings.timeout_ms / 1000, False
            )
        except (OSError, UnicodeError) as exc:
            after = Check([], [], {"input": str(exc)}, 0.0)
        if not BROKER.attached(self, binding):
            return None
        delta = BROKER.record(binding, kwargs["tool_name"], path, before, after)
        e = delta.event
        parts = []
        if e.new_errors:
            parts.append(f"🔴 STOP — {e.new_errors} new error(s)")
        elif delta.blockers:
            parts.append(f"🔴 STOP — {len(delta.blockers)} outstanding error(s)")
        if e.new_warnings:
            parts.append(f"🟡 {e.new_warnings} new warning(s)")
        if e.resolved_errors:
            parts.append(f"Resolved {e.resolved_errors} previously introduced error(s)")
        if delta.preexisting_errors and parts:
            parts.append(
                f"Pre-existing / not newly introduced: {delta.preexisting_errors} error(s)"
            )
        if parts:
            shown = list(
                dict.fromkeys(
                    [
                        *delta.blockers,
                        *[x for x in delta.new if x.severity in {"error", "warning"}],
                    ]
                )
            )
            parts.extend(map(render, shown[: settings.max_blockers]))
        if delta.failures:
            parts.extend(
                "Check incomplete: " + render(d)
                for d in incomplete(e.path, delta.failures)
            )
        suffix = ""
        if parts:
            suffix = "\n\n[LSP Lens]\n" + "\n".join(parts)
        elif e.runners and not delta.failures:
            suffix = f"\n\n[LSP] ✓ 0 new errors ({', '.join(e.runners)} · {e.duration_ms:.0f}ms)"
        output = result.output
        if suffix:
            output = (
                output + suffix
                if isinstance(output, str)
                else [*output, TextPart(text=suffix)]
            )
        return ToolResult(
            output=output,
            exit_code=result.exit_code,
            error=result.error,
            metadata={
                **result.metadata,
                "lsp_lens": {**e.model_dump(), "failures": delta.failures},
            },
        )
