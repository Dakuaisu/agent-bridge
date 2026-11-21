from __future__ import annotations

import errno
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_bridge.backends import opencode, proc
from agent_bridge.backends.base import NeverCancel, Reply, TransientError, Unsupported, select_text
from agent_bridge.backends.claude_code import child_env
from agent_bridge.backends.fake import FakeBackend, FakeStep
from agent_bridge.clock import FakeClock
from agent_bridge.config import RoleConfig
from agent_bridge.protocol import parse_supervisor


def test_group_cleanup_escalates_even_when_leader_has_exited(monkeypatch: pytest.MonkeyPatch) -> None:
    leader = Mock(spec=subprocess.Popen, pid=123, returncode=0)
    leader.poll.return_value = leader.wait.return_value = 0
    signals: list[int] = []

    def signal_group(pgid: int, sig: int) -> None:
        assert pgid == leader.pid
        signals.append(sig)

    def getpgid(pid: int) -> int:
        raise ProcessLookupError(pid)

    monkeypatch.setattr(proc.os, "killpg", signal_group)
    monkeypatch.setattr(proc.os, "getpgid", getpgid)

    proc.kill_group(leader, grace=0)

    assert [sig for sig in signals if sig] == [signal.SIGTERM, signal.SIGKILL]


@pytest.mark.parametrize("denied_signal", [signal.SIGTERM, 0, signal.SIGKILL])
@pytest.mark.parametrize("member_state", ["absent", "Z", "S"])
def test_darwin_group_cleanup_verifies_permission_denial(
    monkeypatch: pytest.MonkeyPatch, denied_signal: int, member_state: str,
) -> None:
    leader = Mock(spec=subprocess.Popen, pid=123)
    leader.poll.return_value = None
    leader.wait.return_value = -signal.SIGTERM
    signals: list[int] = []
    denied = PermissionError(errno.EPERM, "fixture permission denied")

    def signal_group(pgid: int, sig: int) -> None:
        assert pgid == leader.pid
        signals.append(sig)
        if sig == denied_signal:
            raise denied

    rows = "456 S+\n" if member_state == "absent" else f"456 S+\n123 {member_state}\n"
    listing = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=rows))
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(proc.os, "killpg", signal_group)
    monkeypatch.setattr(proc.subprocess, "run", listing)

    if member_state == "S":
        with pytest.raises(PermissionError) as caught:
            proc.kill_group(leader, grace=0)
        assert caught.value is denied
    else:
        proc.kill_group(leader, grace=0)
        leader.wait.assert_called_once()

    listing.assert_called_once()
    assert signals[-1] == denied_signal


def test_stream_cleanup_failure_preserves_primary_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failure = TransientError("fixture monitor stop")
    denial = PermissionError(errno.EPERM, "fixture group still running")
    monkeypatch.setattr(proc, "kill_group", Mock(side_effect=denial))
    children: list[subprocess.Popen[str]] = []

    def stop(_: str) -> None:
        raise proc.MonitorStop(failure)

    with pytest.raises(proc.MonitorStop) as caught:
        try:
            proc.run_streaming(
                [sys.executable, "-c", "print('fixture', flush=True)"], cwd=str(tmp_path), env={},
                stdin_text=None, timeout=2, cancel=NeverCancel(), on_line=stop, on_start=children.append,
            )
        finally:
            for child in children:
                child.wait(timeout=2)

    assert caught.value.error is failure
    assert any(str(denial) in note for note in failure.__notes__)


