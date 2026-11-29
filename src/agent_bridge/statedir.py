"""The .bridge/ folder: layout, atomic writes, the single-instance lock, STOP; and, outside the repo, the owner
inbox and the trusted copies of waiting plan changes."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import socket
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from agent_bridge.safe_write import ensure_directory, read_file, replace, unlink


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


_UMASK = _umask()


def atomic_write_text(path: Path, text: str, *, root: Path | None = None) -> None:
    """Write via a temp file and rename. A symlink keeps pointing at its (rewritten) target, the file keeps its
    mode (new files get the umask's), and a file that used CRLF line endings keeps them."""
    if root is not None:
        from agent_bridge.safe_write import atomic_write

        atomic_write(root, path, text)
        return
    path = Path(os.path.realpath(path)) if Path(path).is_symlink() else Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        st = path.stat()
        mode = st.st_mode & 0o7777
        with path.open("rb") as existing:
            crlf = b"\r\n" in existing.read(65536)
    except FileNotFoundError:
        mode, crlf = 0o666 & ~_UMASK, False
    if crlf and "\r\n" not in text:
        text = text.replace("\n", "\r\n")
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def atomic_write_json(path: Path, data: Any, *, root: Path | None = None) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n", root=root)


def state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "agent-bridge"


def control_dir(repo: Path) -> Path:
    """The repo's owner-only state, outside the repo: a sandboxed builder can write the repo, never this."""
    real = os.path.realpath(repo)
    slug = re.sub(r"[^a-z0-9]+", "-", os.path.basename(real).lower()).strip("-") or "repo"
    return state_home() / "repos" / f"{slug}-{hashlib.sha1(real.encode()).hexdigest()[:12]}"


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def read_record(root: Path, path: Path) -> dict[str, Any]:
    try:
        data = json.loads(read_file(root, path).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


class LockHeld(Exception):
    def __init__(self, info: dict[str, Any]) -> None:
        self.info = info
        pid = info.get("pid", "?")
        since = info.get("started", "?")
        super().__init__(f"another agent-bridge is running on this repo (pid {pid}, since {since})")


class BridgeLock:
    """flock on the external StateDir.lock. The OS drops it when the process dies."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self, info: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError(f"unsafe lock file: {self.path}")
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise LockHeld(read_lock_info(self.path)) from None
        except OSError:
            os.close(fd)
            raise
        record = {"pid": os.getpid(), "host": socket.gethostname(), **info}
        os.ftruncate(fd, 0)
        os.write(fd, (json.dumps(record) + "\n").encode())
        os.fsync(fd)
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> BridgeLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def read_lock_info(path: Path) -> dict[str, Any]:
    try:
        info = read_json(path)
    except (OSError, ValueError):
        info = None
    return info if isinstance(info, dict) and info else {"pid": "?"}


def lock_holder(path: Path) -> dict[str, Any] | None:
    """Who holds the lock, or None. Probes with a non-blocking flock; never blocks or steals."""
    if not path.exists():
        return None
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise OSError(f"unsafe lock file: {path}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return read_lock_info(path) or {"pid": "?"}
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


@dataclass(frozen=True)
class InboxItem:
    path: Path
    data: dict[str, Any]
    error: str | None = None

    @property
    def kind(self) -> str:
        return str(self.data.get("kind", ""))


class StateDir:
    def __init__(self, repo: Path) -> None:
        self.repo = Path(repo)
        self.root = self.repo / ".bridge"
        self.stop_since_ns: int | None = None
        self.control = control_dir(self.repo)
        if self.control.resolve().is_relative_to(self.repo.resolve()):
            raise OSError("agent-bridge control directory must be outside the repository")
        if self.control.is_symlink():
            raise OSError(f"unsafe control directory: {self.control}")
        self.control.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.control.is_symlink() or self.control.stat().st_uid != os.geteuid():
            raise OSError(f"unsafe control directory: {self.control}")
        self.control.chmod(0o700)
        if (self.root / "state.json").exists() and not (self.control / "state.json").exists():
            raise OSError(f"legacy state requires manual migration: {self.root / 'state.json'}")

    def ensure(self) -> None:
        for d in (self.root, self.plan, self.plan / "changes", self.turns, self.reports):
            ensure_directory(self.repo, d)
        ensure_directory(self.control, self.inbox)

    @property
    def state(self) -> Path:
        return self.control / "state.json"

    @property
    def lock(self) -> Path:
        return self.control / "lock"

    @property
    def events(self) -> Path:
        return self.root / "events.jsonl"

    @property
    def loop_log(self) -> Path:
        return self.root / "loop.log"

    @property
    def review_log(self) -> Path:
        return self.root / "review.log"

    @property
    def console_log(self) -> Path:
        return self.root / "console.log"

    @property
    def serve_log(self) -> Path:
        return self.root / "serve.log"

    @property
    def sessions(self) -> Path:
        return self.root / "sessions.json"

    @property
    def plan(self) -> Path:
        return self.root / "plan"

    @property
    def turns(self) -> Path:
        return self.root / "turns"

    @property
    def builder_last(self) -> Path:
        return self.root / "builder_last.md"

    @property
    def inbox(self) -> Path:
        return self.control / "inbox"

    @property
    def trusted_changes(self) -> Path:
        """What the planner proposed for each plan change waiting for the owner; .bridge/plan/changes is the display copy."""
        return self.control / "plan-changes"

    def plan_changes(self, blocked: dict[str, Any]) -> list[dict[str, Any]]:
        """History is a display artifact; waiting changes are identified by trusted state."""
        records = {}
        for p in (self.plan / "changes").glob("PC-*.json"):
            if (record := read_record(self.repo, p)).get("id") == p.stem and record.get("status") != "awaiting":
                records[p.stem] = record
        for pc, affects in blocked.get("changes", {}).items():
            if not re.fullmatch(r"PC-\d+", pc):
                continue
            fixed = read_record(self.control, self.trusted_changes / f"{pc}.json").get("record")
            record = fixed if isinstance(fixed, dict) else {}
            records[pc] = {**record, "id": pc, "status": "awaiting", "affects": affects,
                           "title": record.get("title", "Protected proposal unavailable"),
                           "diff": f".bridge/plan/changes/{pc}.diff"}
        return [records[pc] for pc in sorted(records)]

    @property
    def stop_file(self) -> Path:
        return self.root / "STOP"

    @property
    def stop_now_file(self) -> Path:
        return self.root / "STOP_NOW"

    @property
    def agent_pid(self) -> Path:
        return self.root / "agent.pid"

    @property
    def unsent(self) -> Path:
        return self.root / "unsent_reply.md"

    @property
    def paused(self) -> Path:
        return self.root / "PAUSED.md"

    @property
    def owner_todo(self) -> Path:
        return self.root / "owner_todo.md"

    @property
    def reports(self) -> Path:
        return self.root / "reports"

    @property
    def report(self) -> Path:
        return self.root / "report.md"

    # -- stop

    def stop_requested(self) -> bool:
        return self._has_stop(self.stop_file) or self.stop_now_requested()

    def stop_now_requested(self) -> bool:
        return self._has_stop(self.stop_now_file)

    def _has_stop(self, path: Path) -> bool:
        try:
            modified = path.stat().st_mtime_ns
        except FileNotFoundError:
            return False
        return self.stop_since_ns is None or modified >= self.stop_since_ns

    def request_stop(self, now: bool = False) -> None:
        atomic_write_text(self.stop_file, "", root=self.repo)
        if now:
            atomic_write_text(self.stop_now_file, "", root=self.repo)

    def clear_stop(self) -> None:
        unlink(self.repo, self.stop_file)
        unlink(self.repo, self.stop_now_file)

    # -- owner inbox: say, approvals and decisions docs, queued for the running loop

    def inbox_put(self, kind: str, payload: dict[str, Any], stamp: str) -> Path:
        ensure_directory(self.control, self.inbox)
        seq = len(list(self.inbox.glob("*.json")))
        path = self.inbox / f"{stamp.replace(':', '').replace('-', '')}-{os.getpid()}-{seq:03d}-{kind}.json"
        atomic_write_json(path, {"kind": kind, "queued": stamp, **payload}, root=self.control)
        return path

    def inbox_peek(self) -> list[InboxItem]:
        """Queued items, oldest first. They stay queued until ack(), so a crash loses nothing."""
        items = []
        for p in sorted(self.inbox.glob("*.json")):
            try:
                data = json.loads(read_file(self.control, p).decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("expected a JSON object")
            except FileNotFoundError:
                continue
            except (OSError, ValueError, RecursionError) as e:
                items.append(InboxItem(p, {}, f"{type(e).__name__}: {e}"))
            else:
                items.append(InboxItem(p, data))
        return items

    def inbox_set_aside(self, item: InboxItem, error: str) -> Path:
        """A queued item that failed: kept for the owner in inbox/failed/, never retried automatically."""
        failed = self.inbox / "failed"
        ensure_directory(self.control, failed)
        target = failed / item.path.name
        with contextlib.suppress(FileNotFoundError):
            replace(self.control, item.path, target)
        atomic_write_text(failed / f"{item.path.stem}.error.txt", error + "\n", root=self.control)
        return target

    def inbox_ack(self, item: InboxItem) -> None:
        done = self.inbox / "delivered"
        ensure_directory(self.control, done)
        with contextlib.suppress(FileNotFoundError):
            replace(self.control, item.path, done / item.path.name)

    def iter_turn_files(self) -> Iterator[Path]:
        return iter(sorted(self.turns.glob("*.jsonl")))
