import asyncio
import json
import re
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kohakuterrarium.api.auth.config import AuthConfig
from kohakuterrarium.builtins.tool_catalog import get_builtin_tool
from kohakuterrarium.builtins.tools.files.multi_edit import MultiEditTool
from kohakuterrarium.builtins.tools.files.read import ReadTool
from kohakuterrarium.builtins.tools.files.write import WriteTool
from kohakuterrarium.modules.plugin.base import PluginBlockError, PluginContext
from kohakuterrarium.modules.plugin.manager.manager import PluginManager
from kohakuterrarium.modules.tool.base import ToolContext, ToolResult
from kohakuterrarium.packages.manifest import _validate_package
from kohakuterrarium.packages.slots.ui import parse_ui_slot
from kohakuterrarium.utils.file.guard import FileReadState, PathBoundaryGuard

from kohaku_lsp_lens.broker import BROKER, Binding, Broker, _reconcile_file_introduced
from kohaku_lsp_lens.lsp_client import LspPool, uri_path
from kohaku_lsp_lens.models import (
    LensStatusResponse,
    NavigationArgs,
    OutlineResponse,
    ScanResponse,
)
from kohaku_lsp_lens.plugin import LspLensPlugin
from kohaku_lsp_lens.routes import router
from kohaku_lsp_lens.runners import Check, binary, check_file, lsp_items
from kohaku_lsp_lens.symbols import local_navigation
from kohaku_lsp_lens.tools import LensTool, navigation_text


def test_utf16_and_repeated_errors(tmp_path):
    path = tmp_path / "emoji.py"
    text = "a😀b"
    path.write_text(text, encoding="utf-8")
    span = {"start": {"line": 0, "character": 3}, "end": {"line": 0, "character": 4}}
    rows = [{"range": span, "severity": 1, "message": "same"}]
    diagnostic = lsp_items(tmp_path, path, text, "pyright-langserver", rows)[0]
    assert (diagnostic.column, diagnostic.end_column, diagnostic.line_text) == (3, 4, text)
    result = {"source_engine": diagnostic.source, "results": [{"uri": path.as_uri(), "range": span}]}
    nav = navigation_text(tmp_path, path, NavigationArgs(action="definition"), result)
    assert nav[1].startswith("emoji.py:1:3 ")

    broker = Broker()
    binding = Binding(tmp_path, "session", "agent")
    empty = Check([], [diagnostic.source], {}, 0)
    first = Check([diagnostic] * 3, empty.runners, {}, 0)
    shifted = Check([diagnostic.model_copy(update={"column": i}) for i in (1, 2, 3)], empty.runners, {}, 0)
    broker.record(binding, "write", path, empty, first)
    delta = broker.record(binding, "multi_edit", path, first, shifted)
    assert [d.column for d in delta.blockers] == [1, 2, 3]
    ws = broker.workspace(tmp_path)
    assert _reconcile_file_introduced(ws, path.name, shifted) == 0
    assert [d.column for d in ws.introduced[binding.session, path.name]] == [1, 2, 3]
    single = Check(shifted.diagnostics[:1], empty.runners, {}, 0)
    assert _reconcile_file_introduced(ws, path.name, single) == 2
    refreshed = broker.record(binding, "multi_edit", path, empty, shifted)
    assert [d.column for d in refreshed.blockers] == [1, 2, 3]


def test_format_real(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "config"))
    path = tmp_path / "format.js"
    original = "const value={a:1,b:2};\r\n".encode("utf-8-sig")
    path.write_bytes(original)

    async def run():
        ctx = ToolContext(agent_name="coder", session=None, working_dir=tmp_path,
                          file_read_state=FileReadState())
        tool = LensTool("lsp_format")
        assert set(tool.get_parameters_schema()["required"]) == {"path", "apply"}
        try:
            preview = await tool.execute({"path": path.name, "apply": False}, ctx)
            assert preview.success and "--- a/format.js" in preview.output
            assert "+const value = " in preview.output and path.read_bytes() == original
            args = {"path": path.name, "apply": True}
            denied = await tool.execute(args, ctx)
            assert not denied.success and path.read_bytes() == original
            assert (await ReadTool().execute({"path": path.name}, ctx)).success
            applied = await tool.execute(args, ctx)
            assert applied.success and "0 errors, 0 warnings" in applied.output
            assert path.read_bytes() == "const value = { a: 1, b: 2 };\r\n".encode("utf-8-sig")
            (tmp_path / "plain.py").write_text("x=1\n", encoding="utf-8")
            result = await tool.execute({"path": "plain.py", "apply": False}, ctx)
            assert not result.success and "does not support document formatting" in str(result.error)
        finally:
            await BROKER.pool.stop_all()

    asyncio.run(run())


