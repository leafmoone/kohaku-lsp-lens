import ast
import asyncio
import re
from codecs import BOM_UTF8
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from kohakuterrarium.utils.logging import get_logger

from .broker import BROKER, Binding
from .lsp_client import LspError, LspPool, project_root, uri_path, utf16_column
from .models import NavigationArgs, OutlineResponse, RenameArgs, SymbolNode
from .runners import LANG, files, resolve_target, select_server, within

logger = get_logger(__name__)

KINDS = {
    5: "class",
    6: "method",
    9: "constructor",
    10: "enum",
    11: "interface",
    12: "function",
    13: "variable",
    23: "struct",
}


def python_symbols(text: str) -> list[SymbolNode]:
    return ast_symbols(ast.parse(text))


def ast_symbols(tree: ast.Module) -> list[SymbolNode]:
    def walk(nodes: list[ast.stmt], parent: str) -> list[SymbolNode]:
        result = []
        for n in nodes:
            if not isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            qual = f"{parent}.{n.name}" if parent else n.name
            if isinstance(n, ast.ClassDef):
                args = ", ".join(map(ast.unparse, [*n.bases, *n.keywords]))
                kind = "class"
                sig = f"class {n.name}({args})" if args else f"class {n.name}"
            else:
                kind = (
                    "async function"
                    if isinstance(n, ast.AsyncFunctionDef)
                    else "function"
                )
                sig = f"{'async ' if isinstance(n, ast.AsyncFunctionDef) else ''}def {n.name}({ast.unparse(n.args)})"
                if n.returns is not None:
                    sig += f" -> {ast.unparse(n.returns)}"
            result.append(
                SymbolNode(
                    name=n.name,
                    qualname=qual,
                    kind=kind,
                    start_line=min([n.lineno, *[d.lineno for d in n.decorator_list]]),
                    end_line=n.end_lineno or n.lineno,
                    signature=sig,
                    decorators=["@" + ast.unparse(d) for d in n.decorator_list],
                    doc=(ast.get_docstring(n) or "").partition("\n")[0],
                    children=walk(n.body, qual),
                )
            )
        return result

    return walk(tree.body, "")


MASK = re.compile(
    r'//[^\n]*|/\*[\s\S]*?\*/|<!--[\s\S]*?-->|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`'
)
DECL = re.compile(
    r"(?m)(?:^|(?<=[;{}]))\s*(?:export\s+|default\s+|pub(?:\([^)]*\))?\s+|async\s+|static\s+|public\s+|private\s+|protected\s+)*(?:(class|interface|enum|struct|function|fn|func|impl|type)\s+(?:\([^\n{}]*\)\s*)?([\w$]+)|(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s+)?[^;\n]*?=>|([\w$]+)\s*(?=\())[^;{}\n]*\{"
)


def structural_symbols(text: str) -> list[SymbolNode]:
    clean = MASK.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text)
    opens = []
    ends = {}
    for match in re.finditer(r"[{}]", clean):
        if match[0] == "{":
            opens.append(match.start())
        elif opens:
            ends[opens.pop()] = match.start()
    roots = []
    stack = []
    for m in DECL.finditer(clean):
        kind, name, arrow, method = m.groups()
        name = name or arrow or method
        brace = m.end() - 1
        while stack and brace > stack[-1][0]:
            stack.pop()
        if (
            not name
            or brace not in ends
            or (
                method
                and (
                    not stack
                    or stack[-1][1].kind not in {"class", "interface", "impl", "struct"}
                )
            )
        ):
            continue
        kind = kind or ("method" if method else "function")
        begin = (
            m.start()
            + len(clean[m.start() : brace])
            - len(clean[m.start() : brace].lstrip())
        )
        parent = stack[-1][1] if stack else None
        node = SymbolNode(
            name=name,
            qualname=f"{parent.qualname}.{name}" if parent else name,
            kind=kind,
            start_line=text.count("\n", 0, begin) + 1,
            end_line=text.count("\n", 0, ends[brace]) + 1,
            signature=text[begin:brace].strip(),
            decorators=[],
            doc="",
            children=[],
        )
        (parent.children if parent else roots).append(node)
        stack.append((ends[brace], node))
    return roots


def flatten(nodes: list[SymbolNode]) -> list[SymbolNode]:
    return [child for node in nodes for child in [node, *flatten(node.children)]]


