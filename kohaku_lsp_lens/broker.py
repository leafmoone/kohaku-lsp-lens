from collections import Counter, deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from stat import S_ISREG
from time import perf_counter, time

from kohakuterrarium.utils.config_dir import config_dir

from .lsp_client import LspPool
from .models import (
    DiagnosticItem,
    EditCheckEvent,
    Filter,
    LensSettings,
    LensStatusResponse,
    ScanResponse,
    WorkspaceSummary,
)
from .runners import LANG, Check, check_file, check_in_scan, files, toolchain, within

type Fingerprint = tuple[str, str, str, str, str]
type FileStamp = tuple[int, int]


def fingerprint(d: DiagnosticItem) -> Fingerprint:
    return d.severity, d.source, d.code, d.message, d.line_text.strip()


def file_stamp(path: Path) -> FileStamp | None:
    try:
        stat = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (stat.st_mtime_ns, stat.st_size) if S_ISREG(stat.st_mode) else None


def settings_path() -> Path:
    return config_dir() / "lsp_lens_settings.json"


def select_severity(
    rows: list[DiagnosticItem], severity: Filter
) -> list[DiagnosticItem]:
    return [
        d
        for d in rows
        if severity == "all" or d.severity == severity or d.code == "check-incomplete"
    ]


def incomplete(relative: str, failures: dict[str, str]) -> list[DiagnosticItem]:
    return [
        DiagnosticItem(
            path=relative,
            line=1,
            column=1,
            end_line=1,
            end_column=1,
            severity="info",
            source=name,
            code="check-incomplete",
            message=message,
            line_text="",
            is_new=False,
        )
        for name, message in failures.items()
    ]


@dataclass(frozen=True, slots=True)
class Binding:
    root: Path
    session: str
    agent: str


@dataclass(slots=True)
class Workspace:
    members: dict[object, Binding] = field(default_factory=dict)
    diagnostics: dict[str, list[DiagnosticItem]] = field(default_factory=dict)
    file_checks: dict[str, tuple[FileStamp, Check]] = field(default_factory=dict)
    binding_epoch: int = 0
    introduced: dict[tuple[str, str], list[DiagnosticItem]] = field(
        default_factory=dict
    )
    failures: dict[str, dict[str, str]] = field(default_factory=dict)
    events: deque[EditCheckEvent] = field(default_factory=lambda: deque(maxlen=80))
    caught: int = 0
    fixed: int = 0
    checked: int = 0
    stamp: float | None = None


@dataclass(frozen=True, slots=True)
class Delta:
    event: EditCheckEvent
    new: list[DiagnosticItem]
    blockers: list[DiagnosticItem]
    preexisting_errors: int
    failures: dict[str, str]


