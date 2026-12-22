"""Run an agent CLI as a streaming subprocess with a deadline, a cancel flag and a monitor hook.

The child gets its own process group, so a timeout or cancel ends it and everything it started.
"""

from __future__ import annotations

import errno
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from agent_bridge.backends.base import CancelToken


@dataclass
class StreamResult:
    returncode: int | None
    stderr: str
    lines: list[str] = field(default_factory=list)
    timed_out: bool = False
    cancelled: bool = False
    stalled_warned: bool = False


class MonitorStop(Exception):
    """Raised by a monitor to end the turn; the original error is carried in `error`."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(str(error))
        self.error = error


def end_child(proc: subprocess.Popen[str], *, error: BaseException | None = None) -> None:
    """End the child's group on the way out of an interrupted turn; a second Ctrl-C skips the grace period."""
    try:
        kill_group(proc, grace=5.0)
    except KeyboardInterrupt as interrupted:
        try:
            _signal_group(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError) as cleanup:
            primary = interrupted if error is None else error
            primary.add_note(f"Process group {proc.pid} cleanup failed: {cleanup}")
        if error is None:
            raise
    except (OSError, subprocess.SubprocessError) as cleanup:
        if error is None:
            raise
        error.add_note(f"Process group {proc.pid} cleanup failed: {cleanup}")


def _signal_group(pgid: int, sig: int) -> bool:
    """Signal (or probe) a group; False means no live member remains."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    except PermissionError as denied:
        if sys.platform != "darwin" or denied.errno != errno.EPERM:
            raise
        # Darwin can return EPERM for a zombie-only group, even for signal 0.
        try:
            listing = subprocess.run(["/bin/ps", "-axo", "pgid=,stat="], capture_output=True, text=True, check=True, timeout=1)
        except (OSError, subprocess.SubprocessError) as probe:
            raise denied from probe
        rows = [line.split() for line in listing.stdout.splitlines() if line.strip()]
        if not rows or any(len(row) != 2 or not row[0].isdecimal() for row in rows):
            denied.add_note("Could not verify process-group membership from ps output")
            raise
        if any(int(group) == pgid and not state.startswith("Z") for group, state in rows):
            raise
        return False
    return True


def kill_group(proc: subprocess.Popen[str], grace: float = 10.0) -> None:
    """Stop a process started with start_new_session, including any surviving descendants."""
    pgid = proc.pid  # The group survives its leader; looking up the leader's PGID can fail.
    if _signal_group(pgid, signal.SIGTERM):
        deadline = time.monotonic() + grace
        while True:
            proc.poll()  # Reap the leader, but wait for the group, not just the leader.
            if not _signal_group(pgid, 0):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _signal_group(pgid, signal.SIGKILL)
                break
            time.sleep(min(remaining, 0.05))
    proc.wait(timeout=5)


def run_streaming(
    cmd: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    stdin_text: str | None,
    timeout: float,
    cancel: CancelToken,
    on_line: Callable[[str], None],
    monitor: Callable[[], None] | None = None,
    monitor_every: float = 15.0,
    stall_after: float = 1800.0,
    on_stall: Callable[[float], bool | None] | None = None,
    poll: float = 0.25,
    on_start: Callable[[subprocess.Popen[str]], None] | None = None,
) -> StreamResult:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    err_chunks: list[str] = []
    result = StreamResult(returncode=None, stderr="")
    start = last_output = last_monitor = time.monotonic()
    selector = selectors.DefaultSelector()
    buffers: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}

    def emit(line: bytes, source: str) -> None:
        nonlocal last_output
        if source == "stderr":
            err_chunks.append(line.decode("utf-8", "replace"))
        elif item := line.rstrip(b"\r\n").decode("utf-8", "replace"):
            last_output = time.monotonic()
            result.lines.append(item)
            on_line(item)

    def read_ready(key: selectors.SelectorKey) -> bool:
        try:
            data = os.read(key.fd, 65536)
        except BlockingIOError:
            return False
        if not data:
            selector.unregister(key.fileobj)
            return False
        buf = buffers[key.data]
        buf.extend(data)
        start_at = 0
        while (end := buf.find(b"\n", start_at)) >= 0:
            emit(bytes(buf[start_at : end + 1]), key.data)
            start_at = end + 1
        if start_at:
            del buf[:start_at]
        return True

    def feed() -> None:
        assert proc.stdin is not None
        try:
            with proc.stdin as stream:
                stream.write(stdin_text or "")
        except (BrokenPipeError, OSError):
            pass

    sender = None
    try:
        for name in buffers:
            pipe = getattr(proc, name)
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ, name)
        if on_start is not None:
            on_start(proc)
        if stdin_text is not None:
            sender = threading.Thread(target=feed, daemon=True)
            sender.start()
        while True:
            delay = max(0, min(poll, timeout - (time.monotonic() - start)))
            if selector.get_map():
                for key, _ in selector.select(delay):
                    read_ready(key)
            elif proc.poll() is None:
                time.sleep(delay)
            now = time.monotonic()
            if cancel.is_set():
                result.cancelled = True
                break
            if proc.poll() is not None:
                # Drain what's available without waiting on pipes inherited by background jobs.
                for key in list(selector.get_map().values()):
                    for _ in range(32):
                        if not read_ready(key):
                            break
                break
            if now - start >= timeout:
                result.timed_out = True
                break
            if monitor is not None and now - last_monitor >= monitor_every:
                last_monitor = now
                monitor()
            if on_stall is not None and not result.stalled_warned and now - last_output > stall_after:
                if on_stall(now - last_output):
                    last_output = now  # quiet, but known to be working: ask again after another stall_after
                else:
                    result.stalled_warned = True
        for name, data in buffers.items():
            if data:
                emit(bytes(data), name)
        if result.cancelled or result.timed_out or proc.returncode != 0:
            end_child(proc)
    except BaseException as error:
        # Ctrl-C, SIGTERM (turned into KeyboardInterrupt), a monitor stop or a parser error: the agent must not
        # outlive its turn, or a resent turn would run beside it.
        end_child(proc, error=error.error if isinstance(error, MonitorStop) else error)
        raise
    finally:
        selector.close()
        proc.stdout.close()
        proc.stderr.close()
        if sender is not None:
            sender.join(timeout=0.1)
        elif proc.stdin is not None:
            proc.stdin.close()
    result.returncode = proc.returncode
    result.stderr = "".join(err_chunks)
    return result
