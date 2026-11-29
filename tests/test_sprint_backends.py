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
from agent_bridge.backends.base import Cancelled, MessageTooLarge, NeverCancel, SessionLimit, Timeout, TransientError
from agent_bridge.backends.proc import StreamResult, run_streaming
from agent_bridge.engine import State

from fakebin import calls, claude_turn, scenario
from harness import DONE, make_engine, review_log
from test_claude_code import setup  # noqa: F401 (fixture re-export)
from test_opencode import SES, ev, make, send  # noqa: F401 (fixture re-export)


def test_missing_claude_adapter_session_rotates_without_backoff(setup, clock) -> None:
    make_claude, tmp = setup
    backend = make_claude("builder")
    record = scenario(tmp, [
        {"exit": 1, "stderr": "No conversation found with session ID: expired"},
        claude_turn("fixed"),
    ])
    eng = make_engine(backend.repo, clock, builder=[], supervisor=[DONE])
    backend.resume("expired")
    eng.st.sessions["builder"] = {"engine": backend.engine, "id": "expired"}
    eng.backends["builder"] = backend
    eng.kickoff("go")
    assert eng.run() == 0 and not clock.slept
    a, b = calls(record)
    assert "--resume" in a["args"] and "--session-id" in b["args"] and "--resume" not in b["args"]
    assert "stored session no longer exists" in b["stdin"] and "SESSION MISSING (builder)" in review_log(backend.repo)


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


def test_claude_adapter_does_not_classify_stdout_without_a_result(setup) -> None:
    make_claude, tmp = setup
    scenario(tmp, [{"lines": ["a fixture printed error: unrecognized arguments"], "exit": 1}])
    with pytest.raises(TransientError, match="no result and no stderr"):
        send(make_claude("builder"))


@pytest.mark.parametrize("args", ["--version", "auth"])
def test_claude_adapter_preflight_reports_subprocess_failure(setup, clock, monkeypatch, args) -> None:
    from agent_bridge import runtime

    make_claude, _ = setup
    backend = make_claude("builder")
    eng = make_engine(backend.repo, clock, builder=[], supervisor=[])
    eng.backends["builder"] = backend

    def run(cmd, **kw):
        if cmd[1] == args:
            raise subprocess.TimeoutExpired(cmd, 60)
        return subprocess.CompletedProcess(cmd, 0, stdout="fixture version", stderr="")

    monkeypatch.setattr(claude_code.subprocess, "run", run)
    monkeypatch.setattr(runtime, "version_warning", lambda *args: None)
    fatal, _ = runtime.preflight(eng, roles=("builder",))
    assert len(fatal) == 1 and fatal[0].startswith("builder:") and "60 seconds" in fatal[0]