@pytest.mark.parametrize("stop", ["timeout", "cancel", "monitor"])
def test_stream_checks_stop_conditions_after_stdout_eof(tmp_path: Path, stop: str) -> None:
    lines: list[str] = []

    class CancelAfterOutput:
        def is_set(self) -> bool:
            return stop == "cancel" and bool(lines) and time.monotonic() >= stop_at

    def monitor() -> None:
        if stop == "monitor" and lines:
            raise proc.MonitorStop(TransientError("fixture monitor stop"))

    def run() -> proc.StreamResult:
        return proc.run_streaming(
            [sys.executable, "-c", "import os,time; print('partial', flush=True); os.close(1); time.sleep(1.5)"],
            cwd=str(tmp_path), env={}, stdin_text=None, timeout=0.5 if stop == "timeout" else 2,
            cancel=CancelAfterOutput(), on_line=lines.append, monitor=monitor, monitor_every=0.5, poll=0.01,
        )

    stop_at = time.monotonic() + 0.5
    if stop == "monitor":
        with pytest.raises(proc.MonitorStop):
            run()
    else:
        result = run()
        assert (result.timed_out, result.cancelled) == (stop == "timeout", stop == "cancel")
    assert lines == ["partial"]


def test_supervisor_selection_preserves_split_headers_and_directives() -> None:
    steps = ["VERDICT: confirmed\nSCOPE:\n- FR-12", "PHASE COMPLETE: Phase 2\nNO WAIT", "REPLY:\nContinue."]
    reply = Reply("\n".join(steps), "fixture", steps=steps)

    out = parse_supervisor(select_text(reply, ("REPLY:", "PROJECT COMPLETE")), now=FakeClock().now())

    assert (out.verdict, out.scope, out.phase_complete, out.no_wait) == ("confirmed", {"FR-12"}, "Phase 2", True)
    assert out.reply == "Continue."


def test_supervisor_selection_does_not_promote_an_earlier_reply_body() -> None:
    steps = ["REPLY:\nVERDICT: example\nSCOPE: FR-99\nNO WAIT", "SCOPE: none\nREPLY:\nContinue."]
    reply = Reply("\n".join(steps), "fixture", steps=steps)

    out = parse_supervisor(select_text(reply, ("REPLY:", "PROJECT COMPLETE")), now=FakeClock().now())

    assert (out.verdict, out.scope, out.no_wait, out.reply) == (None, set(), False, "Continue.")


def test_supervisor_selection_keeps_the_selected_header_on_conflict() -> None:
    steps = ["**VERDICT:** pending\nSCOPE: FR-12\nWAIT FOR PID 123", "VERDICT: accepted\nSCOPE: none\nNO WAIT\nREPLY:\nContinue."]
    reply = Reply("\n".join(steps), "fixture", steps=steps)

    out = parse_supervisor(select_text(reply, ("REPLY:", "PROJECT COMPLETE")), now=FakeClock().now())

    assert (out.verdict, out.scope, out.wait, out.no_wait) == ("accepted", set(), None, True)


def test_supervisor_selection_does_not_promote_a_body_continuation_to_completion() -> None:
    steps = ["SCOPE: none\nREPLY:\nContinue.", "PROJECT COMPLETE"]
    reply = Reply("\n".join(steps), "fixture", steps=steps)

    out = parse_supervisor(select_text(reply, ("REPLY:", "PROJECT COMPLETE")), now=FakeClock().now())

    assert not out.complete and out.reply == "Continue."


@pytest.fixture
def server(tmp_path: Path) -> opencode.OpencodeServer:
    extra = {"FIXTURE_SETTING": "fixture-value", "ANTHROPIC_API_KEY": "not-a-real-key"}
    return opencode.OpencodeServer(
        binary="fixture", port=12345, repo=tmp_path, serve_log=tmp_path / "new" / "serve.log",
        env=child_env("subscription", extra, engine="opencode"), accept="1.18", extra=extra,
    )


