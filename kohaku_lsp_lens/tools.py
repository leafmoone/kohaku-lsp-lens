import json
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

from kohakuterrarium.llm.base import ToolSchema
from kohakuterrarium.modules.tool.base import (
    BaseTool,
    ExecutionMode,
    ToolContext,
    ToolResult,
)

from .access import agent_target
from .broker import BROKER, Binding
from .models import (
    DiagnosticsArgs,
    NavigationArgs,
    OutlineArgs,
    ReadArgs,
)
from .symbols import navigation, outline, read_symbol

DOCS = {
    "lsp_diagnostics": "Scan files or directories across local projects (absolute or relative to working_dir; omit for working_dir); severity: all, error, warning. Incomplete checks are flagged separately.",
    "lsp_outline": "Pass path to list qualified symbols, signatures and line ranges without reading the whole file.",
    "lsp_read_symbol": "Pass path and a qualified symbol such as Class.method; reads just that symbol with line numbers.",
    "lsp_navigation": "Use action definition, references, hover or workspace_symbol. Position actions require path, line and column (1-based); workspace_symbol uses query and optional path to select language.",
}
ARGS = dict(
    zip(DOCS, (DiagnosticsArgs, OutlineArgs, ReadArgs, NavigationArgs), strict=True)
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


class LensTool(BaseTool):
    needs_context = True
    path_arguments: ClassVar[dict[str, str]] = {"path": "read", "paths": "read"}

    def __init__(self, name: str):
        super().__init__()
        self._name = name
        self.bind_project: Callable[[Path, ToolContext], Binding] | None = None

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

    @property
    def parameters(self) -> dict:
        return self.get_parameters_schema()

    def to_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.tool_name,
            description=self.description,
            parameters=self.parameters,
        )

    async def _execute(self, args: dict, **kwargs: object) -> ToolResult:
        context = kwargs.get("context")
        if not isinstance(context, ToolContext):
            return ToolResult(error="LSP Lens requires an agent workspace")
        root = context.working_dir.resolve()
        settings = BROKER.settings()
        timeout = settings.timeout_ms / 1000
        if not settings.enabled:
            return ToolResult(error="LSP Lens is disabled")
        data = ARGS[self._name].model_validate(tool_args(self._name, args))
        if isinstance(data, DiagnosticsArgs):
            resolved = [
                agent_target(root, value, context) for value in data.paths or [None]
            ]
            result = await BROKER.scan_bound(
                [(self._binding(r, context), p) for r, p in resolved],
                data.severity,
                timeout,
            )
            rows = result.diagnostics
            if len(rows) > 80:
                top = sorted(
                    rows,
                    key=lambda d: (not d.is_new, d.severity != "error", d.path, d.line),
                )[:80]
                output = json.dumps(
                    result.model_dump(mode="json", exclude={"diagnostics"})
                    | {
                        "diagnostics": [d.model_dump(mode="json") for d in top],
                        "total_returned": len(top),
                        "omitted_diagnostics": len(rows) - len(top),
                        "incomplete_checks": sum(
                            d.code == "check-incomplete" for d in rows
                        ),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            else:
                output = result.model_dump_json()
        else:
            project, path = agent_target(root, data.path, context)
            binding = self._binding(project, context)
            if isinstance(data, ReadArgs):
                output = await read_symbol(
                    BROKER.pool, binding, str(path), data.symbol, timeout
                )
            elif isinstance(data, OutlineArgs):
                output = (
                    await outline(BROKER.pool, binding, str(path), timeout)
                ).model_dump_json()
            else:
                args_at_root = data.model_copy(
                    update={"path": str(path) if data.path else None}
                )
                output = json.dumps(
                    await navigation(BROKER.pool, binding, args_at_root, timeout),
                    ensure_ascii=False,
                )
        return ToolResult(output=output, exit_code=0)
