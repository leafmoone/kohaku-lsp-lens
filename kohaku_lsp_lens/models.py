from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Severity = Literal["error", "warning", "info", "hint"]
Filter = Literal["all", "error", "warning"]
Action = Literal["definition", "references", "hover", "workspace_symbol"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class LensSettings(Model):
    enabled: bool = True
    auto_diagnostics: bool = True
    commit_guard: bool = True
    timeout_ms: int = Field(default=10000, ge=500, le=30000)
    max_blockers: int = Field(default=8, ge=1, le=30)
    dock_overlay_visible: bool = True


class DiagnosticItem(Model):
    path: str
    line: int
    column: int
    end_line: int
    end_column: int
    severity: Severity
    source: str
    code: str
    message: str
    line_text: str
    is_new: bool


class WorkspaceSummary(Model):
    workspace: str
    session_ids: list[str]
    agent_names: list[str]
    error_count: int
    warning_count: int
    caught_errors_total: int
    fixed_errors_total: int
    checked_edits_total: int
    last_checked_at: float | None


class ToolchainItem(Model):
    id: str
    label: str
    kind: Literal["builtin", "linter", "lsp"]
    languages: list[str]
    available: bool
    binary_path: str | None
    state: Literal["ready", "warm", "idle", "missing", "error"]
    last_latency_ms: float | None
    detail: str


Outcome = Literal["ok", "incomplete", "failed"]


class EditCheckEvent(Model):
    outcome: Outcome = "ok"
    timestamp: float
    session_id: str
    agent_name: str
    tool_name: str
    path: str
    new_errors: int
    new_warnings: int
    resolved_errors: int
    duration_ms: float
    runners: list[str]


class LensStatusResponse(Model):
    settings: LensSettings
    workspaces: list[WorkspaceSummary]
    active_workspace: str | None
    toolchain: list[ToolchainItem]
    diagnostics: list[DiagnosticItem]
    recent_events: list[EditCheckEvent]


class ScanRequest(Model):
    workspace: str | None = None
    path: str | None = None
    severity: Filter = "all"


class ScanResponse(Model):
    workspace: str
    scanned_files: int
    duration_ms: float
    runners: list[str]
    error_count: int
    warning_count: int
    diagnostics: list[DiagnosticItem]


class SymbolNode(Model):
    name: str
    qualname: str
    kind: str
    start_line: int
    end_line: int
    signature: str
    decorators: list[str]
    doc: str
    children: list["SymbolNode"]


class OutlineResponse(Model):
    workspace: str
    path: str
    language: str
    line_count: int
    source_engine: str
    symbols: list[SymbolNode]


class StopRequest(Model):
    workspace: str | None = None


class StopResponse(Model):
    stopped: int


class DiagnosticsArgs(Model):
    paths: list[str] | None = None
    severity: Filter = "all"


class OutlineArgs(Model):
    path: str


NonEmptyName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ReadArgs(OutlineArgs):
    symbol: NonEmptyName | None = None
    symbols: list[NonEmptyName] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def one_symbol_input(self) -> Self:
        if (self.symbol is None) == (self.symbols is None):
            raise ValueError("Provide exactly one of symbol or symbols")
        return self


class FormatArgs(OutlineArgs):
    apply: bool


class RenameArgs(OutlineArgs):
    line: int = Field(ge=1)
    column: int = Field(ge=1)
    new_name: NonEmptyName
    apply: bool


class NavigationArgs(Model):
    action: Action
    path: str | None = None
    line: int | None = Field(default=None, ge=1)
    column: int | None = Field(default=None, ge=1)
    query: str | None = None
