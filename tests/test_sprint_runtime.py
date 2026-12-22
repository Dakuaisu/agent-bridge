from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from agent_bridge import cli, runtime, sandbox, waits
from agent_bridge.backends.base import Cancelled, QuestionAsked, ToolCall
from agent_bridge.backends.fake import FakeStep
from agent_bridge.engine import State
from agent_bridge.limits import parse_reset
from agent_bridge.repo import Repo
from agent_bridge.statedir import atomic_write_json
from agent_bridge.waits import ActiveWait, WaitSpec, begin_wait, check_wait, parse_wait_line

from harness import DONE, make_engine, ok, review_log
from test_audit import adopt
from test_limits import needs_tz


def test_heredoc_notes_do_not_pause_an_exchange(repo, clock) -> None:
    tool = ToolCall("bash", command="cat > notes.md <<'EOF'\nExample: use this command\nmkdir ~/example\nEOF")
    eng = make_engine(repo, clock, builder=[FakeStep(text="notes written", tool_calls=[tool])], supervisor=[DONE])
    eng.kickoff("go")
    assert eng.run() == 0 and eng.st.phase == "COMPLETE"
    assert "OUTSIDE THE REPO" not in review_log(repo)


@pytest.mark.parametrize("failure,notice", [(Cancelled(), "The owner stopped the bridge"), (QuestionAsked(["example?"]), "called an interactive question tool")])
def test_retried_supervisor_review_keeps_audit_notes_once(repo, clock, failure, notice) -> None:
    builder = FakeStep(text="report", tool_calls=[ToolCall("Write", "ignored")])
    eng = make_engine(repo, clock, builder=[builder], supervisor=[failure, failure, DONE])
    eng.kickoff("go")
    assert eng.run() == 0
    resend = eng.backends["supervisor"].sent[-1]
    assert resend.count("The builder used file-writing tools") == 1
    assert resend.count(notice) == 1


@pytest.mark.parametrize("filename", ["result - final.csv", "result, final.csv", "result; final.csv", "result (final)"])
def test_builder_wait_keeps_its_structured_path_after_review(repo, clock, filename) -> None:
    eng = make_engine(repo, clock, builder=[f'WAIT FOR FILE "{filename}" MAX 3m'], supervisor=[ok("continue on arrival")])
    eng.kickoff("go")
    eng.step()
    eng.step()
    assert ActiveWait.from_json(State.load(eng.sd.state).wait["active"]).spec == WaitSpec("file", filename, 180)


@pytest.mark.parametrize("bad", [b"{", b"[]", b"\xff"])
def test_unreadable_inbox_item_is_kept_and_later_say_runs(repo, clock, bad) -> None:
    eng = make_engine(repo, clock, builder=["report"], supervisor=[DONE])
    item = eng.sd.inbox / "00-say.json"
    item.write_bytes(bad)
    eng.sd.inbox_put("say", {"text": "use sample data"}, "2026-11-29T18:00:00+00:00")
    assert eng.run() == 0
    assert "use sample data" in eng.backends["builder"].sent[0]
    failed = eng.sd.inbox / "failed"
    assert (failed / item.name).read_bytes() == bad
    assert (failed / "00-say.error.txt").read_text().strip()
    assert "OWNER INPUT SET ASIDE (00-say.json)" in review_log(repo)


@pytest.mark.parametrize("escalate", [False, True])
def test_terminal_supervisor_directives_preserve_phase_boundary(repo, clock, escalate) -> None:
    result = "VERDICT: verified\nSCOPE: none\nPHASE COMPLETE: Phase 1\n"
    if escalate:
        result += "ESCALATE: owner check needed\nWAIT FOR FILE notes.md\nROTATE BUILDER\n"
    else:
        result = "PROJECT COMPLETE\n" + result
    eng = adopt(repo, clock, builder=["report"], supervisor=[result + "REPLY:\nContinue."], toml="mode = 'escalate'\n")
    eng.kickoff("go")
    assert eng.run() == (3 if escalate else 0)
    st = State.load(eng.sd.state)
    assert st.phase == ("PAUSED" if escalate else "COMPLETE")
    assert st.phases_done[0]["phase"] == "Phase 1" and st.phases_done[0]["dec"].startswith("DEC-")
    assert "Phase 1 complete" in (repo / "docs/DECISIONS.md").read_text()
    assert "PHASE COMPLETE: Phase 1" in review_log(repo)
    if escalate:
        assert st.rotate["builder"] == "ROTATE BUILDER from the supervisor"
        assert st.wait is None and "WAIT IGNORED AT ESCALATION" in review_log(repo)


def test_builder_turn_reports_lost_audit_files(repo, clock, monkeypatch) -> None:
    eng = make_engine(repo, clock, builder=["report"], supervisor=[DONE])
    readings = iter([{"review.log": (1, 1, 10), "loop.log": (1, 2, 20), "events.jsonl": (1, 3, 30)},
                     {"loop.log": (1, 2, 15), "events.jsonl": (1, 3, 45)}])
    monkeypatch.setattr(eng, "_audit_file_stats", lambda: next(readings))
    eng.kickoff("go")
    assert eng.run() == 0
    log = review_log(repo)
    assert "AUDIT FILES REMOVED, REPLACED OR TRUNCATED" in log and "review.log, loop.log" in log


