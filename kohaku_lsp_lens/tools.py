import asyncio
import json
import re
from collections.abc import Callable
from difflib import unified_diff
from pathlib import Path
from typing import ClassVar

from kohakuterrarium.builtins.tools.files.edit import (
    check_edit_guards,
    update_edit_read_state,
)
from kohakuterrarium.llm.base import ToolSchema
from kohakuterrarium.modules.tool.base import (
    BaseTool,
    ExecutionMode,
    ToolContext,
    ToolResult,
)

from .access import agent_target
from .broker import BROKER, Binding
from .lsp_client import LspError, uri_path, utf16_column
from .models import (
    DiagnosticsArgs,
    FormatArgs,
    NavigationArgs,
    OutlineArgs,
    OutlineResponse,
    ReadArgs,
    RenameArgs,
    ScanResponse,
)
from .symbols import (
    EditedFile,
    flatten,
    format_document,
    navigation,
    outline,
    read_symbol,
    rename,
)

DOCS = {
    "lsp_diagnostics": "Scan files or directories across local projects (absolute or relative to working_dir; omit for working_dir); severity: all, error, warning. Incomplete checks are flagged separately.",
    "lsp_outline": "Pass path to list qualified symbols, signatures and line ranges without reading the whole file.",
    "lsp_read_symbol": "Pass path and either symbol or an ordered list of symbols, such as Class.method. Returns only their source with line numbers.",
    "lsp_navigation": "Use action definition, references, hover or workspace_symbol. Position actions require path, line and column (1-based); workspace_symbol uses query and optional path to select language.",
    "lsp_format": "Format one file using its language server. Pass path and apply=false for a unified diff, or apply=true to write and re-check. Read the file before applying.",
    "lsp_rename": "Rename a symbol across its workspace. Pass path, 1-based line and column, new_name, and apply=false to preview or apply=true to write and re-check. Read affected files before applying.",
}
ARGS = dict(
    zip(
        DOCS,
        (
            DiagnosticsArgs,
            OutlineArgs,
            ReadArgs,
            NavigationArgs,
            FormatArgs,
            RenameArgs,
        ),
        strict=True,
    )
)


def schema(node: dict) -> dict:
    if "anyOf" in node:
        return schema(next(x for x in node["anyOf"] if x.get("type") != "null"))
    out = {
        k: v
        for k, v in node.items()
        if k
        in {
            "type",
            "enum",
            "required",
            "description",
            "minimum",
            "additionalProperties",
        }
    }
    if "items" in node:
        out["items"] = schema(node["items"])
    if "properties" in node:
        out["properties"] = {k: schema(v) for k, v in node["properties"].items()}
        out.setdefault("required", [])
    return out


def tool_args(name: str, args: dict) -> dict:
    values = {k: v for k, v in args.items() if k != "_tool_call_id"}
    if values.keys() == {"content"} and isinstance(values["content"], str):
        content = values["content"].strip()
        if content.startswith("{"):
            return json.loads(content)
        if name == "lsp_outline":
            return {"path": content}
        if name == "lsp_diagnostics":
            return {"paths": [content]} if content else {}
    return values


def single_line(text: str) -> str:
    return " ".join(part.strip() for part in text.splitlines() if part.strip())


def diagnostics_text(result: ScanResponse) -> list[str]:
    workspace = (
        result.workspace if result.workspace != "__all__" else "Multiple workspaces"
    )
    runners = ", ".join(result.runners) or "no runners"
    output = [
        (
            f"{workspace} · {result.scanned_files} files · {result.error_count} errors, "
            f"{result.warning_count} warnings · {runners} · {result.duration_ms:.0f}ms"
        )
    ]
    rows = result.diagnostics
    if len(rows) > 80:
        rows = sorted(
            rows,
            key=lambda d: (
                d.code != "check-incomplete",
                not d.is_new,
                d.severity != "error",
                d.path,
                d.line,
            ),
        )[:80]
    for d in rows:
        output.append(
            f"{d.path}:{d.line}:{d.column} [{d.severity} {d.source}/{d.code or '-'}] {single_line(d.message)}"
        )
        if source := d.line_text.strip():
            output.append(f"  {source}")
    if omitted := len(result.diagnostics) - len(rows):
        hidden_incomplete = sum(
            d.code == "check-incomplete" for d in result.diagnostics
        ) - sum(d.code == "check-incomplete" for d in rows)
        note = (
            f" (including {hidden_incomplete} check-incomplete)"
            if hidden_incomplete
            else ""
        )
        output.append(f"… {omitted} diagnostics omitted{note}")
    return output