def test_pyright_real(tmp_path):
    async def run():
        pool = LspPool()
        lib = tmp_path / "helper.py"
        path = tmp_path / "main.py"
        lib.write_text("def add(n: int) -> int:\n    return n + 1\n", encoding="utf-8")
        text = 'from helper import add\n\nanswer = add("bad")\n'
        path.write_text(text, encoding="utf-8")
        exe = binary(tmp_path, "pyright-langserver")
        assert exe
        try:
            diag = await check_file(pool, tmp_path, path, 8, False)
            assert not diag.failures and any(
                d.severity == "error" and d.line == 3 and d.column == 14
                for d in diag.diagnostics
            )
            client = pool.clients[tmp_path, "python", exe]
            proc = client.process
            assert proc and proc.returncode is None
            for method in ("definition", "references", "hover"):
                params = {
                    "textDocument": {"uri": path.as_uri()},
                    "position": {"line": 2, "character": 10},
                }
                if method == "references":
                    params["context"] = {"includeDeclaration": True}
                result = await pool.call(
                    tmp_path,
                    "python",
                    exe,
                    8,
                    "textDocument/" + method,
                    path,
                    text,
                    params,
                )
                assert result
                if method == "definition":
                    loc = result[0]
                    assert uri_path(loc["uri"]).resolve() == lib and loc["range"][
                        "start"
                    ] == {"line": 0, "character": 4}
                elif method == "references":
                    assert any(
                        uri_path(loc["uri"]).resolve() == path
                        and loc["range"]["start"] == {"line": 2, "character": 9}
                        for loc in result
                    )
                else:
                    assert "add" in json.dumps(result) and "int" in json.dumps(result)
            path.write_text(text.replace('"bad"', "3"), encoding="utf-8")
            clean = await check_file(pool, tmp_path, path, 8, False)
            assert not clean.failures and not clean.diagnostics
            assert (
                pool.clients[tmp_path, "python", exe].process is proc
                and client.documents[path.as_uri()][0] == 2
            )
        finally:
            await pool.stop_all()
        assert proc.returncode is not None and not pool.clients

    asyncio.run(run())


