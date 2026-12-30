import ast
import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from _thread import LockType
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic, perf_counter
from typing import IO, NamedTuple
from weakref import WeakValueDictionary

import yaml

from .lsp_client import (
    SERVER_ARGS,
    SERVERS,
    LspError,
    LspPool,
    command,
    project_root,
    utf16_column,
    venv_script_dirs,
)
from .models import DiagnosticItem, Severity, ToolchainItem

LANG = {
    ".py": "python",
    ".pyi": "python",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".vue": "vue",
    ".rs": "rust",
    ".go": "go",
}
SKIP = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "target",
    "dist",
    "build",
    "__pycache__",
    ".ruff_cache",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    ".kt",
}
NODE_MODULE_ERRORS = (
    "Unexpected token 'export'",
    "Cannot use import statement outside a module",
    "Failed to load the ES module",
)
BUILTINS = {"python": "python-ast", "json": "json", "yaml": "yaml", "toml": "toml"}
CLI = {
    "ruff": ["python"],
    "pyright": ["python"],
    "node": ["javascript"],
    "biome": ["javascript", "typescript"],
    "oxlint": ["javascript", "typescript"],
    "eslint": ["javascript", "typescript", "vue"],
    "tsc": ["typescript"],
    "vue-tsc": ["vue"],
    "cargo": ["rust"],
    "go": ["go"],
}


PROJECT_MARKERS = (
    ".git",
    "kohaku.yaml",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    ".sln",
    "tsconfig.json",
)


def infer_project_root(target: Path, fallback_root: Path) -> Path:
    resolved = target.resolve()
    fallback = fallback_root.resolve()
    return infer_under(resolved, fallback, None)


def infer_under(resolved: Path, fallback: Path, ceiling: Path | None) -> Path:
    start = resolved if resolved.is_dir() else resolved.parent
    for directory in (start, *start.parents):
        if any((directory / marker).exists() for marker in PROJECT_MARKERS) or any(
            p.is_file() for p in directory.glob("*.sln")
        ):
            return directory
        if directory == ceiling:
            break
    return fallback if resolved.is_relative_to(fallback) else start


def resolve_target(default_root: Path, value: str | None) -> tuple[Path, Path]:
    if value is None:
        root = default_root.resolve()
        return root, root
    raw = Path(value).expanduser()
    target = (default_root / raw).resolve()
    return infer_project_root(target, default_root), target


def within(root: Path, value: str) -> Path:
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Path must stay inside the workspace")
    return path