def outline_text(tree: OutlineResponse) -> list[str]:
    return [
        f"{tree.path} ({tree.source_engine}, {tree.line_count} lines)",
        *(
            f"L{s.start_line}-{s.end_line} {s.kind} {s.qualname} — {single_line(s.signature)}"
            for s in flatten(tree.symbols)
        ),
    ]


def hover_text(contents: str | dict | list | None) -> str:
    parts = contents if isinstance(contents, list) else [contents]
    return "\n\n".join(
        re.sub(
            r"(?m)^[ \t]*```[^\n]*\n?",
            "",
            part if isinstance(part, str) else part["value"],
        ).strip()
        for part in parts
        if part
    )


def navigation_text(
    root: Path, path: Path, args: NavigationArgs, result: dict
) -> list[str]:
    output = [f"{args.action} ({result['source_engine']})"]
    if error := result.get("lsp_error"):
        output.append(f"LSP incomplete: {single_line(error)}")
    payload = result["results"]
    if not payload:
        return [*output, "No results"]
    if args.action == "hover" and isinstance(payload, dict):
        rows = [
            {
                "path": path.relative_to(root).as_posix(),
                "line": args.line,
                "column": args.column,
            }
        ]
    else:
        rows = payload if isinstance(payload, list) else [payload]
    sources: dict[Path, list[str]] = {}
    for row in rows:
        location = row.get("location", row)
        uri = location.get("targetUri") or location.get("uri")
        target = (
            (uri_path(uri) if uri.startswith("file://") else None)
            if uri
            else root / row["path"]
        )
        span = (
            location.get("targetSelectionRange")
            or location.get("targetRange")
            or location.get("range")
        )
        start = span["start"] if span else None
        line = start["line"] + 1 if start else location.get("line")
        column = start["character"] + 1 if start else location.get("column")
        label = target.as_posix() if target is not None else uri
        preview = ""
        if (
            target is not None
            and target.is_relative_to(root)
            and (target := target.resolve()).is_relative_to(root)
        ):
            label = target.relative_to(root).as_posix()
            if line is not None:
                if target not in sources:
                    try:
                        sources[target] = target.read_text(
                            encoding="utf-8-sig"
                        ).splitlines()
                    except (OSError, UnicodeError) as exc:
                        sources[target] = []
                        output.append(
                            f"Source preview unavailable for {label}: {single_line(str(exc))}"
                        )
                lines = sources[target]
                if 0 < line <= len(lines):
                    source = lines[line - 1]
                    preview = source.strip()
                    if (
                        start
                        and start["character"] <= len(source.encode("utf-16-le")) // 2
                    ):
                        column = utf16_column(source, start["character"]) + 1
        else:
            label = f"{label} (external)"
        if line is not None:
            label += f":{line}:{column}"
        detail = preview or row.get("name") or row.get("signature", "")
        output.append(f"{label}  {single_line(detail)}".rstrip())
        if args.action == "hover":
            detail = (
                hover_text(payload.get("contents"))
                if isinstance(payload, dict)
                else row.get("signature", "")
            )
            if detail and single_line(detail) != preview:
                output.append(detail)
    return output


