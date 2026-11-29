from __future__ import annotations

import errno
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_bridge.backends import claude_code, opencode
from agent_bridge.backends.proc import StreamResult, run_streaming
from agent_bridge.engine import State

from fakebin import calls, claude_turn, scenario
from harness import DONE, make_engine, review_log
from test_claude_code import setup  # noqa: F401 (fixture re-export)
from test_opencode import SES, ev, make, send  # noqa: F401 (fixture re-export)


def test_successful_stream_leaves_background_job_and_does_not_wait_for_its_pipe(tmp_path) -> None:
    pids = []
    try:
        result = run_streaming(
            [sys.executable, "-c", "import subprocess; child = subprocess.Popen(['/bin/sleep', '20']); print(child.pid, flush=True)"],
            cwd=str(tmp_path), env={}, stdin_text=None, timeout=3, cancel=NeverCancel(), on_line=lambda s: pids.append(int(s)),
        )
        assert result.returncode == 0 and not result.timed_out and len(pids) == 1
        os.kill(pids[0], 0)  # The fixture child has not been killed on normal completion.
    finally:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
