import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kohakuterrarium.api.auth.config import AuthConfig
from kohakuterrarium.builtins.tools.files.multi_edit import MultiEditTool
from kohakuterrarium.builtins.tools.files.write import WriteTool
from kohakuterrarium.modules.plugin.base import PluginBlockError, PluginContext
from kohakuterrarium.modules.plugin.manager.manager import PluginManager
from kohakuterrarium.modules.tool.base import ToolContext
from kohakuterrarium.utils.file.guard import FileReadState, PathBoundaryGuard

from kohaku_lsp_lens.broker import BROKER
from kohaku_lsp_lens.plugin import LspLensPlugin
from kohaku_lsp_lens.routes import router
from kohaku_lsp_lens.runners import resolve_target, select_server
from kohaku_lsp_lens.tools import LensTool


def test_project_roots(tmp_path):
    home = tmp_path / "session"
    home.mkdir()
    (home / "kohaku.yaml").touch()
    nested = home / "nested"
    nested.mkdir()
    (nested / "pyproject.toml").touch()
    plain = tmp_path / "standalone" / "src"
    plain.mkdir(parents=True)
    assert resolve_target(home, None) == (home, home)
    assert resolve_target(home, "nested/new.py") == (nested, nested / "new.py")
    assert resolve_target(home, "../standalone/src/new.py") == (plain, plain / "new.py")
    (plain.parent / "Example.sln").touch()
    assert resolve_target(home, str(plain))[0] == plain.parent


def test_cross_repository_session(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "config"))
    home, other = (tmp_path / "home project", tmp_path / "other project")
    for directory in (home, other):
        directory.mkdir()
        (directory / "kohaku.yaml").write_text("{}", encoding="utf-8")

    async def run():
        plugin = LspLensPlugin()
        pm = PluginManager()
        pm.register(plugin)
        await pm.load_all(
            PluginContext(
                agent_name="child", working_dir=home, session_id="global-test"
            ),
            strict=True,
        )
        guard = PathBoundaryGuard(home, mode="warn")
        ctx = ToolContext(
            agent_name="child",
            session=None,
            working_dir=home,
            path_guard=guard,
            file_read_state=FileReadState(),
        )

        async def edit(tool, args):
            call = pm.wrap_method(
                "pre_tool_execute",
                "post_tool_execute",
                tool.execute,
                input_kwarg="args",
                extra_kwargs={
                    "tool_name": tool.tool_name,
                    "job_id": id(args),
                    "context": ctx,
                },
            )
            return await call(args, context=ctx)

        tools = {t.tool_name: t for t in plugin.contribute_tools()}
        path = other / "edit.json"
        bad = {"path": str(path), "content": "[]]"}
        try:
            first = await edit(WriteTool(), bad)
            assert not first.success and "Warning:" in str(first.error)
            assert "lsp_lens" not in first.metadata and not plugin.pending
            assert not path.exists() and other not in {b.root for b in plugin.bindings}
            edited = await edit(WriteTool(), bad)
            assert edited.success and "STOP" in edited.output
            for command in (
                "git commit -m test",
                f'git -C "{other}" commit -m test',
                f'git -C "{tmp_path}" -C "{other.name}" commit',
            ):
                with pytest.raises(PluginBlockError, match="edit.json"):
                    await plugin.pre_tool_execute(
                        {"command": command}, tool_name="bash", context=ctx
                    )
            assert (
                await plugin.pre_tool_execute(
                    {"command": f'git -C "{home}" commit -m test'},
                    tool_name="bash",
                    context=ctx,
                )
                is None
            )
            repaired = await edit(
                MultiEditTool(),
                {"path": str(path), "edits": [{"old": "[]]", "new": "[]"}]},
            )
            assert repaired.success and "Resolved 1" in repaired.output
            assert (
                await plugin.pre_tool_execute(
                    {"command": "git commit -m test"}, tool_name="bash", context=ctx
                )
                is None
            )
            src = other / "mod.py"
            src.write_text(
                "def sample() -> int:\n    return 3\n\nvalue = sample()\n",
                encoding="utf-8",
            )
            for root in (home, other):
                (root / "same.json").write_text("{", encoding="utf-8")

            async def call(name, args):
                r = await tools[name].execute(args, ctx)
                assert r.success, r.error
                return r.get_text_output()

            result = await call("lsp_diagnostics", {"paths": [str(other), str(src)]})
            assert result.startswith(f"{other} · 4 files · 1 errors, 0 warnings · ")
            assert "same.json:1:2 [error " in result
            before = BROKER.workspace(other).checked
            assert (await call("lsp_outline", {"path": str(src)})).startswith(
                "mod.py (python-ast, 4 lines)\nL1-2 function sample — def sample() -> int"
            )
            assert "return 3" in await call(
                "lsp_read_symbol", {"path": str(src), "symbol": "sample"}
            )
            definition = await call(
                "lsp_navigation",
                {"action": "definition", "path": str(src), "line": 4, "column": 10},
            )
            assert "mod.py:1:5  def sample() -> int:" in definition
            mixed = await call(
                "lsp_diagnostics", {"paths": ["same.json", str(other / "same.json")]}
            )
            assert mixed.startswith("Multiple workspaces · 2 files · 2 errors,")
            for project in (home, other):
                assert f"{(project / 'same.json').as_posix()}:1:2 [error " in mixed
            # The four read tools did not acknowledge any new path on behalf of an edit.
            assert guard._warned_paths == {str(path)}
            ws = BROKER.workspace(other)
            assert ws.checked == before + 4 and ws.caught == ws.fixed == 1
            assert {e.tool_name for e in ws.events} == {
                "write",
                "multi_edit",
                *(name for name in tools if name not in {"lsp_rename", "lsp_format"}),
            }
            assert all(
                e.session_id == "global-test"
                and e.agent_name == "child"
                and e.duration_ms >= 0
                for e in ws.events
            )
            assert not BROKER.blockers(
                next(b for b in plugin.bindings if b.root == other)
            )
            res = BROKER.status("__all__")
            assert res.active_workspace == "__all__" and res.recent_events == sorted(
                res.recent_events, key=lambda e: -e.timestamp
            )
            assert {"global-test"} == set(
                next(s for s in res.workspaces if s.workspace == str(other)).session_ids
            )
            ctx.runtime_services["network_policy"] = object()
            confined = await tools["lsp_outline"].execute({"path": str(src)}, ctx)
            assert not confined.success and "confined" in str(confined.error)
            limited = await edit(WriteTool(), {"path": "local.json", "content": "[]"})
            assert (
                limited.success
                and limited.metadata["lsp_lens"]["outcome"] == "incomplete"
            )
            ctx.runtime_services.clear()
            ctx.path_guard = PathBoundaryGuard(home, mode="block")
            checked = ws.checked
            assert (
                not (
                    await tools["lsp_read_symbol"].execute(
                        {"path": str(src), "symbol": "sample"}, ctx
                    )
                ).success
                and ws.checked == checked
            )
        finally:
            plugin.on_disable()
            await plugin.on_unload()
        assert (
            not plugin.bindings
            and not BROKER.workspace(other).members
            and not BROKER.workspace(home).members
        )
        assert all(key[0] != other for key in BROKER.pool.clients)

    asyncio.run(run())
    app = FastAPI()
    app.state.auth_config = AuthConfig()
    app.include_router(router)
    with TestClient(app) as client:
        result = client.get("/status", params={"workspace": "__all__"}).json()
        assert result["active_workspace"] == "__all__"
        assert {str(Path(d["path"])) for d in result["diagnostics"]} >= {
            str(home / "same.json"),
            str(other / "same.json"),
        }
        assert (
            client.get("/status", params={"session_id": "not-a-session"}).json()[
                "diagnostics"
            ]
            == []
        )


