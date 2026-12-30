import asyncio
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from threading import Event, Lock
from time import perf_counter, time
from weakref import WeakKeyDictionary

from kohakuterrarium.utils.config_dir import config_dir

from .lsp_client import LspPool
from .models import (
    DiagnosticItem,
    EditCheckEvent,
    Filter,
    LensSettings,
    LensStatusResponse,
    Outcome,
    ScanResponse,
    WorkspaceSummary,
)
from .runners import (
    LANG,
    Check,
    ProjectRuns,
    ToolEnvironment,
    check_file,
    check_in_scan,
    files,
    resolve_target,
    tool_environment,
    toolchain,
)

type Fingerprint = tuple[str, str, str, str, str]
type FileStamp = tuple[int, int]

_COLD_WORKSPACE_LIMIT = 16


def fingerprint(d: DiagnosticItem) -> Fingerprint:
    return d.severity, d.source, d.code, d.message, d.line_text.strip()


def file_stamp(path: Path) -> FileStamp | None:
    try:
        stat = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (stat.st_mtime_ns, stat.st_size) if S_ISREG(stat.st_mode) else None


def _scan_paths(paths: list[Path]) -> dict[Path, bool]:
    candidates: dict[Path, bool] = {}
    for path in paths:
        if path.is_dir():
            candidates.update((p, True) for p in files(path, set(LANG.values())))
        elif path.is_file():
            candidates.setdefault(path, False)
        else:
            raise FileNotFoundError(str(path))
    return candidates


def settings_path() -> Path:
    return config_dir() / "lsp_lens_settings.json"


_CONFIGURE_LOCK = Lock()


@lru_cache(maxsize=8)
def _read_settings(path: Path, stamp: FileStamp | None) -> LensSettings:
    return (
        LensSettings.model_validate_json(path.read_bytes())
        if stamp is not None
        else LensSettings()
    )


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
    released: Event = field(default_factory=Event, compare=False, repr=False)

    def check_active(self) -> None:
        if self.released.is_set():
            raise RuntimeError("LSP Lens session was detached")


@dataclass(slots=True)
class Workspace:
    members: dict[tuple[object, str, str], Binding] = field(default_factory=dict)
    observers: WeakKeyDictionary[object, Binding] = field(
        default_factory=WeakKeyDictionary
    )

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

    def bindings(self) -> list[Binding]:
        return [*self.members.values(), *self.observers.values()]


def _error_groups(rows: list[DiagnosticItem]) -> dict[Fingerprint, list[DiagnosticItem]]:
    groups: dict[Fingerprint, list[DiagnosticItem]] = defaultdict(list)
    for row in rows:
        if row.severity == "error":
            groups[fingerprint(row)].append(row)
    return groups


def _match_errors(
    previous: list[DiagnosticItem],
    groups: dict[Fingerprint, list[DiagnosticItem]],
    check: Check,
) -> list[DiagnosticItem]:
    # Each session consumes occurrences independently, in diagnostic order.
    used: Counter[Fingerprint] = Counter()
    kept = []
    for row in previous:
        key = fingerprint(row)
        matches = groups.get(key)
        if matches and used[key] < len(matches):
            kept.append(matches[used[key]])
            used[key] += 1
        elif row.source in check.failures or row.source not in check.runners:
            kept.append(row)
    return kept