def git_files(root: Path) -> list[Path] | None:
    git = shutil.which("git")
    if git is None:
        return None
    argv = [git, "-C", str(root)]
    try:
        worktree = subprocess.run(
            [*argv, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            check=False,
            timeout=5,
            env={**os.environ, "LC_ALL": "C"},
        )
    except FileNotFoundError:
        return None
    if (
        worktree.returncode != 0
        and b"not a git repository" not in worktree.stderr.lower()
    ):
        raise OSError("Could not determine the Git workspace")
    if worktree.stdout.strip() != b"true":
        return None
    listed = subprocess.run(
        [*argv, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        check=False,
        timeout=5,
    )
    if listed.returncode != 0:
        raise OSError("Could not enumerate workspace files with Git")
    return [root / os.fsdecode(name) for name in listed.stdout.split(b"\0") if name]


def walked_files(root: Path) -> Iterator[Path]:
    for directory, folders, names in os.walk(root):
        folders[:] = sorted(n for n in folders if n not in SKIP)
        for name in sorted(names):
            yield Path(directory, name)


def files(root: Path, languages: set[str]) -> list[Path]:
    root = root.resolve()
    found: set[Path] = set()
    tracked = git_files(root)
    candidates: Iterable[Path] = tracked if tracked is not None else walked_files(root)
    for candidate in candidates:
        if LANG.get(candidate.suffix.lower()) not in languages or SKIP.intersection(
            candidate.relative_to(root).parts[:-1]
        ):
            continue
        path = candidate.resolve()
        if (
            path.is_relative_to(root)
            and not SKIP.intersection(path.relative_to(root).parts[:-1])
            and path.is_file()
        ):
            found.add(path)
    return sorted(found)


def binary(root: Path, name: str) -> str | None:
    dirs = [
        *venv_script_dirs(root, (".venv",)),
        root / "node_modules" / ".bin",
        Path(sys.executable).parent,
    ]
    return shutil.which(name, path=os.pathsep.join(map(str, dirs))) or shutil.which(
        name
    )


def select_server(
    root: Path, cwd: Path, language: str
) -> tuple[str | None, str | None]:
    return _select_server(root, cwd, language, None)


def _select_server(
    root: Path, cwd: Path, language: str, binaries: dict[str, str | None] | None
) -> tuple[str | None, str | None]:
    for name in SERVERS.get(language, ()):
        exe = binary(root, name) if binaries is None else binaries.get(name)
        if not exe and cwd != root:
            # Preserve workspace/PATH priority over a nested Rust project.
            exe = (
                binary(cwd, name)
                if binaries is None
                else tool_environment(cwd).binaries.get(name)
            )
        if exe:
            return name, str(Path(exe).absolute())
    return None, None


def item(
    root: Path,
    path: Path,
    lines: list[str],
    line: int,
    column: int,
    end_line: int,
    end_column: int,
    severity: Severity,
    source: str,
    code: str,
    message: str,
) -> DiagnosticItem:
    return DiagnosticItem(
        path=path.relative_to(root).as_posix(),
        line=max(1, line),
        column=max(1, column),
        end_line=max(1, end_line),
        end_column=max(1, end_column),
        severity=severity,
        source=source,
        code=code,
        message=message,
        line_text=lines[line - 1] if 0 < line <= len(lines) else "",
        is_new=False,
    )


def syntax(root: Path, path: Path, language: str, text: str) -> list[DiagnosticItem]:
    parser = {
        "python": ast.parse,
        "json": json.loads,
        "yaml": yaml.safe_load,
        "toml": tomllib.loads,
    }[language]
    try:
        parser(text)
    except SyntaxError as exc:
        line, col = exc.lineno or 1, exc.offset or 1
        return [
            item(
                root,
                path,
                text.splitlines(),
                line,
                col,
                exc.end_lineno or line,
                exc.end_offset or col,
                "error",
                BUILTINS[language],
                "syntax",
                exc.msg,
            )
        ]
    except (ValueError, yaml.YAMLError) as exc:
        mark = getattr(exc, "problem_mark", None)
        match = re.search(r"at line (\d+), column (\d+)", str(exc))
        line = (
            mark.line + 1
            if mark
            else getattr(exc, "lineno", int(match[1]) if match else 1) or 1
        )
        col = (
            mark.column + 1
            if mark
            else getattr(exc, "colno", int(match[2]) if match else 1) or 1
        )
        return [
            item(
                root,
                path,
                text.splitlines(),
                line,
                col,
                line,
                col,
                "error",
                BUILTINS[language],
                "syntax",
                str(exc),
            )
        ]
    return []


def lsp_items(
    root: Path, path: Path, text: str | list[str], source: str, rows: list[dict]
) -> list[DiagnosticItem]:
    lines = text.splitlines() if isinstance(text, str) else text

    def column(pos: dict[str, int]) -> int:
        index, units = pos["line"], pos["character"]
        if source == "pyright" or not 0 <= index < len(lines):
            # The standalone CLI already supplies its own column convention.
            return units + 1
        return utf16_column(lines[index], units) + 1

    severities: dict[int, Severity] = {1: "error", 2: "warning", 3: "info", 4: "hint"}
    result = []
    for row in rows:
        a, b = row["range"]["start"], row["range"]["end"]
        result.append(
            item(
                root,
                path,
                lines,
                a["line"] + 1,
                column(a),
                b["line"] + 1,
                column(b),
                severities.get(row.get("severity", 2), "warning"),
                source,
                str(row.get("code", "")),
                row["message"],
            )
        )
    return result


@dataclass(frozen=True, slots=True)
class Check:
    diagnostics: list[DiagnosticItem]
    runners: list[str]
    failures: dict[str, str]
    elapsed: float


def _write_stdin(source: IO[bytes], data: bytes) -> None:
    source.write(data)
    source.seek(0)


def _read_output(output: IO[bytes]) -> str:
    output.seek(0)
    return output.read().decode("utf-8", errors="replace")


async def run(
    root: Path,
    argv: list[str],
    timeout: float,
    env: dict[str, str] | None,
    stdin: bytes | None,
) -> tuple[int, str]:
    # File-backed I/O avoids waiting on inherited subprocess pipes.
    async with AsyncExitStack() as stack:
        output = await asyncio.to_thread(tempfile.TemporaryFile)
        stack.push_async_callback(asyncio.to_thread, output.close)
        source = None
        if stdin is not None:
            source = await asyncio.to_thread(tempfile.TemporaryFile)
            stack.push_async_callback(asyncio.to_thread, source.close)
            await asyncio.to_thread(_write_stdin, source, stdin)
        p = await asyncio.create_subprocess_exec(
            *argv,
            cwd=root,
            env=env,
            stdin=source,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            async with asyncio.timeout(timeout):
                await p.wait()
        except (TimeoutError, asyncio.CancelledError):
            if p.returncode is None:
                p.kill()
            await p.wait()
            raise
        return p.returncode or 0, await asyncio.to_thread(_read_output, output)


def eslint_config(root: Path) -> bool:
    if any(root.glob("eslint.config.*")) or any(root.glob(".eslintrc*")):
        return True
    manifest = root / "package.json"
    if not manifest.is_file():
        return False
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return isinstance(data, dict) and "eslintConfig" in data
    except json.JSONDecodeError:
        return False  # The JSON syntax runner reports malformed package manifests.


class _Issue(NamedTuple):
    line: int
    column: int
    end_line: int
    end_column: int
    severity: Severity
    source: str
    code: str
    message: str


type _ProjectIssues = dict[Path, list[_Issue]]
type ProjectRuns = dict[tuple[Path, str], asyncio.Task[_ProjectIssues]]
_PROJECT_TOOLS = {"cargo", "tsc", "vue-tsc", "go"}


def _parse_project(cwd: Path, name: str, output: str, code: int) -> _ProjectIssues:
    issues: _ProjectIssues = {}
    paths: dict[str, Path] = {}

    def add(filename: str, issue: _Issue) -> None:
        if filename not in paths:
            paths[filename] = (cwd / filename).resolve()
        issues.setdefault(paths[filename], []).append(issue)

    if name == "cargo":
        for line in output.splitlines():
            if not line.startswith("{"):
                continue
            row = json.loads(line)
            if row.get("reason") != "compiler-message":
                continue
            x = row["message"]
            for s in x["spans"]:
                if s["is_primary"]:
                    add(
                        s["file_name"],
                        _Issue(
                            s["line_start"],
                            s["column_start"],
                            s["line_end"],
                            s["column_end"],
                            "error" if x["level"] == "error" else "warning",
                            name,
                            (x.get("code") or {}).get("code", ""),
                            x["message"],
                        ),
                    )
    else:
        pattern = (
            r"^(.+)\((\d+),(\d+)\): (error|warning) (\w+): (.+)$"
            if name in {"tsc", "vue-tsc"}
            else r"^(.+?):(\d+):(\d+): ()()(.*)$"
        )
        for match in re.finditer(pattern, output, re.MULTILINE):
            row_num, col = int(match[2]), int(match[3])
            add(
                match[1],
                _Issue(
                    row_num,
                    col,
                    row_num,
                    col,
                    "warning" if match[4] == "warning" else "error",
                    name,
                    match[5],
                    match[6].strip(),
                ),
            )
    if code and not issues:
        raise ValueError(output.strip()[:500] or f"exit status {code}")
    return issues


def parse_cli(
    root: Path,
    path: Path,
    text: str,
    name: str,
    output: str,
    cwd: Path,
    source_lines: list[str],
) -> list[DiagnosticItem]:
    def make(
        line: int, col: int, end: int, ec: int, level: Severity, code: str, msg: str
    ) -> DiagnosticItem:
        return item(
            root, path, source_lines, line, col, end, ec, level, name, code, msg
        )

    if name == "ruff":
        return [
            make(
                x["location"]["row"],
                x["location"]["column"],
                x["end_location"]["row"],
                x["end_location"]["column"],
                "error"
                if x["code"] in {"F821", "F822", "F823", "invalid-syntax"}
                else "warning",
                x["code"],
                x["message"],
            )
            for x in json.loads(output)
        ]
    if name == "pyright":
        return lsp_items(
            root,
            path,
            source_lines,
            name,
            [
                {
                    **x,
                    "severity": {"error": 1, "warning": 2, "information": 3}.get(
                        x["severity"], 3
                    ),
                    "code": x.get("rule", ""),
                }
                for x in json.loads(output)["generalDiagnostics"]
                if Path(x["file"]).resolve() == path
            ],
        )
    if name == "eslint":
        return [
            make(
                x.get("line", 1),
                x.get("column", 1),
                x.get("endLine", x.get("line", 1)),
                x.get("endColumn", x.get("column", 1)),
                "error" if x["severity"] == 2 else "warning",
                x.get("ruleId") or "syntax",
                x["message"],
            )
            for f in json.loads(output)
            for x in f["messages"]
        ]
    if name == "node":
        lines = output.splitlines()
        error_at = next(
            (i for i, line in enumerate(lines) if line.startswith("SyntaxError:")),
            len(lines),
        )
        location = next(
            (
                (i, match)
                for i in range(error_at - 1, -1, -1)
                if (
                    match := re.fullmatch(
                        r"(?:\[eval\]|\[stdin\]|<stdin>|.+\.m?[jc]s):(\d+)(?::(\d+))?",
                        lines[i],
                    )
                )
            ),
            None,
        )
        if location is None or error_at == len(lines):
            raise ValueError(output.strip() or "No Node syntax result")
        header_at, match = location
        line = int(match[1])
        caret = lines[header_at + 2] if header_at + 2 < error_at else ""
        col = (
            int(match[2])
            if match[2]
            else caret.index("^") + 1
            if re.fullmatch(r"[ \t]*\^+\s*", caret)
            else 1
        )
        error = lines[error_at]
        return [
            make(
                line,
                col,
                line,
                col,
                "error",
                "syntax",
                error.removeprefix("SyntaxError: ").strip(),
            )
        ]
    if name in {"biome", "oxlint"}:
        data = json.loads(output)
        result = []
        encoded = None
        starts = [0]
        for x in data["diagnostics"]:
            loc = x.get("location", {})
            labels = x.get("labels", [])
            span = loc.get("span")
            if span:
                if encoded is None:
                    encoded = text.encode("utf-8")
                    starts.extend(m.end() for m in re.finditer(b"\n", encoded))
                offset = span[0]
                line = bisect_right(starts, offset)
                prefix = encoded[starts[line - 1] : offset]
                col = len(prefix.decode(errors="ignore")) + 1
            else:
                label = labels[0].get("span", {}) if labels else {}
                line = label.get("line", 1)
                col = label.get("column", 1)
            result.append(
                make(
                    line,
                    col,
                    line,
                    col,
                    "error" if x.get("severity") == "error" else "warning",
                    str(x.get("category", x.get("code", ""))),
                    str(x.get("description", x.get("message", ""))),
                )
            )
        return result
    issues = _parse_project(cwd, name, output, 0)
    return [item(root, path, source_lines, *issue) for issue in issues.get(path, ())]


async def cli_output(
    root: Path, path: Path, name: str, exe: str, timeout: float
) -> tuple[int, str]:
    args = {
        "ruff": ["check", "--output-format", "json", "--no-cache", str(path)],
        "pyright": ["--outputjson", str(path)],
        "node": ["--check", str(path)],
        "biome": ["lint", "--reporter=json", str(path)],
        "oxlint": ["--format=json", str(path)],
        "eslint": ["--format", "json", str(path)],
        "tsc": ["--noEmit", "--pretty", "false"],
        "vue-tsc": ["--noEmit", "--pretty", "false"],
        "go": ["vet", "./..."],
    }
    if name == "cargo":
        env = dict(os.environ)
        env.pop("CARGO_TARGET_DIR", None)
        target = await asyncio.to_thread(
            tempfile.TemporaryDirectory, prefix="lsp-lens-cargo-"
        )
        try:
            code, out = await run(
                root,
                await asyncio.to_thread(
                    command, exe, ["check", "--message-format=json", "--target-dir", target.name]
                ),
                timeout,
                env,
                None,
            )
        finally:
            await asyncio.to_thread(target.cleanup)
    else:
        argv = (
            [sys.executable, "-m", "ruff", *args[name]]
            if name == "ruff" and exe == sys.executable
            else await asyncio.to_thread(command, exe, args[name])
        )
        code, out = await run(root, argv, timeout, None, None)
    return code, out


async def _project_run(
    cwd: Path, path: Path, name: str, exe: str, timeout: float
) -> _ProjectIssues:
    code, out = await cli_output(cwd, path, name, exe, timeout)
    return await asyncio.to_thread(_parse_project, cwd, name, out, code)


def _parse_file(
    root: Path,
    path: Path,
    text: str,
    source_lines: list[str],
    name: str,
    code: int,
    out: str,
) -> list[DiagnosticItem]:
    if code == 0 and (name == "node" or not out.strip()):
        return []
    result = parse_cli(root, path, text, name, out, root, source_lines)
    if code and not result:
        raise ValueError(out.strip()[:500] or f"exit status {code}")
    return result


async def cli(
    root: Path,
    path: Path,
    text: str,
    source_lines: list[str],
    name: str,
    exe: str,
    timeout: float,
    project_runs: ProjectRuns,
) -> list[DiagnosticItem]:
    cwd = (
        await asyncio.to_thread(project_root, root, path, "rust")
        if name == "cargo"
        else root
    )
    return await _cli(
        root, cwd, path, text, source_lines, name, exe, timeout, project_runs
    )


async def _cli(
    root: Path,
    cwd: Path,
    path: Path,
    text: str,
    source_lines: list[str],
    name: str,
    exe: str,
    timeout: float,
    project_runs: ProjectRuns,
) -> list[DiagnosticItem]:
    if name in _PROJECT_TOOLS:
        key = (cwd, name)
        if key not in project_runs:
            project_runs[key] = asyncio.create_task(
                _project_run(cwd, path, name, exe, timeout)
            )
        issues = await project_runs[key]
        return [
            item(root, path, source_lines, *issue) for issue in issues.get(path, ())
        ]

    started = perf_counter()
    code, out = await cli_output(root, path, name, exe, timeout)
    if (
        name == "node"
        and code
        and path.suffix.lower() == ".js"
        and any(error in out for error in NODE_MODULE_ERRORS)
    ):
        stdin = await asyncio.to_thread(text.encode, "utf-8")
        remaining = timeout - (perf_counter() - started)
        if remaining <= 0:
            raise TimeoutError
        code, out = await run(
            root,
            await asyncio.to_thread(command, exe, ["--check", "--input-type=module"]),
            remaining,
            None,
            stdin,
        )
    return await asyncio.to_thread(
        _parse_file, root, path, text, source_lines, name, code, out
    )


def executable(root: Path, name: str) -> str | None:
    return binary(root, name) or (
        sys.executable if name == "ruff" and importlib.util.find_spec("ruff") else None
    )


async def check_file(
    pool: LspPool, root: Path, path: Path, timeout: float, full: bool
) -> Check:
    return await check_in_scan(pool, root, path, timeout, full, {})


@dataclass(frozen=True, slots=True)
class _PreparedFile:
    language: str
    text: str
    lines: list[str]
    cwd: Path
    tools: list[tuple[str, str]]
    server: str | None
    lsp: str | None
    cargo_fallback: str | None


def prepare_file(
    root: Path, path: Path, full: bool, start: float
) -> Check | _PreparedFile:
    language = LANG.get(path.suffix.lower())
    if language is None:
        return Check(
            [], [], {"language": "No diagnostic runner for this file type"}, 0.0
        )
    syntax_only = language in {"json", "yaml", "toml"}
    limit = 2 if syntax_only else 4
    if path.stat().st_size > limit * 1024 * 1024:
        error = f"Skipped file larger than {limit} MiB"
        return Check([], [], {"input": error}, (perf_counter() - start) * 1000)

    text = path.read_text(encoding="utf-8-sig")
    if language in BUILTINS:
        diagnostics = syntax(root, path, language, text)
        if diagnostics or syntax_only:
            return Check(
                diagnostics, [BUILTINS[language]], {}, (perf_counter() - start) * 1000
            )
    cwd = project_root(root, path, language)
    if language == "rust" and not (cwd / "Cargo.toml").is_file():
        error = "No Cargo.toml found inside the workspace"
        return Check([], [], {language: error}, (perf_counter() - start) * 1000)

    env = tool_environment(root)
    server, lsp = _select_server(root, cwd, language, env.binaries)
    names = {
        "python": ["ruff"] + ([] if lsp else ["pyright"]),
        "javascript": ["node", "biome", "oxlint", "eslint"],
        "typescript": ["biome", "oxlint"] + ([] if lsp else ["tsc"]),
        "vue": [] if lsp else ["vue-tsc"],
        "rust": ["cargo"] if full and not lsp else [],
        "go": [] if lsp else ["go"],
    }[language]
    tools = [
        (name, exe)
        for name in names
        if (name != "node" or path.suffix.lower() != ".jsx")
        and (name != "eslint" or env.eslint_configured)
        and (exe := env.binaries.get(name))
    ]
    fallback = (
        env.binaries.get("cargo") if language == "rust" and full and lsp else None
    )
    return _PreparedFile(
        language, text, text.splitlines(), cwd, tools, server, lsp, fallback
    )


async def check_in_scan(
    pool: LspPool,
    root: Path,
    path: Path,
    timeout: float,
    full: bool,
    project_runs: ProjectRuns,
) -> Check:
    start = perf_counter()
    prepared = await asyncio.to_thread(prepare_file, root, path, full, start)
    if isinstance(prepared, Check):
        return prepared
    language = prepared.language
    text, lines, cwd = prepared.text, prepared.lines, prepared.cwd
    failures: dict[str, str] = {}
    diagnostics: list[DiagnosticItem] = []
    runners = [BUILTINS[language]] if language in BUILTINS else []

    async def task(
        name: str, exe: str, is_lsp: bool
    ) -> tuple[str, list[DiagnosticItem], str]:
        try:
            if is_lsp:
                rows = await pool.call(
                    root, language, exe, timeout, "diagnostics", path, text, {}
                )
                return name, await asyncio.to_thread(lsp_items, root, path, lines, name, rows), ""
            result = await _cli(
                root, cwd, path, text, lines, name, exe, timeout, project_runs
            )
            return name, result, ""
        except TimeoutError:
            return name, [], f"Timed out after {timeout * 1000:g} ms"
        except (OSError, ValueError, LspError, KeyError) as exc:
            return name, [], f"{type(exc).__name__}: {exc}"

    jobs = [task(name, exe, False) for name, exe in prepared.tools]
    if prepared.lsp and prepared.server:
        jobs.append(task(prepared.server, prepared.lsp, True))
    if not jobs and not runners:
        failures[language] = "No supported diagnostic runner is installed"
    for name, rows, error in await asyncio.gather(*jobs):
        runners.append(name)
        diagnostics.extend(rows)
        if error:
            failures[name] = error
    if prepared.cargo_fallback and prepared.server in failures:
        name, rows, error = await task("cargo", prepared.cargo_fallback, False)
        runners.append(name)
        diagnostics.extend(rows)
        if error:
            failures[name] = error
    return Check(diagnostics, runners, failures, (perf_counter() - start) * 1000)


_TOOLS = CLI | {
    name: [lang for lang, servers in SERVERS.items() if name in servers]
    for name in SERVER_ARGS
}


@dataclass(frozen=True, slots=True)
class ToolEnvironment:
    root: Path
    binaries: dict[str, str | None]
    eslint_configured: bool


_ENV_CACHE: dict[tuple[Path, str], tuple[float, ToolEnvironment]] = {}
_ENV_LOCK = Lock()
_ENV_PROBES: WeakValueDictionary[tuple[Path, str], LockType] = WeakValueDictionary()


def tool_environment(root: Path | None) -> ToolEnvironment:
    directory = root if root is not None else Path.cwd()
    key = directory, os.environ.get("PATH", "")
    with _ENV_LOCK:
        cached = _ENV_CACHE.get(key)
        if cached is not None and monotonic() < cached[0]:
            return cached[1]
        probe = _ENV_PROBES.setdefault(key, Lock())
    # Coalesce concurrent misses without serializing unrelated workspaces.
    with probe:
        with _ENV_LOCK:
            cached = _ENV_CACHE.get(key)
            if cached is not None and monotonic() < cached[0]:
                return cached[1]
        env = ToolEnvironment(
            directory,
            {name: executable(directory, name) for name in _TOOLS},
            eslint_config(directory),
        )
        with _ENV_LOCK:
            if key not in _ENV_CACHE and len(_ENV_CACHE) >= 32:
                del _ENV_CACHE[next(iter(_ENV_CACHE))]
            _ENV_CACHE[key] = monotonic() + 30.0, env
        return env


def toolchain(
    pool: LspPool, root: Path | ToolEnvironment, failures: dict[str, str]
) -> list[ToolchainItem]:
    # The HTTP path supplies an already probed environment; pool state stays on its owning loop.
    env = tool_environment(root) if isinstance(root, Path) else root
    rows = [
        ToolchainItem(
            id=n,
            label=n,
            kind="builtin",
            languages=[lang],
            available=True,
            binary_path=None,
            state="ready",
            last_latency_ms=None,
            detail="Built-in syntax check",
        )
        for lang, n in BUILTINS.items()
    ]
    for name, languages in sorted(_TOOLS.items()):
        exe = env.binaries[name]
        active = next(
            (
                c
                for key, c in pool.clients.items()
                if env.root in pool.owners.get(key, ()) and c.server == name
            ),
            None,
        )
        exe = active.binary if active else exe
        err = failures.get(name)
        enabled = name != "eslint" or env.eslint_configured
        rows.append(
            ToolchainItem(
                id=name,
                label=name,
                kind="lsp" if name in SERVER_ARGS else "linter",
                languages=languages,
                available=bool(exe),
                binary_path=exe,
                state="error"
                if err
                else "missing"
                if not exe
                else "warm"
                if active
                else "idle",
                last_latency_ms=active.last_latency_ms if active else None,
                detail=err
                or (
                    "No ESLint project configuration"
                    if not enabled
                    else "Available"
                    if exe
                    else "Not installed"
                ),
            )
        )
    return rows
