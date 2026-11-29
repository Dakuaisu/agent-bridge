from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge import cli, contract, runtime
from agent_bridge.backends.base import TransientError
from agent_bridge.config import ConfigError, load_config
from agent_bridge.engine import State, StateError
from agent_bridge.live import render_event
from agent_bridge.planner import ContractEngine, PlanError, load_questions
from agent_bridge.protocol import Edit, parse_planner
from agent_bridge.repo import Repo
from agent_bridge.report import render_report
from agent_bridge.statedir import StateDir, atomic_write_json
from agent_bridge.tui.model import ProjectWatcher, stream_line

from fixtures import PRD, QUESTIONS, change, plan_text
from harness import DONE, make_engine, ok, review_log
from test_audit import adopt
from test_cli import fakes, run  # noqa: F401 (fixture re-export)
from test_planner import REVIEW, replan
from test_tui import app_for


def test_initial_plan_gate_rejects_queued_decide_and_kickoff(repo, clock, fakes) -> None:
    eng = make_engine(repo, clock, engine_cls=ContractEngine, builder=[], supervisor=[], planner=[QUESTIONS])
    eng.plan_new("original project idea", auto_approve=False)
    eng.sd.inbox_put("decide", {"doc": str(repo / "owner.md"), "text": REVIEW}, "fixture")
    assert eng.run() == 3 and eng.st.phase == "INTERVIEW"
    assert eng.st.replan is None and not eng.backends["builder"].sent
    assert "OWNER INPUT SET ASIDE (decide)" in review_log(repo)
    before = eng.sd.state.read_bytes()
    assert run("run", "--kickoff", "not yet", "--repo", str(repo)) == 2
    assert eng.sd.state.read_bytes() == before
    fakes.scripts["planner"] = [plan_text()]
    assert run("say", "use your recommendations", "--repo", str(repo)) == 3
    assert State.load(eng.sd.state).phase == "PLAN_REVIEW"


def test_answer_to_bounded_decide_keeps_its_allowance(repo, clock, fakes) -> None:
    eng = adopt(repo, clock, builder=[], supervisor=[], planner=[])
    doc = repo / "notes.md"
    doc.write_text(REVIEW)
    fakes.scripts["planner"] = [QUESTIONS, change([("docs/OPEN.md", "The owner supplies it.", "Use the sample.")], kickoff="Work on sample.")]
    fakes.scripts["builder"] = ["first", "second"]
    fakes.scripts["supervisor"] = [ok("continue"), DONE]
    assert run("decide", str(doc), "--loop", "1", "--repo", str(repo)) == 3
    assert State.load(eng.sd.state).planning["resume_exchanges"] == 1
    assert run("say", "use the sample", "--repo", str(repo)) == 0
    st = State.load(eng.sd.state)
    assert st.exchange == 1 and st.phase == "SUPERVISOR_TURN"
    assert len(fakes.backends["supervisor"].sent) == 1


def test_later_decisions_document_is_visibly_refused_while_first_waits(repo, clock) -> None:
    eng = adopt(repo, clock, planner=[QUESTIONS], builder=[], supervisor=[])
    for name in ("a", "b"):
        eng.sd.inbox_put("decide", {"doc": str(repo / f"{name}.md"), "text": REVIEW + name}, name)
    assert eng.run() == 3 and eng.st.phase == "INTERVIEW"
    assert eng.st.replan["doc"] == "a.md"
    assert len(list((eng.sd.inbox / "delivered").glob("*.json"))) == 1
    refused = list((eng.sd.inbox / "failed").glob("*.error.txt"))
    assert len(refused) == 1 and "a.md are still pending" in refused[0].read_text()
    with pytest.raises(PlanError, match="still pending"):
        eng.decide(repo / "c.md", text=REVIEW)




