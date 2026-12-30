"""Local stdio language servers."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import suppress
from importlib.util import find_spec
from pathlib import Path
from time import perf_counter
from typing import Any, NotRequired, TypedDict
from urllib.parse import urlsplit
from urllib.request import url2pathname
from weakref import WeakValueDictionary

from kohakuterrarium.utils.logging import get_logger

logger = get_logger(__name__)

SERVERS = {
    "python": ("pyright-langserver", "basedpyright-langserver"),
    "javascript": ("typescript-language-server", "vtsls"),
    "typescript": ("typescript-language-server", "vtsls"),
    "vue": ("vue-language-server",),
    "rust": ("rust-analyzer",),
    "go": ("gopls",),
}
SERVER_ARGS = {
    "pyright-langserver": ["--stdio"],
    "basedpyright-langserver": ["--stdio"],
    "typescript-language-server": ["--stdio"],
    "vtsls": ["--stdio"],
    "vue-language-server": ["--stdio"],
    "rust-analyzer": [],
    "gopls": [],
}
INFERRED_JS_OPTIONS = {
    "checkJs": True,
    "allowJs": True,
    "strict": False,
    "noImplicitAny": False,
    "module": "preserve",
    "moduleResolution": "bundler",
    "target": "es2024",
    "jsx": "react-jsx",
    "allowNonTsExtensions": True,
    "allowSyntheticDefaultImports": True,
    "resolveJsonModule": True,
    "allowImportingTsExtensions": True,
}


def venv_script_dirs(root: Path, names: tuple[str, ...]) -> Iterator[Path]:
    scripts = "Scripts" if os.name == "nt" else "bin"
    for base in (root, root.parent):
        if base == base.parent:
            break
        for name in names:
            yield base / name / scripts


def _discover_python_executable(root: Path) -> Path | None:
    binaries = ("python.exe",) if os.name == "nt" else ("python", "python3")
    for directory in venv_script_dirs(root, (".venv", "venv")):
        for name in binaries:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    return None


class _PythonSettings(TypedDict):
    pythonPath: str
    analysis: NotRequired[dict[str, list[str]]]


def _python_configuration(root: Path) -> dict[str, _PythonSettings]:
    python = _discover_python_executable(root)
    if python is not None:
        return {"python": {"pythonPath": str(python)}}
    if not (root / "kohaku.yaml").is_file():
        return {}
    # KT Desktop loads its packages separately from the host interpreter.
    settings: _PythonSettings = {"pythonPath": sys.executable}
    spec = find_spec("kohakuterrarium")
    if spec is not None and spec.origin:
        settings["analysis"] = {"extraPaths": [str(Path(spec.origin).parent.parent)]}
    return {"python": settings}


def npm_modules(shim: Path) -> Path:
    return (
        shim.parent.parent
        if shim.parent.name == ".bin"
        else shim.parent / "node_modules"
    )


def tsserver_path(binary: str) -> Path | None:
    shim = Path(binary)
    roots = [npm_modules(shim), *shim.resolve().parents]
    # The global tsc shim can live in a different prefix from the LSP shim.
    if tsc := shutil.which("tsc"):
        cli = Path(tsc)
        roots.extend((npm_modules(cli), *cli.resolve().parents))
    for root in roots:
        sdk = root / "typescript/lib/tsserver.js"
        if sdk.is_file():
            return sdk
    if npm := shutil.which("npm"):
        try:
            result = subprocess.run(
                command(npm, ["root", "-g"]),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=2,
                cwd=shim.parent,
            )
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.warning("Cannot locate the global npm root", npm=npm, error=str(exc))
        else:
            root = Path(result.stdout.strip())
            sdk = root / "typescript/lib/tsserver.js"
            if root.is_absolute() and sdk.is_file():
                return sdk
    return None


def command(binary: str, args: list[str]) -> list[str]:
    shim = Path(binary)
    if sys.platform != "win32" or shim.suffix.lower() not in {".cmd", ".bat"}:
        return [binary, *args]
    packages = {
        "pyright-langserver": "pyright",
        "basedpyright-langserver": "basedpyright",
        "vtsls": "@vtsls/language-server",
        "tsc": "typescript",
        "vue-tsc": "vue-tsc",
        "vue-language-server": "@vue/language-server",
        "biome": "@biomejs/biome",
    }
    manifest = npm_modules(shim) / packages.get(shim.stem, shim.stem) / "package.json"
    node = shutil.which("node")
    if not node or not manifest.is_file():
        raise OSError(f"Cannot launch Windows npm shim: {binary}")
    bins = json.loads(manifest.read_text(encoding="utf-8")).get("bin")
    entry = bins.get(shim.stem) if isinstance(bins, dict) else bins
    if not isinstance(entry, str) or not entry:
        raise OSError(f"No Node entry for Windows npm shim: {binary}")
    return [node, str(manifest.parent / entry), *args]


def uri_path(uri: str) -> Path:
    parsed = urlsplit(uri)
    raw = parsed.path
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        raw = f"//{parsed.netloc}{raw}"
    elif os.name == "nt":
        raw = re.sub(r"^(/[a-zA-Z])%3a(?=/)", r"\1:", raw, flags=re.IGNORECASE)
    return Path(url2pathname(raw))


def utf16_column(line: str, units: int) -> int:
    """Translate an LSP UTF-16 offset to a zero-based character offset."""
    if line.isascii() and 0 <= units <= len(line):
        return units
    encoded = line.encode("utf-16-le")
    if not 0 <= units * 2 <= len(encoded):
        raise ValueError("UTF-16 column is outside the document")
    return len(encoded[: units * 2].decode("utf-16-le"))


def uri_key(uri: str) -> str:
    if uri.startswith("file://"):
        return os.path.normcase(str(uri_path(uri).resolve()))
    return uri


class LspError(RuntimeError):
    pass


class TransportError(LspError):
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


def _rust_root(workspace: Path, path: Path | None) -> Path:
    root = project_root(workspace, path, "rust") if path is not None else workspace
    if not (root / "Cargo.toml").is_file():
        raise LspError("No Cargo.toml found inside the workspace")
    return root


def _read_document(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_bytes().decode("utf-8-sig")


def _watched_files(root: Path, paths: tuple[Path, ...]) -> tuple[list[dict], list[str]]:
    uris = [path.as_uri() for path in paths]
    changes = [{"uri": uri, "type": 2} for uri in (root.as_uri(), *uris)]
    return changes, [uri_key(uri) for uri in uris]


def _encode_frame(value: dict) -> bytes:
    data = json.dumps({"jsonrpc": "2.0", **value}, ensure_ascii=False).encode()
    return f"Content-Length: {len(data)}\r\n\r\n".encode() + data


class LspClient:
    def __init__(self, root: Path, binary: str):
        self.root, self.binary = root, binary
        self.server = Path(binary).stem.lower()
        self.inferred_js_configured = False
        self.supports_formatting = False
        self._configuration: dict[str, _PythonSettings] = {}
        self.process: asyncio.subprocess.Process | None = None
        self.transport: asyncio.SubprocessTransport | None = None
        self.reader: asyncio.Task | None = None
        self.seq = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.open_documents: dict[str, tuple[str, int, str]] = {}
        self.ready = False
        self.diagnostics: dict[str, dict] = {}
        self.changed = asyncio.Event()
        self._changed_during_read: set[str] = set()
        self._write_lock = asyncio.Lock()
        self.lock = asyncio.Lock()
        self.last_latency_ms: float | None = None
        self.idle: asyncio.TimerHandle | None = None

    @property
    def documents(self) -> dict[str, tuple[int, str]]:
        """Snapshot by the original wire URIs, independent of platform cache keys."""
        return {
            uri: (version, text) for uri, version, text in self.open_documents.values()
        }

    async def start(self) -> None:
        if self.process is not None:
            if not self.ready:
                raise TransportError(
                    "Language server initialization or document sync was interrupted"
                )
            return
        loop = asyncio.get_running_loop()
        program, *args = await asyncio.to_thread(
            command, self.binary, SERVER_ARGS[self.server].copy()
        )
        options = {}
        if self.server == "rust-analyzer":
            options = {
                "checkOnSave": False,
                "cargo": {"buildScripts": {"enable": False}},
                "procMacro": {"enable": False},
            }
        elif self.server in SERVERS["python"]:
            self._configuration = await asyncio.to_thread(
                _python_configuration, self.root
            )
        elif self.server == "typescript-language-server":
            sdk = await asyncio.to_thread(tsserver_path, self.binary)
            if sdk is not None:
                options = {"tsserver": {"fallbackPath": str(sdk)}}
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
        initialized = await self.request(
            "initialize",
            {
                "processId": None,
                "rootUri": self.root.as_uri(),
                **({"initializationOptions": options} if options else {}),
                "workspaceFolders": [
                    {"uri": self.root.as_uri(), "name": self.root.name}
                ],
                "capabilities": {
                    "textDocument": {
                        "publishDiagnostics": {"versionSupport": True},
                        "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    },
                    "workspace": {
                        "configuration": True,
                        "workspaceFolders": True,
                        "workspaceEdit": {"documentChanges": True},
                    },
                },
            },
        )
        formatter = initialized["capabilities"].get("documentFormattingProvider")
        self.supports_formatting = formatter is True or isinstance(formatter, dict)
        await self.notify("initialized", {})
        self.ready = True

    def _invalidate_diagnostics(self, key: str) -> None:
        self.diagnostics.pop(key, None)
        self._changed_during_read.add(key)

    async def _write(self, value: dict, invalidate: str | None) -> None:
        process = self.process
        if process is None or process.stdin is None:
            raise TransportError("Language server is not running")
        try:
            # The reader also writes replies. Keep wire order while encoding buffers.
            async with self._write_lock:
                if invalidate is not None or value.get("method") in {
                    "textDocument/didSave",
                    "workspace/didChangeWatchedFiles",
                }:
                    frame = await asyncio.to_thread(_encode_frame, value)
                else:
                    frame = _encode_frame(value)
                if self.process is not process or process.returncode is not None:
                    raise TransportError("Language server is not running")
                if invalidate is not None:
                    self._invalidate_diagnostics(invalidate)
                process.stdin.write(frame)
            await process.stdin.drain()
        except OSError as exc:
            raise TransportError("Language server input stream closed") from exc

    async def request(self, method: str, params: Any) -> Any:
        if self.reader is None or self.reader.done():
            raise TransportError("Language server closed its stream")
        self.seq += 1
        key = self.seq
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            await self._write({"id": key, "method": method, "params": params}, None)
            return await future
        except asyncio.CancelledError:
            if self.ready and self.process and self.process.returncode is None:
                with suppress(TransportError, TimeoutError):
                    async with asyncio.timeout(0.2):
                        await self.notify("$/cancelRequest", {"id": key})
            raise
        finally:
            self.pending.pop(key, None)

    async def notify(self, method: str, params: dict) -> None:
        await self._write({"method": method, "params": params}, None)

    async def _read(self) -> None:
        process = self.process
        assert process is not None and process.stdout is not None
        stream = process.stdout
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
                data = await stream.readexactly(length)
                self._changed_during_read.clear()
                msg = (
                    await asyncio.to_thread(json.loads, data)
                    if length >= 64 * 1024
                    else json.loads(data)
                )
                del data
                if self.process is not process:
                    return
                method = msg.get("method")
                if method == "textDocument/publishDiagnostics":
                    params = msg["params"]
                    key = await asyncio.to_thread(uri_key, params["uri"])
                    if self.process is not process:
                        return
                    # Discard stale packets even when the server omits the version.
                    if key in self._changed_during_read:
                        continue
                    # Pyright clears a closed overlay with an unversioned empty
                    # packet. It can arrive after didOpen for the same path.
                    if (
                        self.server == "pyright-langserver"
                        and params.get("version") is None
                        and not params["diagnostics"]
                    ):
                        continue
                    self.diagnostics[key] = params
                    self.changed.set()
                elif method and "id" in msg:
                    result = None
                    if method == "workspace/configuration":
                        result = [
                            self._configuration.get(item.get("section"), {})
                            for item in msg["params"]["items"]
                        ]
                    elif method == "workspace/workspaceFolders":
                        result = [{"uri": self.root.as_uri(), "name": self.root.name}]
                    await self._write({"id": msg["id"], "result": result}, None)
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
                        TransportError(f"Language server stream closed: {exc}")
                    )
            self.changed.set()

    async def tsserver_request(self, name: str, args: dict) -> dict:
        response = await self.request(
            "workspace/executeCommand",
            {"command": "typescript.tsserverRequest", "arguments": [name, args]},
        )
        if not isinstance(response, dict) or response.get("success") is not True:
            raise LspError(f"tsserver {name} failed: {response!r}")
        return response

    async def update(self, path: Path, language: str, text: str) -> tuple[str, int]:
        if (
            self.server == "typescript-language-server"
            and language == "javascript"
            and not self.inferred_js_configured
        ):
            await self.tsserver_request(
                "compilerOptionsForInferredProjects", {"options": INFERRED_JS_OPTIONS}
            )
            self.inferred_js_configured = True
        uri = path.as_uri()
        key = await asyncio.to_thread(uri_key, uri)
        if language == "python":
            # Lens reads from disk, not unsaved buffers. Retain one overlay so
            # Pyright does not mix types from disk with stale open dependencies.
            for previous in tuple(self.open_documents):
                if previous != key:
                    await self.close_document(previous)
        old = self.open_documents.get(key)
        if old:
            uri = old[0]
            if old[2] == text:
                return uri, old[1]
        version = old[1] + 1 if old else 1
        if old:
            method = "textDocument/didChange"
            params = {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": [{"text": text}],
            }
        else:
            method = "textDocument/didOpen"
            params = {
                "textDocument": {
                    "uri": uri,
                    "version": version,
                    "languageId": {
                        "typescript": {".tsx": "typescriptreact"},
                        "javascript": {".jsx": "javascriptreact"},
                    }.get(language, {}).get(path.suffix, language),
                    "text": text,
                }
            }
        # A cancelled notification sequence leaves the server's overlay uncertain.
        self.ready = False
        await self._write({"method": method, "params": params}, key)
        if old:
            await self.notify(
                "textDocument/didSave", {"textDocument": {"uri": uri}, "text": text}
            )
        self.open_documents[key] = (uri, version, text)
        self.ready = True
        return uri, version

    async def close_document(self, key: str) -> None:
        uri, _, _ = self.open_documents[key]
        self.ready = False
        await self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        del self.open_documents[key]
        self._invalidate_diagnostics(key)
        self.ready = True

    async def refresh_open(self, language: str, paths: set[Path] | None) -> None:
        for key, document in tuple(self.open_documents.items()):
            path = uri_path(document[0])
            if paths is not None and path not in paths:
                continue
            text = await asyncio.to_thread(_read_document, path)
            if self.open_documents.get(key) is not document:
                continue
            if text is None:
                await self.close_document(key)
            else:
                await self.update(path, language, text)

    async def check(self, path: Path, language: str, text: str) -> list[dict]:
        start = perf_counter()
        uri, version = await self.update(path, language, text)
        if self.server == "typescript-language-server":
            rows = []
            for name in ("syntacticDiagnosticsSync", "semanticDiagnosticsSync"):
                response = await self.tsserver_request(name, {"file": str(path)})
                body = response.get("body")
                if not isinstance(body, list):
                    raise LspError(f"tsserver {name} returned no diagnostic list")
                rows.extend(tsserver_diagnostic(row) for row in body)
            self.last_latency_ms = (perf_counter() - start) * 1000
            return rows
        uri = await asyncio.to_thread(uri_key, uri)
        while True:
            self.changed.clear()
            if self.reader is None or self.reader.done():
                raise TransportError(
                    "Language server exited before publishing diagnostics"
                )
            packet = self.diagnostics.get(uri)
            if packet is not None and packet.get("version", version) == version:
                await asyncio.sleep(0.12)
                candidate = self.diagnostics.get(uri, packet)
                if candidate.get("version", version) == version:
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


def tsserver_diagnostic(row: dict) -> dict:
    def position(value: dict) -> dict[str, int]:
        return {"line": value["line"] - 1, "character": value["offset"] - 1}

    return {
        "range": {"start": position(row["start"]), "end": position(row["end"])},
        "severity": {"error": 1, "warning": 2, "message": 3, "suggestion": 4}[
            row["category"]
        ],
        "source": row.get("source") or "ts",
        "code": row["code"],
        "message": row["text"],
    }


type PoolKey = tuple[Path, str, str]


class LspPool:
    def __init__(self) -> None:
        self.clients: dict[PoolKey, LspClient] = {}
        self.stopping: dict[Path | None, asyncio.Task[int]] = {}
        self.owners: dict[PoolKey, set[Path]] = {}
        self._rust_lookups = WeakValueDictionary[Path, asyncio.Lock]()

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
        if None in self.stopping or workspace in self.stopping:
            raise LspError("Language servers are stopping for this workspace")
        async with asyncio.timeout(timeout):
            if language == "rust":
                # Keep discovery in request order until we know which client to lock.
                lookup = self._rust_lookups.setdefault(workspace, asyncio.Lock())
                async with lookup:
                    root = await asyncio.to_thread(_rust_root, workspace, path)
                    if self._rust_lookups.get(workspace) is not lookup:
                        raise LspError("Workspace stopped during Cargo discovery")
            key = (root, language, binary)
            if key not in self.clients:
                self.clients[key] = LspClient(root, binary)
            self.owners.setdefault(key, set()).add(workspace)
            client = self.clients[key]
            async with client.lock:
                if (
                    None in self.stopping
                    or workspace in self.stopping
                    or self.clients.get(key) is not client
                    or workspace not in self.owners.get(key, ())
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
            if (
                operation == "textDocument/formatting"
                and not client.supports_formatting
            ):
                raise LspError(f"{client.server} does not support document formatting")
            if operation == "textDocument/rename":
                # Rename ranges must refer to disk, including other open buffers.
                await client.refresh_open(key[1], None)
            if path is not None:
                uri, _ = await client.update(path, key[1], text)
                if "textDocument" in params:
                    params = {
                        **params,
                        "textDocument": {**params["textDocument"], "uri": uri},
                    }
            start = perf_counter()
            result = await client.request(operation, params)
            client.last_latency_ms = (perf_counter() - start) * 1000
            return result
        except (ValueError, LspError, OSError, asyncio.CancelledError) as exc:
            if (
                not client.ready
                or isinstance(exc, TransportError)
                or client.reader is None
                or client.reader.done()
                or client.process is None
                or client.process.returncode is not None
            ):
                await client.close()
                self.clients.pop(key)
                self.owners.pop(key, None)
            raise
        finally:
            if self.clients.get(key) is client:
                loop = asyncio.get_running_loop()
                idle = loop.call_later(
                    300,
                    lambda: loop.create_task(self._expire(key, client, idle)),
                )
                client.idle = idle

    async def _expire(
        self,
        key: PoolKey,
        client: LspClient,
        idle: asyncio.TimerHandle,
    ) -> bool:
        async with client.lock:
            if self.clients.get(key) is not client or client.idle is not idle:
                return False
            await client.close()
            self.clients.pop(key)
            self.owners.pop(key, None)
            return True

    async def refresh_workspace(
        self, root: Path, paths: set[Path], timeout: float
    ) -> None:
        async with asyncio.timeout(timeout):
            for key, client in tuple(self.clients.items()):
                if root in self.owners.get(key, ()):
                    async with client.lock:
                        if self.clients.get(key) is client and root in self.owners[key]:
                            await client.refresh_open(key[1], paths)

    async def invalidate_files(
        self, root: Path, paths: set[Path], timeout: float
    ) -> None:
        async with asyncio.timeout(timeout):
            watched = None
            for key, client in tuple(self.clients.items()):
                if root not in self.owners.get(key, ()):
                    continue
                async with client.lock:
                    if (
                        self.clients.get(key) is not client
                        or root not in self.owners[key]
                    ):
                        continue
                    if watched is None:
                        watched = await asyncio.to_thread(
                            _watched_files, root, tuple(paths)
                        )
                    changes, doc_keys = watched
                    await client.notify(
                        "workspace/didChangeWatchedFiles", {"changes": changes}
                    )
                    for doc_key in doc_keys:
                        if doc_key in client.open_documents:
                            await client.close_document(doc_key)

    async def stop_workspace(self, root: Path) -> int:
        return await self._stop(root)

    async def stop_all(self) -> int:
        return await self._stop(None)

    async def _stop(self, root: Path | None) -> int:
        task = self.stopping.get(root)
        if task is None:
            # Discovery can finish after even a complete stop with no active clients.
            if root is None:
                self._rust_lookups.clear()
            else:
                self._rust_lookups.pop(root, None)
            task = self.stopping[root] = asyncio.create_task(self._shutdown(root))
        return await asyncio.shield(task)

    async def _shutdown(self, root: Path | None) -> int:
        async def release(key: PoolKey, client: LspClient) -> bool:
            async with client.lock:
                if self.clients.get(key) is not client:
                    return False
                owners = self.owners[key]
                if root is not None and owners != {root}:
                    owners.discard(root)
                    return False
                await client.close()
                del self.clients[key], self.owners[key]
                return True

        try:
            targets = [
                (k, c)
                for k, c in self.clients.items()
                if root is None or root in self.owners[k]
            ]
            return sum(await asyncio.gather(*(release(k, c) for k, c in targets)))
        finally:
            del self.stopping[root]
