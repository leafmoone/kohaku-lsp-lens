"""Keep project discovery separate from KT's stateful write confirmation."""

from pathlib import Path

from kohakuterrarium.modules.tool.base import ToolContext
from kohakuterrarium.terrarium.creature.host_resources import host_resources_allowed

from .runners import infer_under, resolve_target


def host_checks_allowed(context: ToolContext | None) -> bool:
    # The long-lived language servers do not run under KT's subprocess sandbox.
    return context is None or (
        host_resources_allowed(context)
        and not {
            "network_policy",
            "write_policy",
            "read_policy",
            "subprocess_runner",
        }.intersection(context.runtime_services)
    )


def agent_target(
    default: Path, value: str | None, context: ToolContext | None
) -> tuple[Path, Path]:
    if not host_checks_allowed(context):
        raise PermissionError(
            "LSP Lens host analysis is unavailable in this confined context"
        )
    guard = context.path_guard if context else None
    if guard is None or guard.mode != "block":
        return resolve_target(default, value)
    base = default.resolve()
    boundary = Path(guard.cwd).resolve()
    target = (base / Path(value).expanduser()).resolve() if value is not None else base
    if not target.is_relative_to(boundary):
        raise PermissionError(
            "LSP Lens project analysis is outside the allowed workspace"
        )
    if value is None:
        return base, target
    fallback = base if base.is_relative_to(boundary) else boundary
    return infer_under(target, fallback, boundary), target


def edit_target(
    default: Path, value: str, context: ToolContext | None
) -> tuple[Path, Path] | None:
    """Observe the native tool's exact target; never acknowledge a warning for it."""
    target = (
        context.resolve_path(value)
        if context
        else (default / Path(value).expanduser()).resolve()
    )
    guard = context.path_guard if context else None
    if (
        guard is not None
        and guard.mode != "off"
        and not target.is_relative_to(Path(guard.cwd).resolve())
    ):
        if guard.mode == "block":
            return None
        # KT keeps warning acknowledgements per canonical file, not per project.
        key = str(target)
        if key not in getattr(guard, "_warned_paths", ()) and key not in getattr(
            guard, "session_allowed_paths", ()
        ):
            return None
    return agent_target(default, str(target), context)
