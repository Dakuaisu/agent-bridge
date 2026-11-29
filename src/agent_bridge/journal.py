"""The audit trail: events.jsonl (structured), loop.log (every message as delivered),
review.log (what the owner should look at), console.log (everything printed)."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any, BinaryIO, Callable

from agent_bridge.clock import Clock, iso
from agent_bridge.safe_write import open_append
from agent_bridge.statedir import StateDir

RULE = "=" * 70
LOG_TAIL_BYTES = 2_000_000
_TAIL_BLOCK = 8192
TRUNCATED_LINE = b"[earlier bytes omitted] "


class Journal:
    def __init__(self, sd: StateDir, clock: Clock, *, echo: bool = True) -> None:
        self.sd = sd
        self.clock = clock
        self.echo = echo
        self._lock = threading.Lock()
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append(fn)

    def _append(self, path: Path, text: str) -> None:
        with self._lock, open_append(self.sd.repo, path) as f:
            f.write(text)
            f.flush()

    def event(self, kind: str, **fields: Any) -> dict[str, Any]:
        record = {"ts": iso(self.clock.now()), "kind": kind, **fields}
        encoded = json.dumps(record, ensure_ascii=False, default=str)
        self._append(self.sd.events, encoded + "\n")
        for listener in tuple(self._listeners):
            try:
                listener(json.loads(encoded))
            except Exception:  # BROAD_EXCEPT_OK: optional callbacks must not interrupt the persisted journal.
                continue
        return record

    def transcript(self, heading: str, text: str) -> None:
        """One message or reply in loop.log, exactly as delivered."""
        stamp = self.clock.now().strftime("%Y-%m-%d %H:%M:%S")
        self._append(self.sd.loop_log, f"\n{RULE}\n{heading}  {stamp}\n{RULE}\n{text.rstrip()}\n")

    def review(self, title: str, body: str = "") -> None:
        stamp = self.clock.now().strftime("%Y-%m-%d %H:%M:%S")
        tail = f"{body.rstrip()}\n" if body.strip() else ""
        self._append(self.sd.review_log, f"\n=== {stamp} {title} ===\n{tail}")
        self.event("review", title=title, body=body)

    def console(self, line: str) -> None:
        self._append(self.sd.console_log, line.rstrip("\n") + "\n")
        if self.echo:
            print(line, file=sys.stdout, flush=True)

    def launch_marker(self, argv: list[str]) -> None:
        stamp = iso(self.clock.now())
        self._append(self.sd.console_log, f"\n=== launch {stamp}: agent-bridge {' '.join(argv)} ===\n")
        self.event("launch", argv=argv)


def read_events(path: Path, tail_bytes: int | None = None) -> list[dict[str, Any]]:
    """All events, or only those in the last `tail_bytes` of the file (status and logs need no more)."""
    records = []
    try:
        if tail_bytes is None:
            lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
        else:
            if tail_bytes <= 0:
                return records
            with path.open("rb") as f:
                size = f.seek(0, 2)
                offset = max(0, size - tail_bytes)
                f.seek(max(0, offset - 1))
                partial = offset > 0 and f.read(1) != b"\n"
                data = f.read(size - offset)
            if partial:
                _, _, data = data.partition(b"\n")
            lines = data.decode("utf-8", errors="replace").split("\n")
    except FileNotFoundError:
        return records
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
            if isinstance(event, dict):
                records.append(event)
        except json.JSONDecodeError:
            continue
    return records


def log_tail(stream: BinaryIO, n: int | None, *, max_bytes: int = LOG_TAIL_BYTES) -> bytes:
    """Read backward for the requested lines, up to the byte cap, leaving the cursor at EOF."""
    size = pos = stream.seek(0, 2)
    floor = max(0, size - max_bytes)
    blocks = []
    newlines = 0
    while pos > floor and (n is None or newlines < n + 2):
        start = max(floor, pos - _TAIL_BLOCK)
        stream.seek(start)
        block = stream.read(pos - start)
        blocks.append(block)
        newlines += block.count(b"\n")
        pos = start
    stream.seek(size)
    data = b"".join(reversed(blocks))
    if pos:
        _, newline, suffix = data.partition(b"\n")
        # An enormous last line is shown as a marked suffix, or retained for --follow.
        return suffix if newline and suffix else TRUNCATED_LINE + data
    return data
