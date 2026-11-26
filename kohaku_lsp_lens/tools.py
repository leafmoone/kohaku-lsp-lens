import json

from kohakuterrarium.llm.base import ToolSchema
from kohakuterrarium.modules.tool.base import (
    BaseTool,
    ExecutionMode,
    ToolContext,
    ToolResult,
)

from .broker import BROKER
from .models import DiagnosticsArgs, NavigationArgs, OutlineArgs, ReadArgs
from .symbols import navigation, outline, read_symbol

DOCS = {
    "lsp_diagnostics": "Scan workspace-relative paths (omit for workspace); severity: all, error, warning. Incomplete checks are flagged separately.",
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
        if k in {"type", "enum", "required", "description"}
    }
    if "items" in node:
        out["items"] = schema(node["items"])
    if "properties" in node:
        out["properties"] = {k: schema(v) for k, v in node["properties"].items()}
    return out


class LensTool(BaseTool):
    needs_context = True

    def __init__(self, name: str):
        super().__init__()
        self._name = name

    @property
    def tool_name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return DOCS[self._name]

    @property
    def execution_mode(self) -> ExecutionMode:
        return ExecutionMode.DIRECT

    @property
    def parameters(self) -> dict:
        return schema(ARGS[self._name].model_json_schema())

    def to_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.tool_name,
            description=self.description,
            parameters=self.parameters,
        )

    async def _execute(self, args: dict, *, context: ToolContext | None) -> ToolResult:
        if context is None:
            return ToolResult(error="LSP Lens requires an agent workspace")
        root = context.working_dir.resolve()
        settings = BROKER.settings()
        timeout = settings.timeout_ms / 1000
        if not settings.enabled:
            return ToolResult(error="LSP Lens is disabled")
        data = ARGS[self._name].model_validate(
            {k: v for k, v in args.items() if k != "_tool_call_id"}
        )
        if isinstance(data, DiagnosticsArgs):
            result = await BROKER.scan(root, data.paths, data.severity, timeout)
            output = result.model_dump_json()
        elif isinstance(data, ReadArgs):
            output = await read_symbol(
                BROKER.pool, root, data.path, data.symbol, timeout
            )
        elif isinstance(data, OutlineArgs):
            tree = await outline(BROKER.pool, root, data.path, timeout)
            output = tree.model_dump_json()
        else:
            output = json.dumps(
                await navigation(BROKER.pool, root, data, timeout), ensure_ascii=False
            )
        return ToolResult(output=output, exit_code=0)
