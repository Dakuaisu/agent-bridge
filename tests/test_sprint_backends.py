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


def local_server(backend, monkeypatch):
    status = {}
    posts = []

    def api(method, path):
        if (method, path) == ("GET", "/session/status"):
            return dict(status)
        if method == "POST" and path.endswith("/abort"):
            posts.append(path)
            status.pop(path.split("/")[2], None)
            return True
        return []

    monkeypatch.setattr(backend.server, "ensure", lambda: None)
    monkeypatch.setattr(backend.server, "api", api)
    return status, posts


@pytest.mark.parametrize("reason,expected", [("limit", SessionLimit), ("timeout", Timeout), ("cancel", Cancelled)])
def test_silent_opencode_session_is_correlated_aborted_and_reused(make, tmp_path, monkeypatch, reason, expected) -> None:
    path = tmp_path / "opencode.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE session (id TEXT, title TEXT, directory TEXT, parent_id TEXT)")
    backend = make(db=opencode.OpencodeDB(path))
    status, posts = local_server(backend, monkeypatch)
    status["ses_other"] = {"type": "busy"}
    launches = []

    def stream(cmd, *, on_line, monitor, **kw):
        launches.append(cmd)
        if len(launches) == 1:
            title = cmd[cmd.index("--title") + 1]
            with sqlite3.connect(path) as conn:
                conn.execute("INSERT INTO session VALUES (?, ?, ?, NULL)", (SES, title, str(backend.repo)))
                conn.execute("INSERT INTO session VALUES (?, ?, ?, NULL)", ("ses_other", title, str(tmp_path / "other")))
            status[SES] = {"type": "retry", "message": "You've hit your session limit", "next": time.time() + 7200}
            if reason == "limit":
                monitor()
                pytest.fail("monitor should end the silent retry")
            return StreamResult(None, "", timed_out=reason == "timeout", cancelled=reason == "cancel")
        on_line(json.dumps(ev("text", text="continued")))
        return StreamResult(0, "")

    monkeypatch.setattr(opencode, "run_streaming", stream)
    recorded = []
    with pytest.raises(expected):
        backend.send("go", timeout=2, on_event=lambda _: None, cancel=NeverCancel(), on_session=recorded.append)
    assert recorded == [SES] and posts == [f"/session/{SES}/abort"] and "ses_other" in status
    reply, _, _ = send(backend)
    assert reply.session_id == SES and reply.text == "continued"
    assert "--title" not in launches[1] and launches[1][launches[1].index("--session") + 1] == SES


def test_opencode_keeps_child_tools_and_discards_child_text_and_context(make, tmp_path, monkeypatch, clock) -> None:
    path = tmp_path / "opencode.db"
    home = tmp_path
    monkeypatch.setenv("HOME", str(home))
    backend = make(db=opencode.OpencodeDB(path))
    status, _ = local_server(backend, monkeypatch)
    backend.resume(SES)
    child = "ses_child"
    target = home / "sibling" / "notes.md"
    part = {"type": "tool", "tool": "write", "id": "db-only", "state": {"input": {"filePath": str(target)}, "status": "completed"}}
    streamed = {"type": "tool", "tool": "bash", "id": "streamed", "state": {"input": {"command": "true"}, "status": "completed"}}
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE session (id TEXT, parent_id TEXT)")
        conn.execute("INSERT INTO session VALUES (?, ?)", (child, SES))
        conn.execute("CREATE TABLE part (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)")
        conn.executemany("INSERT INTO part VALUES (?, ?, ?, ?)", [(p["id"], child, int(time.time() * 1000) + 1000, json.dumps(p)) for p in (part, streamed)])

    def stream(cmd, *, on_line, **kw):
        for event in (
            {**ev("text", text="child prose"), "sessionID": child},
            {**ev("step_finish", tokens={"input": 999}), "sessionID": child},
            {**ev("tool_use", **streamed), "sessionID": child},
            ev("text", text="parent report"), ev("step_finish", tokens={"input": 12}),
        ):
            on_line(json.dumps(event))
        return StreamResult(0, "")

    monkeypatch.setattr(opencode, "run_streaming", stream)
    reply, events, _ = send(backend)
    assert reply.text == "parent report" and reply.steps == ["parent report"] and reply.context_tokens == 12
    assert [t.name for t in reply.tool_calls] == ["bash", "write"]
    assert [e.tool for e in events if e.kind == "tool"] == ["subagent bash", "subagent write"]
    eng = make_engine(backend.repo, clock, builder=[], supervisor=[])
    assert eng._outside_repo(reply) == [f"write: {target}"]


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