def test_sandbox_preflight_names_git_metadata_outside_its_roots(repo, clock, monkeypatch) -> None:
    cfg = "[safety]\nsandbox = 'on'\n"
    eng = make_engine(repo, clock, builder=[], supervisor=[], planner=[], toml=cfg)
    git_dirs = eng.repo.out("rev-parse", "--git-dir", "--git-common-dir").splitlines()
    assert not sandbox.excluded_git_dirs(repo, git_dirs)
    monkeypatch.setattr(runtime, "version_warning", lambda *args: None)
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setattr(sandbox, "writable_roots", lambda *_: [str(repo)])
    external = repo.parent / "metadata"
    monkeypatch.setattr(eng.repo, "out", lambda *args: f"{external}/worktrees/linked\n{external}\n")
    fatal, warnings = runtime.preflight(eng, roles=("builder",))
    assert not fatal
    assert any(str(external) in w and "safety.sandbox_writable" in w for w in warnings)
    assert str(external) not in sandbox.profile(repo)


@needs_tz
def test_recent_clock_reset_is_not_tomorrow() -> None:
    now = datetime(2026, 11, 29, 21, 42, 5, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert parse_reset("You've hit your session limit · resets 9:40pm (Asia/Calcutta)", now) == now


@pytest.mark.parametrize("prefix", ["~", "$HOME", "${HOME}"])
def test_file_wait_expands_home(tmp_path, monkeypatch, prefix) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "ready").touch()
    now = datetime.now(timezone.utc)
    wait = begin_wait(WaitSpec("file", f"{prefix}/ready"), now=now, source="builder", wait_max=60)
    assert check_wait(wait, now=now, repo=tmp_path / "repo").met


@needs_tz
def test_offset_free_wait_uses_offset_at_target(monkeypatch) -> None:
    zone = ZoneInfo("America/New_York")
    before = datetime(2026, 3, 7, 18, 0, tzinfo=zone)
    assert parse_wait_line("WAIT UNTIL 2026-03-08T12:00:00", now=before).target == "2026-03-08T12:00:00-04:00"
    # On platforms with tzset, exercise the same system-local conversion used by the real engine.
    import time

    if hasattr(time, "tzset"):
        try:
            with monkeypatch.context() as patch:
                patch.setenv("TZ", "America/New_York")
                time.tzset()
                assert parse_wait_line("WAIT UNTIL 2026-03-08T12:00:00", now=before, system_local=True).target == "2026-03-08T12:00:00-04:00"
        finally:
            time.tzset()


def test_unavailable_pid_probe_does_not_report_exit_or_resend(repo, clock, monkeypatch) -> None:
    monkeypatch.setattr(waits, "PROC", repo / "no-proc")
    monkeypatch.setattr(waits.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("ps", 10)))
    now = clock.now()
    active = begin_wait(WaitSpec("pid", "123"), now=now, source="builder", wait_max=60, pid_start=lambda _: "old")
    assert not check_wait(active, now=now, repo=repo).done
    assert check_wait(active, now=now, repo=repo, pid_start=lambda _: "new").met
    eng = make_engine(repo, clock, builder=[], supervisor=[], pid_start=waits.pid_start_time)
    atomic_write_json(eng.sd.agent_pid, {"pid": 123, "start": "old"})
    eng.kickoff("go")
    assert eng.run() == 3 and eng.st.pause["reason"] == "leftover agent"
    assert eng.sd.agent_pid.exists() and not eng.backends["builder"].sent


@pytest.mark.parametrize("during_start", [False, True])
def test_stop_observed_since_project_lock_acquisition(repo, clock, monkeypatch, during_start) -> None:
    eng = adopt(repo, clock, builder=["report"], supervisor=[DONE], planner=[])
    eng.kickoff("go")
    eng.pause("owner pause", "fixture pause")
    eng.sd.request_stop()
    os.utime(eng.sd.stop_file, ns=(1, 1))

    def preflight(_):
        if during_start:
            eng.sd.request_stop(now=True)
        return [], []

    monkeypatch.setattr(runtime, "preflight", preflight)
    monkeypatch.setattr(runtime, "start_caffeinate", lambda *_: None)
    with runtime.acquire_project_lock(eng.sd, ["run"]):
        assert cli.start(eng, ["run"], eng.run) == 0
    assert eng.st.phase == ("PAUSED" if during_start else "COMPLETE")
    assert len(eng.backends["builder"].sent) == (0 if during_start else 1)


def test_completion_report_failure_keeps_project_complete(repo, clock) -> None:
    def report(_):
        raise OSError("fixture report unavailable")

    eng = make_engine(repo, clock, builder=["report"], supervisor=[DONE], on_complete=report)
    eng.kickoff("go")
    assert eng.run() == 0 and State.load(eng.sd.state).phase == "COMPLETE"
    assert "PROJECT COMPLETE REPORT FAILED" in review_log(repo) and "agent-bridge report" in review_log(repo)


def test_repo_reads_pass_git_helper_disabling_options(tmp_path, monkeypatch) -> None:
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="" if kwargs.get("encoding") else b"")

    monkeypatch.setattr(subprocess, "run", run)
    repo = Repo(tmp_path)
    repo.status()
    repo.out("diff", "--stat", "HEAD")
    assert all("core.fsmonitor=false" in cmd and "core.hooksPath=/dev/null" in cmd for cmd in calls)
    assert {"--no-ext-diff", "--no-textconv"} <= set(calls[1])