def test_kt_hooks_real(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "config"))
    root = tmp_path / "work"
    root.mkdir()

    async def run():
        manager = PluginManager()
        plugin = LspLensPlugin(timeout_ms=8000)
        manager.register(plugin)
        await manager.load_all(
            PluginContext(
                agent_name="coder", working_dir=root, session_id="integration"
            ),
            strict=True,
        )
        ctx = ToolContext(
            agent_name="coder",
            session=None,
            working_dir=root,
            file_read_state=FileReadState(),
        )
        count = 0

        async def call(tool, args):
            nonlocal count
            count += 1
            wrap = manager.wrap_method(
                "pre_tool_execute",
                "post_tool_execute",
                tool.execute,
                input_kwarg="args",
                extra_kwargs={
                    "tool_name": tool.tool_name,
                    "context": ctx,
                    "job_id": str(count),
                },
            )
            return await wrap(args, context=ctx)

        try:
            schema_names = set()
            for tool in plugin.contribute_tools():
                assert isinstance(tool, LensTool)
                schema_names.add(tool.to_schema().name)
            assert schema_names == {
                "lsp_diagnostics",
                "lsp_outline",
                "lsp_read_symbol",
                "lsp_navigation",
                "lsp_rename",
                "lsp_format",
            }
            status = await call(
                WriteTool(), {"path": "main.py", "content": 'answer: int = "wrong"\n'}
            )
            assert (
                status.success
                and "STOP" in status.output
                and "main.py:1:" in status.output
                and "answer: int" in status.output
            )
            bash = get_builtin_tool("bash")
            assert bash
            with pytest.raises(PluginBlockError, match="main.py:1:"):
                await call(bash, {"command": "git commit -m test"})
            assert (await call(bash, {"command": "echo 'git commit -m test'"})).success
            fixed = await call(
                MultiEditTool(),
                {"path": "main.py", "edits": [{"old": '"wrong"', "new": "4"}]},
            )
            assert fixed.success and "Resolved 1" in fixed.output, fixed
            ws = BROKER.status(root).workspaces
            stats = next(w for w in ws if w.workspace == str(root))
            assert stats.caught_errors_total == stats.fixed_errors_total == 1

            # Guard.cwd is authoritative, even when ToolContext.working_dir differs.
            boundary = tmp_path / "other"
            boundary.mkdir()
            ctx.path_guard = PathBoundaryGuard(boundary, mode="warn")
            args = {"path": "main.py", "edits": [{"old": "= 4", "new": "= 5"}]}
            peek = await LensTool("lsp_outline").execute({"path": "main.py"}, ctx)
            assert peek.success and not ctx.path_guard._warned_paths
            first = await call(MultiEditTool(), args)
            assert not first.success and "Warning:" in str(first.error)
            assert BROKER.workspace(root).checked == stats.checked_edits_total + 1
            assert (root / "main.py").read_text(encoding="utf-8") == "answer: int = 4\n"
            retry = await call(MultiEditTool(), args)
            assert retry.success and retry.metadata["lsp_lens"]["outcome"] == "ok"
            assert re.fullmatch(
                r"\[LSP\] ✓ 0 new errors \(.*pyright-langserver.* · \d+ms\)",
                retry.get_text_output().splitlines()[-1],
            )
            assert BROKER.workspace(root).checked == stats.checked_edits_total + 2

            ctx.path_guard = PathBoundaryGuard(boundary, mode="block")
            blocked = await call(
                WriteTool(), {"path": "main.py", "content": "unexpected"}
            )
            assert not blocked.success and "Access denied" in str(blocked.error)
            assert "lsp_lens" not in blocked.metadata
            assert not (
                await LensTool("lsp_outline").execute({"path": "main.py"}, ctx)
            ).success
            assert (root / "main.py").read_text(encoding="utf-8") == "answer: int = 5\n"
            # Reach the actual Git executable without creating a commit.
            assert (
                await call(bash, {"command": "git commit -h"})
            ).exit_code is not None
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_symbols(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "config"))
    (tmp_path / "one.py").write_text(
        'class A:\n    @staticmethod\n    async def render(x: int, /, *, y: str = "x") -> str:\n        """Render a value."""\n        return y * x\n\nclass B:\n    pass\n',
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from one import A as Painter\n\nvalue = Painter()\n", encoding="utf-8"
    )
    (tmp_path / "unrelated.py").write_text("class A: pass\n", encoding="utf-8")
    for action in ("definition", "references", "hover"):
        found = local_navigation(
            tmp_path,
            NavigationArgs(action=action, path="caller.py"),
            tmp_path / "caller.py",
            "python",
            "Painter",
        )
        assert found["source_engine"] == "python-ast"
        assert [(row["path"], row["line"]) for row in found["results"]] == (
            [("caller.py", 3)] if action == "references" else [("one.py", 1)]
        )
    (tmp_path / "two.js").write_text(
        'export class A {\n  render(x) {\n    return "}" + x;\n  }\n}\n',
        encoding="utf-8",
    )

    async def run():
        ctx = ToolContext(agent_name="coder", session=None, working_dir=tmp_path)
        try:
            invalid = tmp_path / "invalid.mjs"
            invalid.write_text("export const result = ;\n", encoding="utf-8")
            checked = await check_file(BROKER.pool, tmp_path, invalid, 4, False)
            assert "node" not in checked.failures and any(
                d.source == "node" and d.line == 1 and d.severity == "error"
                for d in checked.diagnostics
            )
            for path, span in [("one.py", (2, 5)), ("two.js", (2, 4))]:
                tree = await LensTool("lsp_outline").execute({"path": path}, ctx)
                assert tree.success and isinstance(tree.output, str), tree
                assert tree.output.startswith(f"{path} (")
                assert re.search(
                    rf"^L{span[0]}-{span[1]} [\w ]+ A\.render — .+$",
                    tree.output,
                    re.MULTILINE,
                )
                if path.endswith(".py"):
                    assert (
                        "-> str" in tree.output and "Render a value." not in tree.output
                    )
                body = await LensTool("lsp_read_symbol").execute(
                    {"path": path, "symbol": "A.render"}, ctx
                )
                assert (
                    body.success
                    and "return" in body.output
                    and "class A" not in body.output
                )
            sections = await LensTool("lsp_read_symbol").execute(
                {"path": "one.py", "symbols": ["B", "A.render"]}, ctx
            )
            assert sections.success and isinstance(sections.output, str)
            assert sections.output.index("7: class B:") < sections.output.index(
                "2:     @staticmethod"
            )
            hover = await LensTool("lsp_navigation").execute(
                {"path": "caller.py", "line": 3, "column": 9, "action": "hover"}, ctx
            )
            assert hover.success and "caller.py:3:9  value = Painter()" in hover.output
            assert "class " in hover.output and "```" not in hover.output
        finally:
            await BROKER.pool.stop_all()

    asyncio.run(run())


