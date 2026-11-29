"""The projects agent-bridge has opened on this machine, most recent first (the Ctrl-A list)."""

from __future__ import annotations

import fcntl
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from agent_bridge.clock import RealClock, iso
from agent_bridge.safe_write import open_append
from agent_bridge.statedir import atomic_write_json, read_json, state_home

LIMIT = 200


class _CorruptRegistry(ValueError):
    pass


def registry_path() -> Path:
    return state_home() / "projects.json"


def _load_projects(path: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    data = read_json(path, default={"projects": []})
    items = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise _CorruptRegistry(path)
    valid = [p for p in items if isinstance(p, dict) and isinstance(p.get("repo"), str)]
    if strict and len(valid) != len(items):
        raise _CorruptRegistry(path)
    return valid


def projects() -> list[dict[str, Any]]:
    try:
        return _load_projects(registry_path())
    except (OSError, ValueError, RecursionError):
        return []


@contextmanager
def _edit_projects() -> Iterator[list[dict[str, Any]]]:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lock a separate inode: atomic_write_json replaces the registry inode itself.
    with open_append(state_home(), path.with_suffix(".lock")) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        items = _load_projects(path, strict=True)
        yield items
        atomic_write_json(path, {"projects": items}, root=state_home())


def remember(repo: Path, name: str) -> None:
    """Never raises: the list is a convenience, and a failed write must not stop a command."""
    with suppress(OSError, ValueError, RuntimeError):
        key = str(Path(repo).resolve())
        with _edit_projects() as items:
            rest = [p for p in items if p["repo"] != key]
            entry = {"repo": key, "name": name, "seen": iso(RealClock().now())}
            items[:] = [entry, *rest][:LIMIT]


def forget(repo: Path | str) -> None:
    with suppress(OSError, ValueError, RuntimeError):
        key = str(Path(repo).resolve())
        with _edit_projects() as items:
            items[:] = [p for p in items if p["repo"] not in (key, str(repo))]


def claim_opencode_port(repo: Path, candidates: Iterable[int], available: Callable[[int], bool]) -> int:
    """Reserve an idle project's assignment too, under a separate, stable lock inode."""
    home = state_home()
    home.mkdir(parents=True, exist_ok=True)
    key = str(repo.resolve())
    file = home / "opencode-ports.json"
    with open_append(home, home / "opencode-ports.lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assignments = read_json(file, default={})
        if not isinstance(assignments, dict) or not all(type(port) is int for port in assignments.values()):
            raise ValueError(f"invalid port registry: {file}")
        owners = {port: project for project, port in assignments.items() if project != key}
        for port in candidates:
            if not 1 <= port <= 65535:
                raise ValueError(f"invalid opencode port {port}")
            if port in owners or (port != assignments.get(key) and not available(port)):
                continue
            if port != assignments.get(key):
                assignments[key] = port
                atomic_write_json(file, assignments, root=home)
            return port
    raise ValueError("no available opencode port in the requested range; choose an unassigned port")
