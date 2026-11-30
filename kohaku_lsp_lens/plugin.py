import asyncio
import shlex
from pathlib import Path

from kohakuterrarium.llm.message import TextPart
from kohakuterrarium.modules.plugin.base import (
    BasePlugin,
    PluginBlockError,
    PluginContext,
)
from kohakuterrarium.modules.tool.base import BaseTool, ToolContext, ToolResult

from .broker import BROKER, Binding, incomplete
from .models import DiagnosticItem, LensSettings
from .runners import LANG, Check, within
from .tools import DOCS, LensTool


def commits(command: str) -> bool:
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return False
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
        while index < len(words) and words[index].startswith("-"):
            flag = words[index]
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
            return True
    return False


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
        cleaned = LensSettings.model_validate(options).model_dump(exclude_unset=True)
        self.options = dict(cleaned)
        self.overrides = dict(cleaned)
        self.context: PluginContext | None = None
        self.binding: Binding | None = None
        self.pending: dict[object, tuple[Binding, Path, Check]] = {}
        self._disabled_root: Path | None = None
        self._disable_cleanup: asyncio.Task[None] | None = None
        self._lifecycle = 0

    def refresh_options(self) -> None:
        self.overrides = dict(self.options)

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
        return [LensTool(name) for name in DOCS]

    def doc_topics(self, context: PluginContext | None) -> list[str]:
        return list(DOCS)

    def doc_topic(self, topic: str, context: PluginContext | None) -> str | None:
        return DOCS.get(topic)

    def get_prompt_content(self, context: PluginContext) -> str:
        return (
            "LSP Lens can report diagnostics introduced by write or multi_edit. Fix STOP errors before committing. "
            "Use lsp_outline followed by lsp_read_symbol to inspect just the code you need."
        )

    async def _bind(self, tool_context: ToolContext | None) -> Binding | None:
        if self.context is None:
            return None
        c = self.context
        host = c.host_agent
        root = (
            tool_context.working_dir if tool_context is not None else c.working_dir
        ).resolve()
        session = str(
            getattr(getattr(host, "session_store", None), "session_id", "")
            or getattr(getattr(tool_context, "session", None), "session_id", "")
            or c.session_id
            or f"local:{id(host or self)}"
        )
        new = Binding(root, session, c.agent_name)
        previous = self.binding
        if new == previous:
            return previous
        BROKER.register(self, new)
        self.binding = new
        if previous is not None and previous.root != new.root:
            await BROKER.unregister(self, previous)
        return new if self.binding is new else None

    async def _finish_disable(self) -> None:
        cleanup = self._disable_cleanup
        if cleanup is not None:
            await asyncio.shield(cleanup)
            if self._disable_cleanup is cleanup:
                self._disable_cleanup = None
        root, self._disabled_root = self._disabled_root, None
        if root is not None:
            await BROKER.stop_unowned_workspace(root)

    async def on_load(self, context: PluginContext) -> None:
        lifecycle = self._lifecycle
        await self._finish_disable()
        if self._lifecycle != lifecycle:
            return
        self.context = context
        await self._bind(None)

    async def on_agent_start(self) -> None:
        await self._bind(None)

    def _release_binding(self) -> Path | None:
        binding, self.binding = self.binding, None
        self.pending.clear()
        return (
            binding.root
            if binding is not None and BROKER.detach(self, binding)
            else None
        )

    def on_disable(self) -> None:
        self._lifecycle += 1
        self.context = None
        root = self._release_binding()
        if root is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # A synchronous caller can unregister immediately and defer subprocess cleanup.
            self._disabled_root = root
        else:
            self._disable_cleanup = loop.create_task(
                BROKER.stop_unowned_workspace(root)
            )

    async def on_agent_stop(self) -> None:
        root = self._release_binding()
        if root is not None:
            await BROKER.stop_unowned_workspace(root)
        await self._finish_disable()

    async def on_unload(self) -> None:
        self._lifecycle += 1
        self.context = None
        await self.on_agent_stop()

    def _settings(self) -> LensSettings:
        base = BROKER.settings()
        updates = {k: v for k, v in self.overrides.items() if k == "timeout_ms"}
        for key in ("auto_diagnostics", "commit_guard"):
            if key in self.overrides:
                updates[key] = getattr(base, key) and self.overrides[key]
        return base.model_copy(update=updates)

    async def pre_tool_execute(self, args: dict, **kwargs) -> dict | None:
        tool = kwargs.get("tool_name")
        if tool not in {"write", "multi_edit", "bash"}:
            return None
        settings = self._settings()
        if not settings.enabled:
            return None
        binding = await self._bind(kwargs.get("context"))
        if binding is None:
            return None
        if tool == "bash":
            if (
                settings.commit_guard
                and isinstance(args.get("command"), str)
                and commits(args["command"])
                and (rows := BROKER.blockers(binding))
            ):
                raise PluginBlockError(
                    "🔴 STOP — fix LSP Lens errors introduced by this session before committing:\n"
                    + "\n".join(map(render, rows[: settings.max_blockers]))
                )
            return None
        value = args.get("path")
        key = kwargs.get("job_id") or asyncio.current_task()
        if not settings.auto_diagnostics or not isinstance(value, str):
            return None
        try:
            path = within(binding.root, value)
        except ValueError:
            return None  # The host owns write authorization; Lens analyzes its own workspace only.
        if path.suffix.lower() not in LANG:
            return None
        try:
            before = await BROKER.baseline_or_check(
                binding.root, path, settings.timeout_ms / 1000
            )
        except (OSError, UnicodeError) as exc:
            before = Check([], [], {"input": str(exc)}, 0.0)
        if self.binding is binding:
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
        binding, path, before = pending
        if self.binding is not binding:
            return None
        settings = self._settings()
        if not settings.enabled or not settings.auto_diagnostics:
            return None
        try:
            after = await BROKER.check(
                binding.root, path, settings.timeout_ms / 1000, False
            )
        except (OSError, UnicodeError) as exc:
            after = Check([], [], {"input": str(exc)}, 0.0)
        if self.binding is not binding:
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
        output = result.output
        if parts:
            suffix = "\n\n[LSP Lens]\n" + "\n".join(parts)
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
