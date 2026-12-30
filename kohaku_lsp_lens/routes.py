import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from kohakuterrarium.api.ext import current_engine, require_admin

from .broker import BROKER
from .lsp_client import LspError
from .models import (
    LensSettings,
    LensStatusResponse,
    OutlineResponse,
    ScanRequest,
    ScanResponse,
    StopRequest,
    StopResponse,
)
from .symbols import outline as make_outline


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        await BROKER.pool.stop_all()


router = APIRouter(
    dependencies=[Depends(require_admin), Depends(current_engine)], lifespan=lifespan
)


async def workspace_root(workspace: str | None, session_id: str | None) -> Path:
    try:
        root = await asyncio.to_thread(BROKER.root, workspace, None) if workspace else BROKER.root(None, session_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    if root is None:
        raise HTTPException(404, "Provide a workspace or start a Lens-enabled session")
    return root


@router.get("/status")
async def status(
    session_id: str | None = None, workspace: str | None = None
) -> LensStatusResponse:
    if workspace == "__all__":
        return await BROKER.read_status("__all__")
    root = (
        await workspace_root(workspace, session_id)
        if workspace
        else BROKER.root(None, session_id)
    )
    return await BROKER.read_status(root)


@router.post("/settings")
async def settings(patch: LensSettings) -> LensSettings:
    return await asyncio.to_thread(BROKER.configure, patch)


@router.post("/scan")
async def scan(body: ScanRequest) -> ScanResponse:
    root = await workspace_root(body.workspace, None)
    try:
        return await BROKER.scan(
            root,
            [body.path] if body.path else None,
            body.severity,
            (await BROKER.read_settings()).timeout_ms / 1000,
        )
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/outline")
async def outline(workspace: str, path: str) -> OutlineResponse:
    root = await workspace_root(workspace, None)
    try:
        return await make_outline(
            BROKER.pool, root, path, (await BROKER.read_settings()).timeout_ms / 1000
        )
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(504, "Language server timed out") from exc
    except LspError as exc:
        raise HTTPException(502, str(exc)) from exc
    except (ValueError, SyntaxError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/stop-servers")
async def stop(body: StopRequest) -> StopResponse:
    count = (
        await BROKER.pool.stop_workspace(await workspace_root(body.workspace, None))
        if body.workspace
        else await BROKER.pool.stop_all()
    )
    return StopResponse(stopped=count)
