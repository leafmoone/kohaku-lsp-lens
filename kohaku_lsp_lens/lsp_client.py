"""Local stdio language servers."""

import asyncio
import json
import os
import re
import shutil
import sys
from contextlib import suppress
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.request import url2pathname

SERVERS = {
    "python": "pyright-langserver",
    "javascript": "typescript-language-server",
    "typescript": "typescript-language-server",
    "vue": "vue-language-server",
    "rust": "rust-analyzer",
    "go": "gopls",
}


def command(binary: str, args: list[str]) -> list[str]:
    shim = Path(binary)
    if sys.platform != "win32" or shim.suffix.lower() not in {".cmd", ".bat"}:
        return [binary, *args]
    packages = {
        "pyright-langserver": "pyright",
        "tsc": "typescript",
        "vue-tsc": "vue-tsc",
        "vue-language-server": "@vue/language-server",
        "biome": "@biomejs/biome",
    }
    parent = (
        shim.parent.parent
        if shim.parent.name == ".bin"
        else shim.parent / "node_modules"
    )
    manifest = parent / packages.get(shim.stem, shim.stem) / "package.json"
    node = shutil.which("node")
    if not node or not manifest.is_file():
        raise OSError(f"Cannot launch Windows npm shim: {binary}")
    bins = json.loads(manifest.read_text(encoding="utf-8")).get("bin")
    entry = bins.get(shim.stem) if isinstance(bins, dict) else bins
    if not isinstance(entry, str) or not entry:
        raise OSError(f"No Node entry for Windows npm shim: {binary}")
    return [node, str(manifest.parent / entry), *args]


def uri_path(uri: str) -> Path:
    raw = (
        re.sub(r"^(\/[a-zA-Z])%3[aA](?=/)", r"\1:", uri[7:])
        if os.name == "nt"
        else uri[7:]
    )
    return Path(url2pathname(raw))


def uri_key(uri: str) -> str:
    if uri.startswith("file://"):
        return os.path.normcase(str(uri_path(uri).resolve()))
    return uri


class LspError(RuntimeError):
    pass


def project_root(workspace_root: Path, path: Path, language: str) -> Path:
    if language != "rust":
        return workspace_root
    directory = path.parent
    while directory.is_relative_to(workspace_root):
        if (directory / "Cargo.toml").is_file():
            return directory
        if directory == workspace_root:
            break
        directory = directory.parent
    return workspace_root