class Broker:
    def __init__(self) -> None:
        self.pool = LspPool()
        self.workspaces: dict[Path, Workspace] = {}
        self.recent: Path | None = None

    def settings(self) -> LensSettings:
        path = settings_path()
        return (
            LensSettings.model_validate_json(path.read_bytes())
            if path.is_file()
            else LensSettings()
        )

    def configure(self, patch: LensSettings) -> LensSettings:
        current = self.settings()
        values = {**current.model_dump(), **patch.model_dump(exclude_unset=True)}
        updated = LensSettings.model_validate(values)
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
        return updated

    def workspace(self, root: Path) -> Workspace:
        if root not in self.workspaces:
            self.workspaces[root] = Workspace()
        return self.workspaces[root]

    def root(self, explicit: str | None, session: str | None) -> Path | None:
        if explicit:
            root = Path(explicit).expanduser().resolve()
            if not root.is_dir():
                raise FileNotFoundError(f"Workspace does not exist: {root}")
            return root
        if session:
            return next(
                (
                    root
                    for root, w in reversed(list(self.workspaces.items()))
                    if any(b.session == session for b in w.members.values())
                ),
                None,
            )
        return self.recent

    def register(self, owner: object, binding: Binding) -> None:
        self.workspace(binding.root).members[owner] = binding
        self.recent = binding.root

    def detach(self, owner: object, binding: Binding) -> bool:
        ws = self.workspace(binding.root)
        if ws.members.get(owner) is not binding:
            return False
        del ws.members[owner]
        ws.binding_epoch += 1
        return not ws.members

    async def stop_unowned_workspace(self, root: Path) -> None:
        if not self.workspace(root).members:
            await self.pool.stop_workspace(root)

    async def unregister(self, owner: object, binding: Binding) -> None:
        if self.detach(owner, binding):
            await self.stop_unowned_workspace(binding.root)

    def blockers(self, binding: Binding) -> list[DiagnosticItem]:
        return [
            d
            for (session, _), rows in self.workspace(binding.root).introduced.items()
            if session == binding.session
            for d in rows
        ]

    def status(self, root: Path | None) -> LensStatusResponse:
        if root is not None:
            self.workspace(root)
        summaries = []
        for path, ws in self.workspaces.items():
            rows = [d for group in ws.diagnostics.values() for d in group]
            summaries.append(
                WorkspaceSummary(
                    workspace=str(path),
                    session_ids=sorted(
                        {b.session for b in ws.members.values() if b.session}
                    ),
                    agent_names=sorted({b.agent for b in ws.members.values()}),
                    error_count=sum(d.severity == "error" for d in rows),
                    warning_count=sum(d.severity == "warning" for d in rows),
                    caught_errors_total=ws.caught,
                    fixed_errors_total=ws.fixed,
                    checked_edits_total=ws.checked,
                    last_checked_at=ws.stamp,
                )
            )
        ws = self.workspaces.get(root) if root else None
        return LensStatusResponse(
            settings=self.settings(),
            workspaces=summaries,
            active_workspace=str(root) if root else None,
            toolchain=toolchain(
                self.pool,
                root or Path.cwd(),
                {k: v for f in ws.failures.values() for k, v in f.items()}
                if ws
                else {},
            ),
            diagnostics=[d for group in ws.diagnostics.values() for d in group]
            if ws
            else [],
            recent_events=list(reversed(ws.events)) if ws else [],
        )

    def _remember_check(
        self, root: Path, path: Path, stamp: FileStamp | None, check: Check
    ) -> None:
        if stamp is not None and not check.failures and file_stamp(path) == stamp:
            self.workspace(root).file_checks[path.relative_to(root).as_posix()] = (
                stamp,
                check,
            )

    async def check(self, root: Path, path: Path, timeout: float, full: bool) -> Check:
        stamp = file_stamp(path)
        ws = self.workspace(root)
        epoch = ws.binding_epoch
        ws.file_checks.pop(path.relative_to(root).as_posix(), None)
        check = await check_file(self.pool, root, path, timeout, full)
        if ws.binding_epoch == epoch:
            self._remember_check(root, path, stamp, check)
        return check

    async def baseline_or_check(self, root: Path, path: Path, timeout: float) -> Check:
        stamp = file_stamp(path)
        checks = self.workspace(root).file_checks
        rel = path.relative_to(root).as_posix()
        cached = checks.get(rel)
        if cached is not None and cached[0] != stamp:
            # A detected external change can invalidate checks of files that import this one.
            checks.clear()
        if stamp is None:
            return Check([], [], {}, 0.0)
        if cached is not None and cached[0] == stamp and not cached[1].failures:
            return replace(cached[1], elapsed=0.0)
        return await self.check(root, path, timeout, False)

    def record(
        self, binding: Binding, tool: str, path: Path, before: Check, after: Check
    ) -> Delta:
        root = binding.root
        ws = self.workspace(root)
        rel = path.relative_to(root).as_posix()
        # An edit can affect diagnostics in other files. Only retain the fresh post-edit check.
        current = ws.file_checks.get(rel)
        ws.file_checks.clear()
        if current is not None and current[1] is after:
            ws.file_checks[rel] = current
        key = binding.session, rel
        old = Counter(map(fingerprint, before.diagnostics))
        new = []
        marked = []
        for d in after.diagnostics:
            f = fingerprint(d)
            baseline_known = d.source in before.runners or not (
                before.runners or before.failures
            )
            fresh = old[f] == 0 and baseline_known and d.source not in before.failures
            if old[f]:
                old[f] -= 1
            row = d.model_copy(update={"is_new": fresh})
            marked.append(row)
            if fresh:
                new.append(row)
        available = Counter(fingerprint(d) for d in marked if d.severity == "error")
        existing = []
        resolved = 0
        for d in ws.introduced.get(key, []):
            f = fingerprint(d)
            if available[f]:
                available[f] -= 1
                existing.append(next(x for x in marked if fingerprint(x) == f))
            elif d.source in after.failures or d.source not in after.runners:
                existing.append(d)
            else:
                resolved += 1
        errors = [d for d in new if d.severity == "error"]
        warnings = [d for d in new if d.severity == "warning"]
        for d in errors:
            f = fingerprint(d)
            if available[f]:
                available[f] -= 1
                existing.append(d)
        ws.introduced[key] = existing
        failures = {**before.failures, **after.failures}
        ws.diagnostics[rel] = marked + incomplete(rel, failures)
        ws.failures[rel] = failures
        ws.caught += len(errors)
        ws.fixed += resolved
        ws.checked += 1
        ws.stamp = time()
        self.recent = root
        event = EditCheckEvent(
            timestamp=ws.stamp,
            session_id=binding.session,
            agent_name=binding.agent,
            tool_name=tool,
            path=rel,
            new_errors=len(errors),
            new_warnings=len(warnings),
            resolved_errors=resolved,
            duration_ms=after.elapsed,
            runners=after.runners,
        )
        ws.events.append(event)
        return Delta(
            event,
            new,
            existing,
            sum(d.severity == "error" and not d.is_new for d in marked),
            failures,
        )

    async def scan(
        self, root: Path, paths: list[str] | None, severity: Filter, timeout: float
    ) -> ScanResponse:
        start = perf_counter()
        ws = self.workspace(root)
        self.recent = root
        candidates = (
            list(dict.fromkeys(within(root, p) for p in paths))
            if paths
            else files(root, set(LANG.values()))
        )
        rows = []
        runners = set()
        project_runs: dict[tuple[Path, str], tuple[int, str]] = {}
        for path in candidates:
            rel = path.relative_to(root).as_posix()
            stamp = file_stamp(path)
            ws.file_checks.pop(rel, None)
            check = await check_in_scan(
                self.pool, root, path, timeout, not paths, project_runs
            )
            self._remember_check(root, path, stamp, check)
            result = check.diagnostics + incomplete(rel, check.failures)
            ws.diagnostics[rel] = result
            ws.failures[rel] = check.failures
            rows.extend(result)
            runners.update(check.runners)
        ws.stamp = time()
        return ScanResponse(
            workspace=str(root),
            scanned_files=len(candidates),
            duration_ms=(perf_counter() - start) * 1000,
            runners=sorted(runners),
            error_count=sum(d.severity == "error" for d in rows),
            warning_count=sum(d.severity == "warning" for d in rows),
            diagnostics=select_severity(rows, severity),
        )


BROKER = Broker()
