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
            result = await BROKER.scan(root, data.paths, data.severity, timeout)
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