def lsp_symbols(rows: list[dict], parent: str, lines: list[str]) -> list[SymbolNode]:
    result = []
    for row in rows:
        location = row.get("range") or row["location"]["range"]
        start = location["start"]["line"] + 1
        end = location["end"]["line"] + 1
        name = row["name"]
        qual = f"{parent}.{name}" if parent else name
        result.append(
            SymbolNode(
                name=name,
                qualname=qual,
                kind=KINDS.get(row["kind"], "symbol"),
                start_line=start,
                end_line=max(start, end),
                signature=row.get("detail")
                or (lines[start - 1].strip() if start <= len(lines) else name),
                decorators=[],
                doc="",
                children=lsp_symbols(row.get("children", []), qual, lines),
            )
        )
    return result


def symbol_server(
    root: Path, path: Path | None, language: str
) -> tuple[str | None, str | None]:
    cwd = project_root(root, path, language) if path is not None else root
    if language == "rust" and not (cwd / "Cargo.toml").is_file():
        return None, None
    return select_server(root, cwd, language)


def query_target(scope: Binding | Path, filename: str | None) -> tuple[Binding, Path]:
    if isinstance(scope, Binding):
        return scope, within(scope.root, filename) if filename else scope.root
    project, path = resolve_target(scope, filename)
    return Binding(project, "", ""), path


async def outline(
    pool: LspPool, root: Binding | Path, filename: str, timeout: float
) -> OutlineResponse:
    binding, path = query_target(root, filename)
    with BROKER.observe(binding, "lsp_outline", path) as engines:
        text = path.read_text(encoding="utf-8-sig")
        tree = await _outline(pool, binding.root, path, text, timeout)
        engines.add(tree.source_engine)
        return tree


async def _outline(
    pool: LspPool, root: Path, path: Path, text: str, timeout: float
) -> OutlineResponse:
    lines = text.splitlines()
    language = LANG.get(path.suffix.lower(), "text")
    server, exe = symbol_server(root, path, language)
    if language == "python":
        nodes = python_symbols(text)
        engine = "python-ast"
    else:
        nodes, engine = structural_symbols(text), "structure"
        if exe and server:
            try:
                rows = await pool.call(
                    root,
                    language,
                    exe,
                    timeout,
                    "textDocument/documentSymbol",
                    path,
                    text,
                    {"textDocument": {"uri": path.as_uri()}},
                )
                nodes, engine = lsp_symbols(rows or [], "", lines), server
            except (LspError, OSError, TimeoutError) as exc:
                logger.warning(
                    "Document symbols fell back to structure",
                    server=server,
                    error=str(exc),
                )
    return OutlineResponse(
        workspace=str(root),
        path=path.relative_to(root).as_posix(),
        language=language,
        line_count=len(lines),
        source_engine=engine,
        symbols=nodes,
    )


async def read_symbol(
    pool: LspPool,
    root: Path | Binding,
    filename: str,
    symbols: list[str],
    timeout: float,
) -> str:
    binding, path = query_target(root, filename)
    with BROKER.observe(binding, "lsp_read_symbol", path) as engines:
        text = path.read_text(encoding="utf-8-sig")
        tree = await _outline(pool, binding.root, path, text, timeout)
        engines.add(tree.source_engine)
        nodes, lines = flatten(tree.symbols), text.splitlines()
        return "\n\n".join(_symbol_text(tree, nodes, lines, name) for name in symbols)


def _symbol_text(
    result: OutlineResponse, nodes: list[SymbolNode], text: list[str], symbol: str
) -> str:
    matches = [s for s in nodes if s.qualname == symbol] or [
        s for s in nodes if s.name == symbol
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Symbol not found or ambiguous: {symbol}; use its qualified name"
        )
    n = matches[0]
    return (
        f"{result.path}:{n.start_line}-{n.end_line} ({result.source_engine})\n"
        + "\n".join(
            f"{i}: {text[i - 1]}"
            for i in range(n.start_line, min(n.end_line, len(text)) + 1)
        )
    )


def module_name(root: Path, path: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def imports(tree: ast.Module, module: str, package: bool) -> dict[str, tuple[str, str]]:
    base = module.split(".") if package else module.split(".")[:-1]
    return {
        alias.asname or alias.name: (
            ".".join(
                [
                    *base[: len(base) - node.level + 1],
                    *([node.module] if node.module else []),
                ]
            )
            if node.level
            else node.module or "",
            alias.name,
        )
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name != "*"
    }


@lru_cache(maxsize=512)
def _python_index(path: Path, module: str, mtime_ns: int, size: int):
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    names = [
        (
            n.id,
            n.lineno,
            n.col_offset + 1,
            "store" if isinstance(n.ctx, ast.Store) else "name",
        )
        for n in ast.walk(tree)
        if isinstance(n, ast.Name)
    ]
    names.extend(
        (
            n.attr,
            n.lineno,
            (
                n.end_col_offset - len(n.attr.encode())
                if n.end_col_offset
                else n.col_offset
            )
            + 1,
            "attr",
        )
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute)
    )
    return (
        flatten(ast_symbols(tree)),
        imports(tree, module, path.stem == "__init__"),
        names,
    )