def test_new_saves_idea_before_failed_preflight_and_resumes(tmp_path, fakes, monkeypatch) -> None:
    repo = tmp_path / "project"
    original = runtime.preflight
    monkeypatch.setattr(runtime, "preflight", lambda *a: (["fixture unavailable"], []))
    assert run("new", "recoverable idea", "--repo", str(repo)) == 2
    sd = StateDir(repo)
    assert State.load(sd.state).planning["idea"] == "recoverable idea"
    monkeypatch.setattr(runtime, "preflight", original)
    fakes.scripts["planner"] = [QUESTIONS]
    assert run("run", "--repo", str(repo)) == 3
    assert "recoverable idea" in fakes.backends["planner"].sent[0]


@pytest.mark.parametrize("paused", [False, True])
def test_initial_planner_backoff_is_resumable(repo, clock, paused) -> None:
    eng = make_engine(repo, clock, engine_cls=ContractEngine, builder=[], supervisor=[], planner=[TransientError("fixture outage")])
    eng.plan_new("original idea", auto_approve=False)
    eng.step()
    assert eng.st.phase == "SLEEPING"
    if paused:
        eng.pause("stop", "fixture stop")
    assert app_for(repo).why_run() is None
    again = make_engine(repo, clock, engine_cls=ContractEngine, builder=[], supervisor=[], planner=[QUESTIONS])
    assert again.run() == 3 and again.st.phase == "INTERVIEW"
    assert "original idea" in again.backends["planner"].sent[0] and sum(clock.slept) >= 60
    assert not again.backends["builder"].sent



def test_current_interview_questions_win_over_stale_display_files(repo) -> None:
    (repo / "bridge.toml").write_text("version = 1\n")
    sd = StateDir(repo)
    sd.ensure()
    (sd.plan / "questions-9.md").write_text("batch nine")
    (sd.plan / "questions-10.md").write_text("batch ten")
    assert load_questions(sd.plan) == "batch ten"
    State(phase="INTERVIEW", planning={"questions": [{"number": 1, "text": "current batch"}]}).save(sd.state)
    assert "current batch" in ProjectWatcher(repo).refresh().questions


@pytest.mark.parametrize("cap", ["nan", "+inf", "-inf"])
def test_cost_cap_requires_finite_value(tmp_path, cap) -> None:
    cfg = tmp_path / "bridge.toml"
    cfg.write_text(f"version = 1\n[budget]\nmax_cost_usd = {cap}\n")
    with pytest.raises(ConfigError, match="budget.max_cost_usd"):
        load_config(cfg)


@pytest.mark.parametrize("raw", [b"[]", b"null", b'{"schema":9}', b'{"schema":1,"future":{}}'])
def test_bad_protected_state_is_visible_and_not_overwritten(repo, fakes, raw) -> None:
    (repo / "bridge.toml").write_text("version = 1\n")
    sd = StateDir(repo)
    sd.state.write_bytes(raw)
    with pytest.raises(StateError, match="protected state"):
        State.load(sd.state)
    assert run("pin", "--new-builder", "--repo", str(repo)) == 2
    assert "protected state" in ProjectWatcher(repo).refresh().error
    assert sd.state.read_bytes() == raw
def test_snapshot_preserves_distinct_non_utf8_path_identities(tmp_path, monkeypatch) -> None:
    repo = Repo(tmp_path)
    monkeypatch.setattr(repo, "raw", lambda *args: b"?? caf\xe9.txt\0?? caf\xe8.txt\0" if args[0] == "status" else b"")
    stats = {b"caf\xe9.txt": 3, b"caf\xe8.txt": 3}
    monkeypatch.setattr(repo, "out", lambda *args: "")
    monkeypatch.setattr(repo, "head", lambda: None)
    lstat = os.lstat

    def fake_stat(path, *a, **kw):
        if isinstance(path, bytes) and os.path.basename(path) in stats:
            return SimpleNamespace(st_size=stats[os.path.basename(path)], st_mtime_ns=1, st_ctime_ns=1)
        return lstat(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", fake_stat)
    before = repo.snapshot()
    assert len(before.status) == 2
    for suffix, size in ((b"\xe9", 4), (b"\xe8", 5)):
        stats[b"caf" + suffix + b".txt"] = size
        after = repo.snapshot()
        assert before.fingerprint() != after.fingerprint()
        assert repo.changed_paths(before, after) == [f"caf\\x{suffix.hex()}.txt"]
        before = after