def _reconcile_file_introduced(ws: Workspace, rel: str, check: Check) -> int:
    groups = _error_groups(check.diagnostics)
    resolved = 0
    for key in [k for k in ws.introduced if k[1] == rel]:
        previous = ws.introduced[key]
        kept = _match_errors(previous, groups, check)
        resolved += len(previous) - len(kept)
        ws.introduced[key] = kept
    if resolved:
        ws.fixed += resolved
    return resolved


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
        self.workspaces: OrderedDict[Path, Workspace] = OrderedDict()
        self.recent: Path | None = None

    def settings(self) -> LensSettings:
        path = settings_path()
        return _read_settings(path, file_stamp(path))

    async def read_settings(self) -> LensSettings:
        return await asyncio.to_thread(self.settings)

    def configure(self, patch: LensSettings) -> LensSettings:
        with _CONFIGURE_LOCK:
            path = settings_path()
            current = _read_settings(path, file_stamp(path))
            values = {**current.model_dump(), **patch.model_dump(exclude_unset=True)}
            updated = LensSettings.model_validate(values)
            # Readers need not wait for the writer and must not see a partial JSON document.
            path.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=path.parent) as stage:
                temporary = Path(stage) / path.name
                temporary.write_text(
                    updated.model_dump_json(indent=2), encoding="utf-8"
                )
                temporary.replace(path)
            _read_settings.cache_clear()
            return updated

    def _trim_cold(self) -> None:
        if len(self.workspaces) <= _COLD_WORKSPACE_LIMIT:
            return
        cold = [root for root, ws in self.workspaces.items() if not ws.members and not ws.observers]
        for root in cold[:-_COLD_WORKSPACE_LIMIT]:
            del self.workspaces[root]
            if self.recent == root:
                self.recent = next(reversed(self.workspaces), None)

    def workspace(self, root: Path) -> Workspace:
        if root not in self.workspaces:
            self.workspaces[root] = Workspace()
            self._trim_cold()
        else:
            self.workspaces.move_to_end(root)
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
                    for root, w in sorted(
                        self.workspaces.items(),
                        key=lambda entry: (
                            entry[0] == self.recent,
                            entry[1].stamp or 0,
                        ),
                        reverse=True,
                    )
                    if any(b.session == session for b in w.bindings())
                ),
                None,
            )
        return self.recent

    def register(self, owner: object, binding: Binding) -> Binding:
        ws = self.workspaces.get(binding.root)
        if ws is None:
            ws = self.workspaces[binding.root] = Workspace()
        key = owner, binding.session, binding.agent
        if key not in ws.members:
            ws.members[key] = binding
            self.recent = binding.root
        return ws.members[key]

    def attached(self, owner: object, binding: Binding) -> bool:
        ws = self.workspaces.get(binding.root)
        return (
            ws is not None
            and ws.members.get((owner, binding.session, binding.agent)) is binding
        )

    def detach(self, owner: object, binding: Binding) -> bool:
        ws = self.workspaces.get(binding.root)
        if ws is None or not self.attached(owner, binding):
            return False
        del ws.members[owner, binding.session, binding.agent]
        binding.released.set()
        ws.binding_epoch += 1
        if ws.members or ws.observers:
            return False
        self.workspaces.move_to_end(binding.root)
        self._trim_cold()
        return True

    async def stop_unowned_workspace(self, root: Path) -> None:
        ws = self.workspaces.get(root)
        if ws is None or not ws.bindings():
            await self.pool.stop_workspace(root)

    async def unregister(self, owner: object, binding: Binding) -> None:
        if self.detach(owner, binding):
            await self.stop_unowned_workspace(binding.root)

    def blockers(self, binding: Binding) -> list[DiagnosticItem]:
        ws = self.workspaces.get(binding.root)
        if ws is None:
            return []
        return [
            d
            for (session, _), rows in ws.introduced.items()
            if session == binding.session
            for d in rows
        ]

    async def refresh_blockers(
        self, binding: Binding, timeout: float
    ) -> list[DiagnosticItem]:
        current = self.blockers(binding)
        if not current:
            return []
        ws = self.workspace(binding.root)
        epoch = ws.binding_epoch
        paths = {binding.root / d.path for d in current}
        existing_paths = await asyncio.to_thread(lambda: {p for p in paths if p.is_file()})
        binding.check_active()
        if existing_paths:
            await self.pool.invalidate_files(binding.root, existing_paths, timeout)
        for path in sorted(paths):
            binding.check_active()
            if ws.binding_epoch != epoch:
                return self.blockers(binding)
            rel = path.relative_to(binding.root).as_posix()
            if path not in existing_paths:
                for key in [k for k in ws.introduced if k[1] == rel]:
                    ws.introduced[key] = []
                ws.diagnostics.pop(rel, None)
                ws.failures.pop(rel, None)
                continue
            check = await self.check(binding.root, path, timeout, False)
            binding.check_active()
            if ws.binding_epoch != epoch:
                return self.blockers(binding)
            _reconcile_file_introduced(ws, rel, check)
            ws.diagnostics[rel] = check.diagnostics + incomplete(rel, check.failures)
            ws.failures[rel] = check.failures
        return self.blockers(binding)

    def _status_inputs(
        self, root: Path | str | None, recent: Path | None
    ) -> tuple[Path | str | None, LensSettings, ToolEnvironment]:
        if isinstance(root, str) and root != "__all__":
            root = Path(root).resolve()
        return (
            root,
            self.settings(),
            tool_environment(root if isinstance(root, Path) else recent),
        )

    def status(self, root: Path | str | None) -> LensStatusResponse:
        return self._status_snapshot(*self._status_inputs(root, self.recent))

    async def read_status(self, root: Path | str | None) -> LensStatusResponse:
        inputs = await asyncio.to_thread(self._status_inputs, root, self.recent)
        # Sample all loop-owned collections together after I/O, without yielding or handing them to a worker.
        return self._status_snapshot(*inputs)

    def _status_snapshot(
        self,
        root: Path | str | None,
        settings: LensSettings,
        environment: ToolEnvironment,
    ) -> LensStatusResponse:
        aggregate = root == "__all__"
        if isinstance(root, Path) and root in self.workspaces:
            self.workspaces.move_to_end(root)
        summaries = []
        for path, ws in self.workspaces.items():
            rows = [d for group in ws.diagnostics.values() for d in group]
            summaries.append(
                WorkspaceSummary(
                    workspace=str(path),
                    session_ids=sorted({b.session for b in ws.bindings() if b.session}),
                    agent_names=sorted({b.agent for b in ws.bindings()}),
                    error_count=sum(d.severity == "error" for d in rows),
                    warning_count=sum(d.severity == "warning" for d in rows),
                    caught_errors_total=ws.caught,
                    fixed_errors_total=ws.fixed,
                    checked_edits_total=ws.checked,
                    last_checked_at=ws.stamp,
                )
            )
        selected = (
            list(self.workspaces.items())
            if aggregate
            else (
                [(root, self.workspaces[root])]
                if isinstance(root, Path) and root in self.workspaces
                else []
            )
        )
        diagnostics = []
        events = []
        failures = {}
        for project, ws in selected:
            diagnostics.extend(
                d.model_copy(update={"path": (project / d.path).as_posix()})
                if aggregate
                else d
                for group in ws.diagnostics.values()
                for d in group
            )
            events.extend(
                e.model_copy(update={"path": (project / e.path).as_posix()})
                if aggregate
                else e
                for e in ws.events
            )
            for group in ws.failures.values():
                failures.update(group)
        return LensStatusResponse(
            settings=settings,
            workspaces=summaries,
            active_workspace=str(root) if root else None,
            toolchain=toolchain(self.pool, environment, failures),
            diagnostics=diagnostics,
            recent_events=sorted(events, key=lambda e: e.timestamp, reverse=True),
        )

    async def _remember_check(
        self, root: Path, path: Path, stamp: FileStamp | None, check: Check, ws: Workspace, epoch: int
    ) -> None:
        if stamp is None or check.failures or await asyncio.to_thread(file_stamp, path) != stamp:
            return
        if self.workspaces.get(root) is ws and ws.binding_epoch == epoch:
            ws.file_checks[path.relative_to(root).as_posix()] = (stamp, check)

    async def check(self, root: Path, path: Path, timeout: float, full: bool) -> Check:
        ws = self.workspace(root)
        epoch = ws.binding_epoch
        ws.file_checks.pop(path.relative_to(root).as_posix(), None)
        stamp = await asyncio.to_thread(file_stamp, path)
        if ws.binding_epoch != epoch:
            raise RuntimeError("LSP Lens workspace changed before the check")
        check = await check_file(self.pool, root, path, timeout, full)
        await self._remember_check(root, path, stamp, check, ws, epoch)
        return check

    async def baseline_or_check(self, root: Path, path: Path, timeout: float) -> Check:
        ws = self.workspace(root)
        epoch = ws.binding_epoch
        stamp = await asyncio.to_thread(file_stamp, path)
        if ws.binding_epoch != epoch:
            raise RuntimeError("LSP Lens workspace changed before the baseline check")
        checks = ws.file_checks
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
        previous = ws.introduced.get(key, [])
        existing = _match_errors(previous, _error_groups(marked), after)
        resolved = len(previous) - len(existing)
        errors = [d for d in new if d.severity == "error"]
        warnings = [d for d in new if d.severity == "warning"]
        # A refreshed baseline can mark a previously introduced occurrence as fresh again.
        matched = {id(row) for row in existing}
        existing.extend(row for row in errors if id(row) not in matched)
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
            outcome="incomplete" if failures else "ok",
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
        targets = await asyncio.to_thread(lambda: [resolve_target(root, v) for v in paths or [None]])
        return await self.scan_bound(
            [(Binding(r, "", ""), p) for r, p in targets], severity, timeout
        )

    def activity(
        self,
        b: Binding,
        name: str,
        path: str,
        start: float,
        runners: set[str],
        errors: int,
        warnings: int,
        outcome: Outcome,
    ) -> None:
        if b.released.is_set():
            return
        ws = self.workspace(b.root)
        ws.stamp = time()
        ws.checked += 1
        self.recent = b.root
        ws.events.append(
            EditCheckEvent(
                timestamp=ws.stamp,
                session_id=b.session,
                agent_name=b.agent,
                tool_name=name,
                path=path,
                new_errors=errors,
                new_warnings=warnings,
                resolved_errors=0,
                duration_ms=(perf_counter() - start) * 1000,
                runners=sorted(runners),
                outcome=outcome,
            )
        )

    async def scan_bound(
        self, targets: list[tuple[Binding, Path]], severity: Filter, timeout: float
    ) -> ScanResponse:
        groups: dict[Binding, list[Path]] = {}
        for binding, path in targets:
            binding.check_active()
            groups.setdefault(binding, []).append(path)
        start = perf_counter()
        rows = []
        runners = set()
        seen: set[Path] = set()
        # Prefer the nearest explicitly requested project for overlapping directories.
        for binding, paths in sorted(
            groups.items(), key=lambda g: -len(g[0].root.parts)
        ):
            root = binding.root
            ws = self.workspace(root)
            local_start = perf_counter()
            engines: set[str] = set()
            new = Counter()
            outcome: Outcome = "failed"
            partial = False
            label = (
                paths[0].relative_to(root).as_posix() if len(set(paths)) == 1 else "."
            )
            try:
                candidates = await asyncio.to_thread(_scan_paths, paths)
                binding.check_active()
                project_runs: ProjectRuns = {}
                for path, full in candidates.items():
                    binding.check_active()
                    if path in seen:
                        continue
                    seen.add(path)
                    rel = path.relative_to(root).as_posix()
                    epoch = ws.binding_epoch
                    stamp = await asyncio.to_thread(file_stamp, path)
                    binding.check_active()
                    if ws.binding_epoch != epoch:
                        raise RuntimeError("LSP Lens workspace changed during scan")
                    ws.file_checks.pop(rel, None)
                    if any(k[1] == rel and rows for k, rows in ws.introduced.items()):
                        await self.pool.invalidate_files(root, {path}, timeout)
                        binding.check_active()
                    check = await check_in_scan(
                        self.pool, root, path, timeout, full, project_runs
                    )
                    binding.check_active()
                    await self._remember_check(root, path, stamp, check, ws, epoch)
                    binding.check_active()
                    if ws.binding_epoch != epoch:
                        raise RuntimeError("LSP Lens workspace changed during scan")
                    result = check.diagnostics + incomplete(rel, check.failures)
                    _reconcile_file_introduced(ws, rel, check)
                    added = Counter(map(fingerprint, check.diagnostics)) - Counter(
                        map(fingerprint, ws.diagnostics.get(rel, []))
                    )
                    for fp, count in added.items():
                        new[fp[0]] += count
                    ws.diagnostics[rel] = result
                    ws.failures[rel] = check.failures
                    rows.extend(
                        d.model_copy(update={"path": path.as_posix()})
                        if len(groups) > 1
                        else d
                        for d in result
                    )
                    engines.update(check.runners)
                    partial = partial or bool(check.failures)
                outcome = "incomplete" if partial else "ok"
            finally:
                self.activity(
                    binding,
                    "lsp_diagnostics",
                    label,
                    local_start,
                    engines,
                    new["error"],
                    new["warning"],
                    outcome,
                )
            runners.update(engines)
        return ScanResponse(
            workspace=str(next(iter(groups)).root) if len(groups) == 1 else "__all__",
            scanned_files=len(seen),
            duration_ms=(perf_counter() - start) * 1000,
            runners=sorted(runners),
            error_count=sum(d.severity == "error" for d in rows),
            warning_count=sum(d.severity == "warning" for d in rows),
            diagnostics=select_severity(rows, severity),
        )

    @contextmanager
    def observe(self, binding: Binding, tool: str, path: Path) -> Iterator[set[str]]:
        binding.check_active()
        start = perf_counter()
        engines: set[str] = set()
        outcome: Outcome = "failed"
        try:
            yield engines
            binding.check_active()
            outcome = "ok"
        finally:
            self.activity(
                binding,
                tool,
                path.relative_to(binding.root).as_posix(),
                start,
                engines,
                0,
                0,
                outcome,
            )


BROKER = Broker()