class LspClient:
    def __init__(self, root: Path, binary: str):
        self.root, self.binary = root, binary
        self.process: asyncio.subprocess.Process | None = None
        self.transport: asyncio.SubprocessTransport | None = None
        self.reader: asyncio.Task | None = None
        self.seq = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.documents: dict[str, tuple[int, str]] = {}
        self.diagnostics: dict[str, dict] = {}
        self.changed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.last_latency_ms: float | None = None
        self.idle: asyncio.TimerHandle | None = None

    async def start(self) -> None:
        if self.process is not None:
            return
        loop = asyncio.get_running_loop()
        program, *args = command(
            self.binary, ["--stdio"] if "server" in Path(self.binary).stem else []
        )
        transport, protocol = await loop.subprocess_exec(
            lambda: asyncio.subprocess.SubprocessStreamProtocol(limit=65536, loop=loop),
            program,
            *args,
            cwd=self.root,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.transport = transport
        self.process = asyncio.subprocess.Process(transport, protocol, loop)
        self.reader = asyncio.create_task(self._read())
        await self.request(
            "initialize",
            {
                "processId": None,
                "rootUri": self.root.as_uri(),
                **(
                    {
                        "initializationOptions": {
                            "checkOnSave": False,
                            "cargo": {"buildScripts": {"enable": False}},
                            "procMacro": {"enable": False},
                        }
                    }
                    if Path(self.binary).stem == "rust-analyzer"
                    else {}
                ),
                "workspaceFolders": [
                    {"uri": self.root.as_uri(), "name": self.root.name}
                ],
                "capabilities": {
                    "textDocument": {
                        "publishDiagnostics": {"versionSupport": True},
                        "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    },
                    "workspace": {"configuration": True, "workspaceFolders": True},
                },
            },
        )
        await self.notify("initialized", {})

    async def _write(self, value: dict) -> None:
        if self.process is None or self.process.stdin is None:
            raise LspError("Language server is not running")
        data = json.dumps({"jsonrpc": "2.0", **value}, ensure_ascii=False).encode()
        self.process.stdin.write(f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
        await self.process.stdin.drain()

    async def request(self, method: str, params: Any) -> Any:
        if self.reader is None or self.reader.done():
            raise LspError("Language server closed its stream")
        self.seq += 1
        key = self.seq
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            await self._write({"id": key, "method": method, "params": params})
            return await future
        finally:
            self.pending.pop(key, None)

    async def notify(self, method: str, params: dict) -> None:
        await self._write({"method": method, "params": params})

    async def _read(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        stream = self.process.stdout
        try:
            while True:
                header = await stream.readuntil(b"\r\n\r\n")
                headers = dict(
                    line.lower().split(b":", 1)
                    for line in header.strip().split(b"\r\n")
                )
                length = int(headers[b"content-length"])
                if not 0 < length <= 32 * 1024 * 1024:
                    raise LspError("Invalid LSP frame length")
                msg = json.loads(await stream.readexactly(length))
                method = msg.get("method")
                if method == "textDocument/publishDiagnostics":
                    params = msg["params"]
                    self.diagnostics[uri_key(params["uri"])] = params
                    self.changed.set()
                elif method and "id" in msg:
                    result = None
                    if method == "workspace/configuration":
                        result = [{} for _ in msg["params"]["items"]]
                    elif method == "workspace/workspaceFolders":
                        result = [{"uri": self.root.as_uri(), "name": self.root.name}]
                    await self._write({"id": msg["id"], "result": result})
                elif (
                    future := self.pending.get(msg.get("id"))
                ) is not None and not future.done():
                    if "error" in msg:
                        future.set_exception(LspError(str(msg["error"])))
                    else:
                        future.set_result(msg.get("result"))
        except (
            OSError,
            ValueError,
            KeyError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            LspError,
        ) as exc:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(
                        LspError(f"Language server stream closed: {exc}")
                    )
            self.changed.set()

    async def update(self, path: Path, language: str, text: str) -> tuple[str, int]:
        uri = path.as_uri()
        if language == "python":
            # Lens reads from disk, not unsaved buffers. Retain one overlay so
            # Pyright does not mix types from disk with stale open dependencies.
            for previous in tuple(self.documents):
                if previous != uri:
                    self.documents.pop(previous)
                    self.diagnostics.pop(uri_key(previous), None)
                    await self.notify(
                        "textDocument/didClose", {"textDocument": {"uri": previous}}
                    )
        old = self.documents.get(uri)
        if old and old[1] == text:
            return uri, old[0]
        version = old[0] + 1 if old else 1
        self.documents[uri] = (version, text)
        self.diagnostics.pop(uri_key(uri), None)
        if old:
            await self.notify(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": version},
                    "contentChanges": [{"text": text}],
                },
            )
            await self.notify(
                "textDocument/didSave", {"textDocument": {"uri": uri}, "text": text}
            )
        else:
            await self.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "version": version,
                        "languageId": {
                            "typescript": {".tsx": "typescriptreact"},
                            "javascript": {".jsx": "javascriptreact"},
                        }.get(language, {}).get(path.suffix, language),
                        "text": text,
                    }
                },
            )
        return uri, version

    async def check(self, path: Path, language: str, text: str) -> list[dict]:
        start = perf_counter()
        uri, version = await self.update(path, language, text)
        uri = uri_key(uri)
        while True:
            self.changed.clear()
            if self.reader is None or self.reader.done():
                raise LspError("Language server exited before publishing diagnostics")
            packet = self.diagnostics.get(uri)
            if packet is not None and packet.get("version", 1) == version:
                await asyncio.sleep(0.12)
                candidate = self.diagnostics.get(uri, packet)
                if candidate.get("version", 1) == version:
                    self.last_latency_ms = (perf_counter() - start) * 1000
                    return candidate["diagnostics"]
            await self.changed.wait()

    async def close(self) -> None:
        if self.idle is not None:
            self.idle.cancel()
        process = self.process
        if process is None:
            return
        if process.returncode is None:
            with suppress(TimeoutError, LspError, OSError):
                async with asyncio.timeout(0.6):
                    await self.request("shutdown", None)
                    await self.notify("exit", {})
                    await process.wait()
        # Close inherited stdio handles even if a server helper still has them open.
        transport = self.transport
        assert transport is not None
        transport.close()
        await process.wait()
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        self.process = None
        self.transport = None