def test_shared_root_detach_during_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "config"))
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pyproject.toml").touch()
    file = root / "live.py"
    file.write_text("def example() -> int:\n    return 1\n", encoding="utf-8")

    async def run():
        first = LspLensPlugin()
        second = LspLensPlugin()
        ctx = ToolContext(agent_name="shared", session=None, working_dir=tmp_path)
        await first.on_load(
            PluginContext(agent_name="shared", working_dir=tmp_path, session_id="first")
        )
        await second.on_load(
            PluginContext(
                agent_name="shared", working_dir=tmp_path, session_id="second"
            )
        )
        tools = {t.tool_name: t for t in first.contribute_tools()}
        others = {t.tool_name: t for t in second.contribute_tools()}
        try:
            assert (
                await others["lsp_diagnostics"].execute({"paths": [str(file)]}, ctx)
            ).success
            assert (
                await tools["lsp_outline"].execute({"path": str(file)}, ctx)
            ).success
            _, exe = select_server(root, root, "python")
            assert exe
            key = (root, "python", exe)
            client = BROKER.pool.clients[key]
            ws = BROKER.workspace(root)
            before = ws.checked
            async with client.lock:
                task = asyncio.create_task(
                    tools["lsp_diagnostics"].execute({"paths": [str(file)]}, ctx)
                )
                async with asyncio.timeout(3):
                    while "live.py" in ws.file_checks:
                        await asyncio.sleep(0.001)
                first.on_disable()
                assert {b.session for b in ws.bindings()} == {"second"}
            result = await task
            assert (
                not result.success
                and "detached" in str(result.error)
                and ws.checked == before
            )
            assert client.process and client.process.returncode is None
        finally:
            await first.on_unload()
            await second.on_unload()
        assert not ws.bindings() and key not in BROKER.pool.clients

    asyncio.run(run())


def test_empty_directory_and_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "config"))
    home = tmp_path / "work"
    home.mkdir()
    other = tmp_path / "empty"
    other.mkdir()
    ctx = ToolContext(agent_name="reader", working_dir=home, session=None)

    async def run():
        empty = await LensTool("lsp_diagnostics").execute({"paths": [str(other)]}, ctx)
        assert (
            empty.success
            and " · 0 files · 0 errors, 0 warnings · no runners · "
            in empty.get_text_output()
        )
        fail = await LensTool("lsp_outline").execute(
            {"path": str(other / "missing.py")}, ctx
        )
        assert not fail.success
        assert [
            (e.tool_name, e.outcome, e.path) for e in BROKER.workspace(other).events
        ] == [("lsp_diagnostics", "ok", "."), ("lsp_outline", "failed", "missing.py")]

    asyncio.run(run())
