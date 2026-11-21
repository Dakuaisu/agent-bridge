from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest
import tui_scenes as scenes

from agent_bridge.engine import State
from agent_bridge.registry import state_home
from agent_bridge.statedir import StateDir


@pytest.mark.parametrize(("rows", "cols"), [(16, 60), (30, 100)])
def test_real_terminal_approval_dialog_and_unlimited_cancel(tmp_path: Path, rows: int, cols: int) -> None:
    repo = scenes.plan_review(tmp_path)
    env = dict(os.environ, TERM="xterm-256color", AGENT_BRIDGE_NO_SPLASH="1", LANG="en_US.UTF-8")
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_bridge", "ui", "--repo", str(repo)],
        stdin=slave, stdout=slave, stderr=slave, cwd=repo, env=env, start_new_session=True,
    )
    os.close(slave)
    output = b""

    def wait_for(needle: bytes) -> None:
        nonlocal output
        deadline = time.monotonic() + 5
        while needle not in output and time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    output += os.read(master, 65536)
                except OSError:
                    break
        assert needle in output, output[-2000:]

    try:
        wait_for(b"\x1b[?25l")
        output = b""
        os.write(master, b"a")
        wait_for(b"APPROVE THE PLAN")
        wait_for(b"Approve + 1")
        wait_for(b"Approve only")
        wait_for(b"More...")
        wait_for(b"choose")
        output = b""
        os.write(master, b"\t")
        wait_for(b"Approve only")
        output = b""
        os.write(master, b"\t")
        wait_for(b"More...")
        output = b""
        os.write(master, b"\r")
        wait_for(b"MORE APPROVAL OPTIONS")
        output = b""
        os.write(master, b"\r")
        wait_for(b"APPROVE AND RUN UNLIMITED")
        wait_for(b"Cancel")
        wait_for(b"Run unlimited")
        output = b""
        os.write(master, b"\r")
        wait_for(b"approve")
        output = b""
        os.write(master, b"q")
        wait_for(b"\x1b[?2004l")
        deadline = time.monotonic() + 5
        while proc.poll() is None and time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    os.read(master, 65536)
                except OSError:
                    break
        assert proc.wait(timeout=1) == 0
        assert State.load(StateDir(repo).state).phase == "PLAN_REVIEW"
        assert not list((state_home() / "ui").glob("*"))
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        os.close(master)