def test_typescript_language_server_real(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "config"))
    assert binary(tmp_path, "typescript-language-server"), (
        "Install typescript-language-server and TypeScript"
    )
    source = tmp_path / "one.js"
    caller = tmp_path / "two.js"
    bad = "export function sample(x) { return missing + x; }\r\n"
    clean = bad.replace("missing + ", "")
    source.write_bytes(bad.encode())
    usage = 'import { sample } from "./one.js";\r\nconst tag = "🦖"; sample(tag);\r\n'
    shifted = "// shifted on disk\r\n" + usage
    caller.write_bytes(usage.encode())

    async def run():
        ctx = ToolContext(
            agent_name="coder",
            session=None,
            working_dir=tmp_path,
            file_read_state=FileReadState(),
        )
        try:
            scan = LensTool("lsp_diagnostics")
            initial = await scan.execute({"paths": ["one.js"]}, ctx)
            assert initial.success and "1 errors, 0 warnings" in initial.output, initial
            assert (
                "[error typescript-language-server/2304] Cannot find name 'missing'."
                in initial.output
            )
            assert (
                f"\n  {bad.strip()}" in initial.output
                and "/7006]" not in initial.output
            )
            source.write_bytes(clean.encode())
            updated = await scan.execute({"paths": ["one.js"]}, ctx)
            assert updated.success and "0 errors, 0 warnings" in updated.output, updated
            assert "check-incomplete" not in updated.output
            client = next(c for c in BROKER.pool.clients.values() if c.root == tmp_path)
            assert client.documents[source.as_uri()][0] == 2

            caller_check = await scan.execute({"paths": ["two.js"]}, ctx)
            assert (
                caller_check.success and "0 errors, 0 warnings" in caller_check.output
            )
            caller.write_bytes(shifted.encode())
            tool = LensTool("lsp_rename")
            args = {
                "path": "one.js",
                "line": 1,
                "column": 17,
                "new_name": "formatValue",
            }
            preview = await tool.execute({**args, "apply": False}, ctx)
            assert preview.success and "3 edits in 2 files" in preview.output, preview
            assert "one.js:1  sample -> formatValue" in preview.output
            assert "two.js:3  sample -> formatValue" in preview.output
            assert (
                source.read_bytes() == clean.encode()
                and caller.read_bytes() == shifted.encode()
            )
            assert (await ReadTool().execute({"path": "one.js"}, ctx)).success
            denied = await tool.execute({**args, "apply": True}, ctx)
            assert not denied.success and "two.js" in str(denied.error)
            assert (
                source.read_bytes() == clean.encode()
                and caller.read_bytes() == shifted.encode()
            )
            assert (await ReadTool().execute({"path": "two.js"}, ctx)).success
            applied = await tool.execute({**args, "apply": True}, ctx)
            assert applied.success and applied.get_text_output().startswith(
                "Applied 3 edits in 2 files"
            ), applied
            assert (
                "check-incomplete" not in applied.output
                and "0 errors, 0 warnings" in applied.output
            )
            assert (
                source.read_bytes() == clean.replace("sample", "formatValue").encode()
            )
            assert (
                caller.read_bytes() == shifted.replace("sample", "formatValue").encode()
            )
        finally:
            await BROKER.pool.stop_all()

    asyncio.run(run())


