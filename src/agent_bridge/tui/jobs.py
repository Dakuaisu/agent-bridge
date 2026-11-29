"""Owner actions run as agent-bridge CLI commands in their own session, so closing the UI never stops them."""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from agent_bridge.registry import state_home
from agent_bridge.runtime import cli_argv
from agent_bridge.journal import log_tail
from agent_bridge.safe_write import ensure_directory, open_append, unlink
from agent_bridge.statedir import atomic_write_text

KEEP = 200
HEADER = "$ agent-bridge "


def ui_dir() -> Path:
    d = state_home() / "ui"
    state_home().mkdir(parents=True, exist_ok=True)
    ensure_directory(state_home(), d)
    return d


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def payload(label: str, text: str) -> str:
    """Long text reaches the CLI as @file: no quoting, no argv limits, and it stays for the record."""
    path = ui_dir() / f"{_stamp()}-{label}.md"
    atomic_write_text(path, text, root=state_home())
    return f"@{path}"


@dataclass
class Job:
    label: str
    argv: list[str]
    cwd: Path
    log: Path
    proc: Any
    started: float
    then: Callable[[Job], None] | None = None
    code: int | None = None

    def output(self) -> str:
        return "\n".join(self._lines(None))

    def _lines(self, n: int | None) -> list[str]:
        try:
            with self.log.open("rb") as stream:
                text = log_tail(stream, n).decode("utf-8", "replace")
        except OSError:
            return []
        return [line for line in text.splitlines() if not line.startswith(HEADER)]

    def tail(self, n: int = 2) -> list[str]:
        if not n:
            return []
        lines = [line.strip() for line in self._lines(n + 10) if line.strip()]
        if len(lines) < n:
            lines = [line.strip() for line in self._lines(None) if line.strip()]
        return lines[-n:]


class Runner:
    def __init__(self, popen: Callable[..., Any] = subprocess.Popen) -> None:
        self._popen = popen
        self.jobs: list[Job] = []

    def start(self, label: str, argv: list[str], *, cwd: Path, then: Callable[[Job], None] | None = None) -> Job:
        log = ui_dir() / f"{_stamp()}-{label}.log"
        with open_append(state_home(), log) as out:
            out.write(f"{HEADER}{' '.join(argv)}\n")
            out.flush()
            proc = self._popen(
                cli_argv(argv),
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=dict(os.environ),
            )
        job = Job(label, list(argv), Path(cwd), log, proc, time.monotonic(), then)
        self.jobs.append(job)
        self._prune()
        return job

    def poll(self) -> list[Job]:
        done = []
        for job in list(self.jobs):
            code = job.proc.poll()
            if code is not None:
                job.code = code
                self.jobs.remove(job)
                done.append(job)
        return done

    def busy(self, cwd: Path | None = None) -> list[Job]:
        return [j for j in self.jobs if cwd is None or j.cwd == cwd]

    def _prune(self) -> None:
        try:
            files = sorted(ui_dir().iterdir())
        except OSError:
            return
        for old in files[:-KEEP]:
            try:
                unlink(state_home(), old)
            except OSError:
                pass