def test_missing_opencode_session_rotates_without_backoff(make, clock, monkeypatch) -> None:
    backend = make()
    local_server(backend, monkeypatch)
    eng = make_engine(backend.repo, clock, builder=[], supervisor=[DONE])
    backend.resume(SES)
    eng.st.sessions["builder"] = {"engine": backend.engine, "id": SES}
    eng.backends["builder"] = backend
    launched = []

    def stream(cmd, *, on_line, **kw):
        launched.append(cmd)
        if len(launched) == 1:
            on_line(json.dumps({"type": "error", "sessionID": SES, "error": {"data": {"message": f"Session not found: {SES}"}}}))
            return StreamResult(1, "")
        on_line(json.dumps({**ev("text", text="fixed"), "sessionID": "ses_replacement"}))
        return StreamResult(0, "")

    monkeypatch.setattr(opencode, "run_streaming", stream)
    eng.kickoff("go")
    assert eng.run() == 0 and not clock.slept
    assert "--session" in launched[0] and "--title" in launched[1]
    assert "stored session no longer exists" in launched[1][-1] and "SESSION MISSING (builder)" in review_log(backend.repo)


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


def test_opencode_does_not_classify_stdout_without_a_result(make, monkeypatch) -> None:
    backend = make()
    local_server(backend, monkeypatch)

    def stream(cmd, *, on_line, **kw):
        line = json.dumps(ev("text", text="a fixture printed an unknown option"))
        on_line(line)
        return StreamResult(1, "", [line])

    monkeypatch.setattr(opencode, "run_streaming", stream)
    with pytest.raises(TransientError, match="no result and no stderr"):
        send(backend)


def test_opencode_timeout_counts_reported_cost_and_stops_before_retry(make, clock, monkeypatch) -> None:
    backend = make()
    local_server(backend, monkeypatch)
    eng = make_engine(backend.repo, clock, builder=[], supervisor=[], toml="[budget]\nmax_cost_usd = 4\n")
    eng.backends["builder"] = backend
    spawned = []

    def stream(cmd, *, on_line, **kw):
        spawned.append(cmd)
        on_line(json.dumps(ev("step_finish", cost=5, tokens={"input": 2})))
        return StreamResult(None, "", timed_out=True)

    monkeypatch.setattr(opencode, "run_streaming", stream)
    eng.kickoff("fixture")
    assert eng.run() == 3 and len(spawned) == 1
    st = State.load(eng.sd.state)
    assert "max_cost_usd" in st.pause["detail"] and st.usage["cost_usd"] == 5
    assert st.usage["roles"]["builder"]["cost_usd"] == 5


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


@pytest.mark.parametrize("os_limit", [False, True])
def test_opencode_reports_message_argument_size(make, monkeypatch, os_limit) -> None:
    backend = make()
    local_server(backend, monkeypatch)

    def stream(cmd, **kw):
        if os_limit:
            raise OSError(errno.E2BIG, "fixture argument limit")
        pytest.fail("oversized message should not start a process")

    monkeypatch.setattr(opencode, "run_streaming", stream)
    with pytest.raises(MessageTooLarge, match="bytes|byte message"):
        send(backend, message="x" * (10 if os_limit else 140_000))
