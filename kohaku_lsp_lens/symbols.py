import ast
import asyncio
import re
from pathlib import Path

from kohakuterrarium.utils.logging import get_logger

from .broker import BROKER, Binding
from .lsp_client import SERVERS, LspError, LspPool, project_root
from .models import NavigationArgs, OutlineResponse, SymbolNode
from .runners import LANG, binary, files, resolve_target, within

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
    server = SERVERS.get(language)
    if server is None:
        return None, None
    cwd = project_root(root, path, language) if path is not None else root
    if language == "rust" and not (cwd / "Cargo.toml").is_file():
        return server, None
    return server, binary(root, server) or binary(cwd, server)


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
        tree = await _outline(pool, binding.root, path, timeout)
        engines.add(tree.source_engine)
        return tree


async def _outline(
    pool: LspPool, root: Path, path: Path, timeout: float
) -> OutlineResponse:
    text = path.read_text(encoding="utf-8-sig")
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
    pool: LspPool, root: Path | Binding, filename: str, symbol: str, timeout: float
) -> str:
    binding, path = query_target(root, filename)
    with BROKER.observe(binding, "lsp_read_symbol", path) as engines:
        tree = await _outline(pool, binding.root, path, timeout)
        engines.add(tree.source_engine)
        return _symbol_text(binding.root, tree, symbol)


def _symbol_text(root: Path, result: OutlineResponse, symbol: str) -> str:
    nodes = flatten(result.symbols)
    matches = [s for s in nodes if s.qualname == symbol] or [
        s for s in nodes if s.name == symbol
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Symbol not found or ambiguous: {symbol}; use its qualified name"
        )
    n = matches[0]
    text = within(root, result.path).read_text(encoding="utf-8-sig").splitlines()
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


def local_navigation(
    root: Path, args: NavigationArgs, path: Path | None, language: str, name: str
) -> dict:
    found = []
    target: tuple[str, str] | None = None
    if language == "python" and path is not None and args.action != "workspace_symbol":
        parsed = ast.parse(path.read_text(encoding="utf-8-sig"))
        target = imports(parsed, module_name(root, path), path.stem == "__init__").get(
            name
        )
        if target is None and any(s.name == name for s in ast_symbols(parsed)):
            target = module_name(root, path), name
    for p in files(root, {language}):
        text = p.read_text(encoding="utf-8-sig")
        rel = p.relative_to(root).as_posix()
        if language == "python":
            try:
                tree = ast.parse(text)
                nodes = flatten(ast_symbols(tree))
            except SyntaxError:
                continue  # An invalid file cannot supply a reliable AST location.
            module = module_name(root, p)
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
                    alias
                    for alias, origin in imports(
                        tree, module, p.stem == "__init__"
                    ).items()
                    if origin == target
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
                        {"path": rel, "line": n.lineno, "column": n.col_offset + 1}
                        for n in ast.walk(tree)
                        if isinstance(n, ast.Name)
                        and n.id == definitions
                        and isinstance(n.ctx, ast.Store)
                    )
            else:
                found.extend(
                    {
                        "path": rel,
                        "line": n.lineno,
                        "column": n.end_col_offset - len(n.attr.encode()) + 1
                        if isinstance(n, ast.Attribute) and n.end_col_offset
                        else n.col_offset + 1,
                    }
                    for n in ast.walk(tree)
                    if (isinstance(n, ast.Name) and n.id in aliases)
                    or (
                        target is None
                        and isinstance(n, ast.Attribute)
                        and n.attr in aliases
                    )
                )
        elif name:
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
        lines = text.splitlines()
        if args.line > len(lines) or args.column > len(lines[args.line - 1]) + 1:
            raise ValueError("Position is outside the document")
        line = lines[args.line - 1]
        pos = args.column - 1
        name = next(
            (m[0] for m in re.finditer(r"[\w$]+", line) if m.start() <= pos < m.end()),
            "",
        )
        method = "textDocument/" + args.action
        params = {
            "textDocument": {"uri": path.as_uri()},
            "position": {
                "line": args.line - 1,
                "character": len(line[:pos].encode("utf-16-le")) // 2,
            },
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
