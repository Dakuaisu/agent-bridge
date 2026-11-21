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

import tui_scenes as scenes


def test_real_terminal_bracketed_paste_does_not_quit_the_tui(tmp_path: Path) -> None:
    repo = scenes.blank(tmp_path)
    env = dict(os.environ, TERM="xterm-256color", AGENT_BRIDGE_NO_SPLASH="1", LANG="en_US.UTF-8")
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_bridge", "ui", "--repo", str(repo)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=repo,
        env=env,
        start_new_session=True,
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
        wait_for(b"New project")
        assert b"\x1b[?2004h" in output
        os.write(master, b"\x1b[200~q\x1b[201~\x1b[200~\x03\n\x1b[201~")
        os.write(master, b"?")
        wait_for(b"HELP")
        assert proc.poll() is None
        output = b""
        os.write(master, b"/\x1b[200~quit\nq\x1b[201~")
        wait_for(b"quit q")
        output = b""
        os.write(master, b"\x1b")
        wait_for(b"scroll")
        output = b""
        os.write(master, b"\x1b")
        wait_for(b"New project")
        output = b""
        os.write(master, b"n")
        wait_for(b"NEW PROJECT")
        output = b""
        os.write(master, "\x1b[200~cafe\u0301 漢\u0301\u0327x\x1b[201~".encode())
        wait_for("cafe\u0301 漢\u0301\u0327x".encode())
        assert "漢\u0301\u0327\u0301\u0327".encode() not in output
        output = b""
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 99, 0, 0))
        os.kill(proc.pid, signal.SIGWINCH)
        wait_for("cafe\u0301 漢\u0301\u0327x".encode())
        assert "漢\u0301\u0327\u0301\u0327".encode() not in output
        output = b""
        os.write(master, b"\x1b")
        wait_for(b"New project")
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
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        os.close(master)