def format_preview(root: Path, file: EditedFile) -> str:
    rel = file.path.relative_to(root).as_posix()
    lines = unified_diff(
        file.original.decode("utf-8-sig").splitlines(keepends=True),
        file.content.decode("utf-8-sig").splitlines(keepends=True),
        fromfile=f"a/{rel}",
        tofile=f"b/{rel}",
    )
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in lines
    )


def _rename_preview(root: Path, edits: list[EditedFile], total: int) -> str:
    lines = [f"Rename preview: {total} edits in {len(edits)} files"]
    for file in edits:
        rel = file.path.relative_to(root).as_posix()
        lines.extend(
            f"{rel}:{e.line}  {single_line(e.old) or '(empty)'} -> {single_line(e.new) or '(empty)'}"
            for e in file.edits
        )
    return "\n".join(lines)


def _applied_text(
    root: Path,
    edits: list[EditedFile],
    total: int,
    notes: list[str],
    check: ScanResponse,
) -> str:
    return "\n".join(
        [
            f"Applied {total} edits in {len(edits)} files",
            *(
                f"{file.path.relative_to(root).as_posix()} · {len(file.edits)} edits"
                for file in edits
            ),
            *notes,
            *diagnostics_text(check),
        ]
    )


# Keep Lens batches from interleaving their guards, snapshot checks and writes.
_EDIT_LOCK = asyncio.Lock()


def _check_edits(edits: list[EditedFile], context: ToolContext) -> ToolResult | None:
    for file in edits:
        if blocked := check_edit_guards(file.path, context):
            return blocked
    return None


def _write_edits(edits: list[EditedFile], context: ToolContext) -> None:
    # Check the entire batch in the commit worker before touching the first file.
    for file in edits:
        if file.path.resolve() != file.path or file.path.read_bytes() != file.original:
            raise LspError(
                f"{file.path} changed before applying edits; read it and retry"
            )
    for file in edits:
        file.path.write_bytes(file.content)
        update_edit_read_state(file.path, context)


def _agent_targets(
    context: ToolContext, values: list[str] | None
) -> list[tuple[Path, Path]]:
    root = context.working_dir.resolve()
    return [agent_target(root, value, context) for value in values or [None]]