@pytest.mark.parametrize(("failure", "error"), [("timeout", TransientError), ("exit", TransientError), ("identity", Unsupported)])
def test_failed_server_start_cleans_up_only_its_child(
    server: opencode.OpencodeServer, monkeypatch: pytest.MonkeyPatch, failure: str, error: type[Exception],
) -> None:
    child = Mock(spec=subprocess.Popen, pid=123)
    child.poll.return_value = 1 if failure == "exit" else None
    cleanup = Mock()
    sleep = Mock()
    monkeypatch.setattr(opencode, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(opencode.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(opencode, "end_child", cleanup)
    monkeypatch.setattr(server, "is_up", Mock(side_effect=lambda: failure == "identity" and child.poll.called))
    monkeypatch.setattr(server, "health", lambda: {"healthy": True, "version": "2.0.1"})

    with pytest.raises(error) as caught:
        server.ensure()

    cleanup.assert_called_once_with(child, error=caught.value)
    assert not server.env_record.exists()
    if failure == "exit":
        sleep.assert_not_called()


def test_successful_server_start_records_only_effective_override_keys(
    server: opencode.OpencodeServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = Mock(spec=subprocess.Popen, pid=123)
    child.poll.return_value = None
    monkeypatch.setattr(opencode.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(server, "is_up", Mock(side_effect=[False, True]))
    monkeypatch.setattr(server, "health", lambda: {"healthy": True, "version": "1.18.30"})

    assert server.ensure() == child.pid

    text = server.env_record.read_text()
    record = json.loads(text)
    assert record["port"] == server.port
    assert record["keys"] == ["FIXTURE_SETTING"]
    assert record["env"] == server.env_digest()
    assert "fixture-value" not in text and "not-a-real-key" not in text


def test_server_cleanup_failure_preserves_startup_error(
    server: opencode.OpencodeServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = Mock(spec=subprocess.Popen, pid=123)
    child.poll.return_value = 1
    denial = PermissionError(errno.EPERM, "fixture group still running")
    monkeypatch.setattr(proc, "kill_group", Mock(side_effect=denial))
    monkeypatch.setattr(opencode.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(server, "is_up", lambda: False)

    with pytest.raises(TransientError, match="exited 1") as caught:
        server.ensure()

    assert any(str(denial) in note for note in caught.value.__notes__)


def test_failed_server_spawn_closes_log_and_clears_stale_record(
    server: opencode.OpencodeServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    server.env_record.parent.mkdir()
    server.env_record.write_text("{}")
    launch = Mock(side_effect=FileNotFoundError("missing fixture binary"))
    monkeypatch.setattr(server, "is_up", lambda: False)
    monkeypatch.setattr(opencode.subprocess, "Popen", launch)

    with pytest.raises(TransientError):
        server.ensure()

    assert launch.call_args.kwargs["stdout"].closed
    assert not server.env_record.exists()


@pytest.mark.parametrize("path_kind", ["absolute", "parent", "symlink"])
def test_fake_files_reject_paths_outside_repo(tmp_path: Path, path_kind: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    (repo / "link").symlink_to(outside, target_is_directory=True)
    rel = {"absolute": str(outside / "note.txt"), "parent": "../other/note.txt", "symlink": "link/note.txt"}[path_kind]
    backend = FakeBackend(RoleConfig("builder", "fake", "fixture", None, 1), repo=repo, clock=FakeClock(),
                          script=[FakeStep(files={"valid.txt": "fixture", rel: "fixture"})])

    with pytest.raises(ValueError):
        backend.send("go", timeout=1, on_event=lambda _: None, cancel=NeverCancel(), on_session=lambda _: None)

    assert not (outside / "note.txt").exists()
    assert not (repo / "valid.txt").exists()


def test_fake_files_allow_nested_repo_paths(tmp_path: Path) -> None:
    backend = FakeBackend(
        RoleConfig("builder", "fake", "fixture", None, 1), repo=tmp_path, clock=FakeClock(),
        script=[FakeStep(files={"inside/note.txt": "fixture"})],
    )

    backend.send("go", timeout=1, on_event=lambda _: None, cancel=NeverCancel(), on_session=lambda _: None)

    assert (tmp_path / "inside/note.txt").read_text() == "fixture"