def _file_index(path: Path, module: str):
    stamp = path.stat()
    return _python_index(path, module, stamp.st_mtime_ns, stamp.st_size)


def local_navigation(
    root: Path, args: NavigationArgs, path: Path | None, language: str, name: str
) -> dict:
    found = []
    target: tuple[str, str] | None = None
    if language == "python" and path is not None and args.action != "workspace_symbol":
        module = module_name(root, path)
        nodes, imported, _ = _file_index(path, module)
        target = imported.get(name)
        if target is None and any(s.qualname == name for s in nodes):
            target = module, name
    for p in files(root, {language}):
        rel = p.relative_to(root).as_posix()
        if language == "python":
            module = module_name(root, p)
            try:
                nodes, imported, names = _file_index(p, module)
            except SyntaxError:
                continue  # An invalid file cannot supply a reliable AST location.
            definitions = (
                name if target is None else target[1] if target[0] == module else None
            )
            aliases = (
                {name}
                if target is None
                else ({target[1]} if target[0] == module else set())
            )
            if target is not None:
                aliases.update(
                    alias for alias, origin in imported.items() if origin == target
                )
            if args.action != "references":
                found.extend(
                    {
                        "path": rel,
                        "line": n.start_line,
                        "column": 1,
                        "signature": n.signature,
                        "symbol": n.qualname,
                    }
                    for n in nodes
                    if (
                        name.casefold() in n.qualname.casefold()
                        if args.action == "workspace_symbol"
                        else n.name == definitions
                        and (target is None or n.qualname == definitions)
                    )
                )
                if args.action == "definition":
                    found.extend(
                        {"path": rel, "line": line, "column": col}
                        for symbol, line, col, kind in names
                        if kind == "store" and symbol == definitions
                    )
            else:
                found.extend(
                    {"path": rel, "line": line, "column": col}
                    for symbol, line, col, kind in names
                    if symbol in aliases and (kind != "attr" or target is None)
                )
        elif name:
            text = p.read_text(encoding="utf-8-sig")
            needle = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
            for i, line in enumerate(text.splitlines(), 1):
                found.extend(
                    {
                        "path": rel,
                        "line": i,
                        "column": m.start() + 1,
                        "text": line.strip(),
                    }
                    for m in needle.finditer(line)
                )
    if path is not None:
        found.sort(key=lambda x: x["path"] != path.relative_to(root).as_posix())
    return {
        "source_engine": "python-ast" if language == "python" else "identifier-search",
        "results": found[:100],
    }


async def navigation(
    pool: LspPool, root: Path | Binding, args: NavigationArgs, timeout: float
) -> dict:
    binding, path = query_target(root, args.path)
    with BROKER.observe(binding, "lsp_navigation", path) as engines:
        result = await _navigation(
            pool, binding.root, args, path if args.path else None, timeout
        )
        engines.add(str(result["source_engine"]))
        return result


async def _navigation(
    pool: LspPool, root: Path, args: NavigationArgs, path: Path | None, timeout: float
) -> dict:
    if path is not None and path.is_dir() and args.action == "workspace_symbol":
        path = None
    text = path.read_text(encoding="utf-8-sig") if path else ""
    language = LANG.get(path.suffix.lower(), "text") if path else "python"
    server, exe = symbol_server(root, path, language)
    if args.action == "workspace_symbol":
        name = args.query or ""
        method = "workspace/symbol"
        params = {"query": name}
    else:
        if path is None or args.line is None or args.column is None:
            raise ValueError(
                "path, line and column are required for this navigation action"
            )
        line, position = document_position(text, args.line, args.column)
        pos = args.column - 1
        name = next(
            (m[0] for m in re.finditer(r"[\w$]+", line) if m.start() <= pos < m.end()),
            "",
        )
        method = "textDocument/" + args.action
        params = {
            "textDocument": {"uri": path.as_uri()},
            "position": position,
        }
        if args.action == "references":
            params["context"] = {"includeDeclaration": True}
    failure = None
    if exe:
        try:
            data = await pool.call(
                root, language, exe, timeout, method, path, text, params
            )
            if data or args.action != "workspace_symbol":
                return {"source_engine": server, "results": data}
        except (LspError, OSError, TimeoutError) as exc:
            failure = f"{server}: {exc or type(exc).__name__}"
    if not name and args.action != "workspace_symbol":
        raise ValueError("No identifier at that position")
    result = await asyncio.to_thread(local_navigation, root, args, path, language, name)
    return {**result, "lsp_error": failure} if failure else result


