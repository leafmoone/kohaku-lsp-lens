import ast
import asyncio
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

import yaml

from .lsp_client import SERVERS, LspError, LspPool, command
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
}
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


def within(root: Path, value: str) -> Path:
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Path must stay inside the workspace")
    return path


def files(root: Path, languages: set[str]) -> list[Path]:
    found = []
    for directory, folders, names in os.walk(root):
        folders[:] = sorted(n for n in folders if n not in SKIP)
        for name in sorted(names):
            path = Path(directory, name)
            if LANG.get(
                path.suffix.lower()
            ) in languages and path.resolve().is_relative_to(root):
                found.append(path.resolve())
    return found


def binary(root: Path, name: str) -> str | None:
    dirs = [
        root / ".venv" / ("Scripts" if os.name == "nt" else "bin"),
        root / "node_modules" / ".bin",
        Path(sys.executable).parent,
    ]
    return shutil.which(name, path=os.pathsep.join(map(str, dirs))) or shutil.which(
        name
    )


def item(
    root: Path,
    path: Path,
    text: str,
    line: int,
    column: int,
    end_line: int,
    end_column: int,
    severity: Severity,
    source: str,
    code: str,
    message: str,
) -> DiagnosticItem:
    lines = text.splitlines()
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
                text,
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
                text,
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
    root: Path, path: Path, text: str, source: str, rows: list[dict]
) -> list[DiagnosticItem]:
    severities: dict[int, Severity] = {1: "error", 2: "warning", 3: "info", 4: "hint"}
    result = []
    for row in rows:
        a, b = row["range"]["start"], row["range"]["end"]
        result.append(
            item(
                root,
                path,
                text,
                a["line"] + 1,
                a["character"] + 1,
                b["line"] + 1,
                b["character"] + 1,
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


async def run(
    root: Path, argv: list[str], timeout: float, env: dict[str, str] | None
) -> tuple[int, str]:
    # File-backed diagnostics avoid waiting on a descendant's inherited output pipe.
    with tempfile.TemporaryFile() as output:
        p = await asyncio.create_subprocess_exec(
            *argv, cwd=root, env=env, stdout=output, stderr=asyncio.subprocess.STDOUT
        )
        try:
            async with asyncio.timeout(timeout):
                await p.wait()
        except (TimeoutError, asyncio.CancelledError):
            if p.returncode is None:
                p.kill()
            await p.wait()
            raise
        output.seek(0)
        return p.returncode or 0, output.read().decode("utf-8", errors="replace")


def eslint_config(root: Path) -> bool:
    if any(root.glob("eslint.config.*")) or any(root.glob(".eslintrc*")):
        return True
    manifest = root / "package.json"
    if not manifest.is_file():
        return False
    try:
        return "eslintConfig" in json.loads(manifest.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False  # The JSON syntax runner reports malformed package manifests.


def parse_cli(
    root: Path, path: Path, text: str, name: str, output: str
) -> list[DiagnosticItem]:
    def make(
        line: int, col: int, end: int, ec: int, level: Severity, code: str, msg: str
    ) -> DiagnosticItem:
        return item(root, path, text, line, col, end, ec, level, name, code, msg)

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
            text,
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
        location = re.search(r":(\d+)$", lines[0]) if lines else None
        error = next((x for x in lines if x.startswith("SyntaxError:")), None)
        if not location or not error:
            raise ValueError(output.strip() or "No Node syntax result")
        line = int(location[1])
        col = lines[2].index("^") + 1 if len(lines) > 2 and "^" in lines[2] else 1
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
        for x in data["diagnostics"]:
            loc = x.get("location", {})
            labels = x.get("labels", [])
            span = loc.get("span")
            if span:
                prefix = text.encode()[: span[0]].decode(errors="ignore")
                line = prefix.count("\n") + 1
                col = len(prefix.rsplit("\n", 1)[-1]) + 1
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
    if name == "cargo":
        result = []
        for row in map(
            json.loads, (line for line in output.splitlines() if line.startswith("{"))
        ):
            if row.get("reason") != "compiler-message":
                continue
            x = row["message"]
            for s in x["spans"]:
                if s["is_primary"] and (root / s["file_name"]).resolve() == path:
                    result.append(
                        make(
                            s["line_start"],
                            s["column_start"],
                            s["line_end"],
                            s["column_end"],
                            "error" if x["level"] == "error" else "warning",
                            (x.get("code") or {}).get("code", ""),
                            x["message"],
                        )
                    )
        return result
    pattern = (
        r"^(.+)\((\d+),(\d+)\): (error|warning) (\w+): (.+)$"
        if name in {"tsc", "vue-tsc"}
        else r"^(.+?):(\d+):(\d+): ()()(.*)$"
    )
    result = []
    for match in re.finditer(pattern, output, re.MULTILINE):
        if (root / match[1]).resolve() == path:
            line, col = int(match[2]), int(match[3])
            result.append(
                make(
                    line,
                    col,
                    line,
                    col,
                    "warning" if match[4] == "warning" else "error",
                    match[5],
                    match[6].strip(),
                )
            )
    return result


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
        with tempfile.TemporaryDirectory(prefix="lsp-lens-cargo-") as target:
            code, out = await run(
                root,
                command(
                    exe, ["check", "--message-format=json", "--target-dir", target]
                ),
                timeout,
                env,
            )
    else:
        argv = (
            [sys.executable, "-m", "ruff", *args[name]]
            if name == "ruff" and exe == sys.executable
            else command(exe, args[name])
        )
        code, out = await run(root, argv, timeout, None)
    return code, out


async def cli(
    root: Path,
    path: Path,
    text: str,
    name: str,
    exe: str,
    timeout: float,
    project_runs: dict[str, tuple[int, str]],
) -> list[DiagnosticItem]:
    if name in {"cargo", "tsc", "vue-tsc", "go"}:
        if name not in project_runs:
            project_runs[name] = await cli_output(root, path, name, exe, timeout)
        code, out = project_runs[name]
    else:
        code, out = await cli_output(root, path, name, exe, timeout)
    if code == 0 and (name == "node" or not out.strip()):
        return []
    result = parse_cli(root, path, text, name, out)
    elsewhere = name in {"tsc", "vue-tsc", "go", "cargo"} and bool(
        re.search(r'\(\d+,\d+\):|:\d+:\d+:|"reason":"compiler-message"', out)
    )
    if code and not result and not elsewhere:
        raise ValueError(out.strip()[:500] or f"exit status {code}")
    return result


def executable(root: Path, name: str) -> str | None:
    return binary(root, name) or (
        sys.executable if name == "ruff" and importlib.util.find_spec("ruff") else None
    )


async def check_file(
    pool: LspPool, root: Path, path: Path, timeout: float, full: bool
) -> Check:
    return await check_in_scan(pool, root, path, timeout, full, {})


async def check_in_scan(
    pool: LspPool,
    root: Path,
    path: Path,
    timeout: float,
    full: bool,
    project_runs: dict[str, tuple[int, str]],
) -> Check:
    start = perf_counter()
    language = LANG.get(path.suffix.lower())
    failures = {}
    diagnostics = []
    runners = []
    if language is None:
        return Check(
            [], [], {"language": "No diagnostic runner for this file type"}, 0.0
        )
    text = path.read_text(encoding="utf-8-sig")
    if language in BUILTINS:
        runners.append(BUILTINS[language])
        diagnostics = syntax(root, path, language, text)
    if not diagnostics:
        server = SERVERS.get(language)
        lsp = binary(root, server) if server else None
        names = {
            "python": ["ruff"] + ([] if lsp else ["pyright"]),
            "javascript": ["node", "biome", "oxlint", "eslint"],
            "typescript": ["biome", "oxlint"] + ([] if lsp else ["tsc"]),
            "vue": [] if lsp else ["vue-tsc"],
            "rust": ["cargo"]
            if full and not lsp and (root / "Cargo.toml").is_file()
            else [],
            "go": [] if lsp else ["go"],
        }.get(language, [])
        if path.suffix == ".jsx" and "node" in names:
            names.remove("node")

        async def task(
            name: str, exe: str, is_lsp: bool
        ) -> tuple[str, list[DiagnosticItem], str]:
            try:
                if is_lsp:
                    rows = await pool.call(
                        root, language, exe, timeout, "diagnostics", path, text, {}
                    )
                    return name, lsp_items(root, path, text, name, rows), ""
                return (
                    name,
                    await cli(root, path, text, name, exe, timeout, project_runs),
                    "",
                )
            except TimeoutError:
                return name, [], f"Timed out after {timeout * 1000:g} ms"
            except (OSError, ValueError, LspError, KeyError) as exc:
                return name, [], f"{type(exc).__name__}: {exc}"

        jobs = [
            task(n, e, False)
            for n in names
            if (n != "eslint" or eslint_config(root)) and (e := executable(root, n))
        ]
        if lsp and server:
            jobs.append(task(server, lsp, True))
        if not jobs and not runners:
            failures[language] = "No supported diagnostic runner is installed"
        for name, rows, error in await asyncio.gather(*jobs):
            runners.append(name)
            diagnostics.extend(rows)
            if error:
                failures[name] = error
        if (
            language == "rust"
            and full
            and server in failures
            and (root / "Cargo.toml").is_file()
            and (cargo := executable(root, "cargo"))
        ):
            name, rows, error = await task("cargo", cargo, False)
            runners.append(name)
            diagnostics.extend(rows)
            if error:
                failures[name] = error
    return Check(diagnostics, runners, failures, (perf_counter() - start) * 1000)


def toolchain(
    pool: LspPool, root: Path, failures: dict[str, str]
) -> list[ToolchainItem]:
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
    all_tools = CLI | {
        name: [lang for lang, server in SERVERS.items() if server == name]
        for name in set(SERVERS.values())
    }
    for name, languages in sorted(all_tools.items()):
        exe = executable(root, name)
        active = next(
            (
                c
                for (r, l), c in pool.clients.items()
                if r == root and l in languages and c.binary == exe
            ),
            None,
        )
        err = failures.get(name)
        enabled = name != "eslint" or eslint_config(root)
        rows.append(
            ToolchainItem(
                id=name,
                label=name,
                kind="lsp" if name in SERVERS.values() else "linter",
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