type PoolKey = tuple[Path, str] | tuple[Path, str, str]


class LspPool:
    def __init__(self) -> None:
        self.clients: dict[PoolKey, LspClient] = {}
        self.stopping: set[Path | None] = set()
        self.owners: dict[PoolKey, set[Path]] = {}

    async def call(
        self,
        root: Path,
        language: str,
        binary: str,
        timeout: float,
        operation: str,
        path: Path | None,
        text: str,
        params: dict,
    ) -> Any:
        workspace = root
        if language == "rust":
            if path is not None:
                root = project_root(workspace, path, language)
            if not (root / "Cargo.toml").is_file():
                raise LspError("No Cargo.toml found inside the workspace")
        key: PoolKey = (
            (root, language, binary) if language == "rust" else (root, language)
        )
        if None in self.stopping or workspace in self.stopping:
            raise LspError("Language servers are stopping for this workspace")
        if key not in self.clients:
            self.clients[key] = LspClient(root, binary)
        self.owners.setdefault(key, set()).add(workspace)
        client = self.clients[key]
        async with asyncio.timeout(timeout):
            async with client.lock:
                if (
                    None in self.stopping
                    or workspace in self.stopping
                    or self.clients.get(key) is not client
                ):
                    raise LspError(
                        "Language server became unavailable before this request"
                    )
                return await self._call_client(
                    key, client, operation, path, text, params
                )

    async def _call_client(
        self,
        key: PoolKey,
        client: LspClient,
        operation: str,
        path: Path | None,
        text: str,
        params: dict,
    ) -> Any:
        if client.idle is not None:
            client.idle.cancel()
            client.idle = None
        try:
            await client.start()
            if operation == "diagnostics" and path is not None:
                return await client.check(path, key[1], text)
            if path is not None:
                await client.update(path, key[1], text)
            start = perf_counter()
            result = await client.request(operation, params)
            client.last_latency_ms = (perf_counter() - start) * 1000
            return result
        except (ValueError, LspError, OSError, asyncio.CancelledError):
            await client.close()
            self.clients.pop(key)
            self.owners.pop(key, None)
            raise
        finally:
            if self.clients.get(key) is client:
                loop = asyncio.get_running_loop()
                idle = loop.call_later(
                    300,
                    lambda: loop.create_task(self._expire(key, client, False, idle)),
                )
                client.idle = idle

    async def _expire(
        self,
        key: PoolKey,
        client: LspClient,
        only_unowned: bool,
        idle: asyncio.TimerHandle | None,
    ) -> bool:
        async with client.lock:
            if (
                self.clients.get(key) is not client
                or (only_unowned and self.owners[key])
                or (idle is not None and client.idle is not idle)
            ):
                return False
            await client.close()
            self.clients.pop(key)
            self.owners.pop(key, None)
            return True

    async def stop_workspace(self, root: Path) -> int:
        return await self._stop(root)

    async def stop_all(self) -> int:
        return await self._stop(None)

    async def _stop(self, root: Path | None) -> int:
        if root in self.stopping:
            return 0
        self.stopping.add(root)
        try:
            targets = []
            for key, client in self.clients.items():
                owners = self.owners[key]
                if root is None:
                    targets.append((key, client))
                elif root in owners:
                    owners.remove(root)
                    if not owners:
                        targets.append((key, client))
            return sum(
                await asyncio.gather(
                    *(
                        self._expire(key, client, root is not None, None)
                        for key, client in targets
                    )
                )
            )
        finally:
            self.stopping.remove(root)
