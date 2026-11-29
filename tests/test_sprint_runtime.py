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


def test_recent_clock_reset_is_not_tomorrow() -> None:
    now = datetime(2026, 11, 29, 21, 42, 5, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert parse_reset("You've hit your session limit · resets 9:40pm (Asia/Calcutta)", now) == now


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