def document_position(text: str, line: int, column: int) -> tuple[str, dict[str, int]]:
    lines = re.split(r"\r\n|\r|\n", text)
    if line > len(lines) or column > len(lines[line - 1]) + 1:
        raise ValueError("Position is outside the document")
    source = lines[line - 1]
    return source, {
        "line": line - 1,
        "character": len(source[: column - 1].encode("utf-16-le")) // 2,
    }


@dataclass(frozen=True, slots=True)
class RenameEdit:
    line: int
    start: int
    end: int
    old: str
    new: str


@dataclass(frozen=True, slots=True)
class EditedFile:
    path: Path
    original: bytes
    content: bytes
    edits: list[RenameEdit]


def edited_file(path: Path, original: bytes, rows: list[dict]) -> EditedFile:
    text = original.decode("utf-8-sig")
    breaks = list(re.finditer(r"\r\n|\r|\n", text))
    starts = [0, *(m.end() for m in breaks)]
    ends = [*(m.start() for m in breaks), len(text)]

    def offset(pos: dict) -> int:
        line = pos["line"]
        if not 0 <= line < len(starts):
            raise ValueError(f"Edit line is outside {path}")
        return starts[line] + utf16_column(
            text[starts[line] : ends[line]], pos["character"]
        )

    edits = []
    for row in rows:
        span = row["range"]
        start, end = offset(span["start"]), offset(span["end"])
        edits.append(
            RenameEdit(
                span["start"]["line"] + 1, start, end, text[start:end], row["newText"]
            )
        )
    edits.sort(key=lambda edit: (edit.start, edit.end))
    limit = len(text)
    for edit in reversed(edits):
        if not edit.start <= edit.end <= limit:
            raise ValueError(f"Invalid or overlapping edits for {path}")
        text = text[: edit.start] + edit.new + text[edit.end :]
        limit = edit.start
    content = (BOM_UTF8 if original.startswith(BOM_UTF8) else b"") + text.encode(
        "utf-8"
    )
    return EditedFile(path, original, content, edits)


def workspace_edits(root: Path, edit: dict) -> dict[Path, list[dict]]:
    documents = edit.get("documentChanges", [])
    if any("kind" in row for row in documents):
        raise LspError(
            "Rename resource operations (create, rename, delete) are not supported"
        )
    entries = [
        *edit.get("changes", {}).items(),
        *((row["textDocument"]["uri"], row["edits"]) for row in documents),
    ]
    files: dict[Path, list[dict]] = {}
    for uri, rows in entries:
        if not uri.startswith("file://"):
            raise LspError(f"Rename requires a workspace file, not {uri}")
        path = uri_path(uri)
        if not path.is_relative_to(root) or not (path := path.resolve()).is_relative_to(
            root
        ):
            raise PermissionError(f"Rename edit is outside the workspace: {path}")
        if rows:
            files.setdefault(path, []).extend(rows)
    return files


async def format_document(
    pool: LspPool, binding: Binding, path: Path, timeout: float
) -> list[EditedFile]:
    language = LANG.get(path.suffix.lower(), "text")
    server, exe = symbol_server(binding.root, path, language)
    if not exe or not server:
        raise LspError(f"No language server installed for {language} formatting")
    original = path.read_bytes()
    text = original.decode("utf-8-sig")
    with BROKER.observe(binding, "lsp_format", path) as engines:
        engines.add(server)
        rows = await pool.call(
            binding.root, language, exe, timeout, "textDocument/formatting", path, text,
            {"textDocument": {"uri": path.as_uri()},
             "options": {"tabSize": 4, "insertSpaces": True}},
        )
        binding.check_active()
        if not rows:
            return []
        if path.read_bytes() != original:
            raise LspError(f"{path} changed during formatting; read it and retry")
        file = edited_file(path, original, rows)
        return [file] if file.content != original else []


async def rename(
    pool: LspPool, binding: Binding, path: Path, args: RenameArgs, timeout: float
) -> list[EditedFile]:
    root = binding.root
    language = LANG.get(path.suffix.lower(), "text")
    server, exe = symbol_server(root, path, language)
    if not exe or not server:
        raise LspError(f"No language server installed for {language} rename")
    raw = path.read_bytes().decode("utf-8-sig")
    _, position = document_position(raw, args.line, args.column)
    with BROKER.observe(binding, "lsp_rename", path) as engines:
        engines.add(server)
        edit = await pool.call(
            root,
            language,
            exe,
            timeout,
            "textDocument/rename",
            path,
            raw,
            {
                "textDocument": {"uri": path.as_uri()},
                "position": position,
                "newName": args.new_name,
            },
        )
        binding.check_active()
        return [
            edited_file(file, file.read_bytes(), rows)
            for file, rows in workspace_edits(root, edit or {}).items()
        ]