def test_routes_and_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "config"))
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "one.py").write_text("def bad(:\n", encoding="utf-8")
    app = FastAPI()
    app.state.auth_config = AuthConfig()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.get("/status", params={"workspace": str(root)})
        assert response.is_success, response.text
        got = LensStatusResponse.model_validate(response.json())
        assert got.active_workspace == str(root) and got.settings.timeout_ms == 10000
        patch = client.post("/settings", json={"timeout_ms": 700, "max_blockers": 3})
        assert patch.is_success and patch.json() == {
            **got.settings.model_dump(),
            "timeout_ms": 700,
            "max_blockers": 3,
        }
        assert client.post("/settings", json={"timeout_ms": 499}).status_code == 422
        result = client.post(
            "/scan",
            json={"workspace": str(root), "path": "one.py", "severity": "error"},
        )
        assert result.is_success, result.text
        scanned = ScanResponse.model_validate(result.json())
        assert scanned.error_count == 1 and scanned.diagnostics[0].line == 1
        (root / "outline.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
        res = client.get(
            "/outline", params={"workspace": str(root), "path": "outline.py"}
        )
        assert OutlineResponse.model_validate(res.json()).symbols[0].name == "ok"
        assert (
            client.get(
                "/outline", params={"workspace": str(root), "path": "../outside.py"}
            ).status_code
            == 404
        )
        assert client.post("/stop-servers", json={"workspace": str(root)}).json() == {
            "stopped": 0
        }
    repo = Path(__file__).resolve().parents[1]
    _validate_package(repo, "kohaku-lsp-lens")
    manifest = yaml.safe_load((repo / "kohaku.yaml").read_text(encoding="utf-8"))
    slot = parse_ui_slot({**manifest, "path": str(repo)})
    assert slot is not None and not slot.error
    assert {x.id for x in slot.contributions} == {
        "preferences",
        "stage",
        "inspector",
        "diag-badge",
        "toggle-lsp-lens",
    }
    assert (
        yaml.safe_load(
            (repo / "creatures/lsp_coder/config.yaml").read_text(encoding="utf-8")
        )["base_config"]
        == "@kt-biome/creatures/swe"
    )


def test_cross_file_blocker_clears_on_scan_and_commit_guard(tmp_path):
    async def run():
        ws = tmp_path / "pkg"
        ws.mkdir()
        (ws / "__init__.py").write_text("", encoding="utf-8")
        consumer = ws / "consumer.py"
        consumer.write_text("VALUE = 1\n", encoding="utf-8")
        plugin = LspLensPlugin()
        context = PluginContext(agent_name="coder", working_dir=ws, session_id="s-cross")
        tool_context = ToolContext(session=None, working_dir=ws, agent_name="coder")
        try:
            await plugin.on_load(context)
            await plugin.pre_tool_execute(
                {"path": "consumer.py"},
                tool_name="write",
                context=tool_context,
                job_id="j1",
            )
            consumer.write_text("from .helper import VALUE\n", encoding="utf-8")
            post = await plugin.post_tool_execute(
                ToolResult(output="wrote"),
                tool_name="write",
                context=tool_context,
                job_id="j1",
            )
            assert post is not None and "STOP" in str(post.output)
            assert plugin.binding is not None and BROKER.blockers(plugin.binding)

            # Creating helper.py resolves consumer.py without touching consumer.py again.
            (ws / "helper.py").write_text("VALUE = 2\n", encoding="utf-8")
            await plugin.pre_tool_execute(
                {"command": "git commit -m ok"},
                tool_name="bash",
                context=tool_context,
            )
            assert not BROKER.blockers(plugin.binding)
        finally:
            await plugin.on_unload()

    asyncio.run(run())