class LensTool(BaseTool):
    needs_context = True
    path_arguments: ClassVar[dict[str, str]] = {"path": "read", "paths": "read"}

    def __init__(self, name: str):
        super().__init__()
        self._name = name
        self.parameters = self.get_parameters_schema()
        self.bind_project: Callable[[Path, ToolContext], Binding] | None = None
        self.lifecycle: Callable[[], int] | None = None

    def _check_lifecycle(self, started: int | None) -> None:
        if self.lifecycle is not None and self.lifecycle() != started:
            raise RuntimeError("LSP Lens session was detached")

    def _binding(self, root: Path, context: ToolContext) -> Binding:
        if self.bind_project is not None:
            return self.bind_project(root, context)
        session = str(
            getattr(context.session, "session_id", "")
            or getattr(getattr(context.agent, "session_store", None), "session_id", "")
            or ""
        )
        binding = Binding(root, session, context.agent_name)
        observers = BROKER.workspace(root).observers
        owner = context.agent or context.session or self
        try:
            observers[owner] = binding
        except TypeError:
            observers[self] = binding
        return binding

    @property
    def tool_name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return DOCS[self._name]

    @property
    def execution_mode(self) -> ExecutionMode:
        return ExecutionMode.DIRECT

    def get_parameters_schema(self) -> dict:
        return schema(ARGS[self._name].model_json_schema())

    def to_schema(self) -> ToolSchema:
        assert self.parameters is not None
        return ToolSchema(
            name=self.tool_name,
            description=self.description,
            parameters=self.parameters,
        )

    async def _apply_edits(
        self,
        edits: list[EditedFile],
        context: ToolContext,
        binding: Binding,
        started: int | None,
    ) -> ToolResult | None:
        async with _EDIT_LOCK:
            self._check_lifecycle(started)
            binding.check_active()
            blocked = await asyncio.to_thread(_check_edits, edits, context)
            if blocked is not None:
                return blocked
            self._check_lifecycle(started)
            binding.check_active()
            # A cancelled await cannot stop a worker already writing to disk.
            # Keep the lock until that worker finishes, even on cancellation.
            commit = asyncio.create_task(
                asyncio.to_thread(_write_edits, edits, context)
            )
            try:
                await asyncio.shield(commit)
            except asyncio.CancelledError:
                await commit
                raise
        self._check_lifecycle(started)
        binding.check_active()
        return None

    async def _execute(self, args: dict, **kwargs: object) -> ToolResult:
        context = kwargs.get("context")
        if not isinstance(context, ToolContext):
            return ToolResult(error="LSP Lens requires an agent workspace")
        started = self.lifecycle() if self.lifecycle is not None else None
        settings = await BROKER.read_settings()
        timeout = settings.timeout_ms / 1000
        if not settings.enabled:
            return ToolResult(error="LSP Lens is disabled")
        data = ARGS[self._name].model_validate(tool_args(self._name, args))
        paths = (
            data.paths
            if isinstance(data, DiagnosticsArgs)
            else ([data.path] if data.path is not None else None)
        )
        resolved = await asyncio.to_thread(_agent_targets, context, paths)
        self._check_lifecycle(started)
        if isinstance(data, DiagnosticsArgs):
            result = await BROKER.scan_bound(
                [(self._binding(r, context), p) for r, p in resolved],
                data.severity,
                timeout,
            )
            output = await asyncio.to_thread(
                lambda: "\n".join(diagnostics_text(result))
            )
        else:
            project, path = resolved[0]
            binding = self._binding(project, context)
            if isinstance(data, ReadArgs):
                names = [data.symbol] if data.symbol is not None else data.symbols
                assert names is not None
                output = await read_symbol(
                    BROKER.pool, binding, str(path), names, timeout
                )
            elif isinstance(data, (RenameArgs, FormatArgs)):
                if isinstance(data, FormatArgs):
                    edits = await format_document(BROKER.pool, binding, path, timeout)
                else:
                    edits = await rename(BROKER.pool, binding, path, data, timeout)
                total = sum(len(file.edits) for file in edits)
                if not total:
                    output = (
                        "No formatting changes needed."
                        if isinstance(data, FormatArgs)
                        else "No rename edits returned."
                    )
                elif isinstance(data, FormatArgs) and not data.apply:
                    output = await asyncio.to_thread(format_preview, project, edits[0])
                elif not data.apply:
                    output = await asyncio.to_thread(
                        _rename_preview, project, edits, total
                    )
                else:
                    blocked = await self._apply_edits(edits, context, binding, started)
                    if blocked is not None:
                        return blocked
                    notes = []
                    try:
                        await BROKER.pool.refresh_workspace(
                            project, {file.path for file in edits}, timeout
                        )
                    except (LspError, OSError, TimeoutError) as exc:
                        notes.append(
                            f"check-incomplete: Could not sync open files: {exc or type(exc).__name__}"
                        )
                    binding.check_active()
                    check = await BROKER.scan_bound(
                        [(binding, file.path) for file in edits], "all", timeout
                    )
                    output = await asyncio.to_thread(
                        _applied_text, project, edits, total, notes, check
                    )
            elif isinstance(data, OutlineArgs):
                tree = await outline(BROKER.pool, binding, str(path), timeout)
                output = await asyncio.to_thread(lambda: "\n".join(outline_text(tree)))
            else:
                args_at_root = data.model_copy(
                    update={"path": str(path) if data.path else None}
                )
                found = await navigation(BROKER.pool, binding, args_at_root, timeout)
                output = await asyncio.to_thread(
                    lambda: "\n".join(
                        navigation_text(project, path, args_at_root, found)
                    )
                )
            binding.check_active()
        self._check_lifecycle(started)
        return ToolResult(output=output, exit_code=0)
