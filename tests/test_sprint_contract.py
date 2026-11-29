from __future__ import annotations

import shlex

import pytest

from agent_bridge import contract, owner, runtime
from agent_bridge.engine import State
from agent_bridge.repo import Snapshot
from agent_bridge.tui.model import ProjectWatcher

from fixtures import PRD, QUESTIONS, change
from harness import DONE, make_engine, ok, review_log
from test_audit import adopt
from test_cli import fakes, run  # noqa: F401 (fixture re-export)
from test_planner import REVIEW, replan




@pytest.mark.parametrize("setting,edit", [("safety.sandbox", "[safety]\nsandbox = 'off'\n"), ("project.verify", "verify = 'fixture-check'\n")])
def test_unapproved_owner_settings_refuse_run_before_preflight(repo, clock, setting, edit) -> None:
    initial = adopt(repo, clock, planner=[], builder=[], supervisor=[])
    initial.kickoff("go")
    restarted = make_engine(repo, clock, engine_cls=type(initial), planner=[], builder=[], supervisor=[], toml=edit)
    fatal, warnings = runtime.preflight(restarted)
    assert len(fatal) == 1 and setting in fatal[0] and not warnings
    assert restarted.run() == 2
    assert not restarted.backends["builder"].sent and not restarted.backends["supervisor"].sent
    assert State.load(initial.sd.state).contract["owner_settings"][setting] == initial.cfg.owner_settings()[setting]


def test_reapprove_requires_explicit_flag_and_reports_builder_drift(repo, clock, fakes, capsys) -> None:
    eng = adopt(repo, clock, planner=[], builder=[], supervisor=[])
    eng.st.contract["drift"] = ["docs/PRD.md"]
    eng.save()
    eng.cfg.project.prd.write_text(PRD + "\nOwner review pending.\n")
    before = eng.sd.state.read_bytes(), eng.cfg.project.decisions.read_bytes()
    assert run("approve", "--repo", str(repo)) == 3
    preview = capsys.readouterr().out
    assert "docs/PRD.md (change observed during a builder turn)" in preview and "--reapprove" in preview
    assert before == (eng.sd.state.read_bytes(), eng.cfg.project.decisions.read_bytes())
    assert run("approve", "--reapprove", "--repo", str(repo)) == 0
    assert not contract.drifted(eng.cfg, State.load(eng.sd.state).contract["hashes"])


@pytest.mark.parametrize("line", ["- Decided by: owner", "- Decided by: **the owner**", "- Status: OWNER APPROVED", "- Status: approved by owner"])
def test_planner_cannot_append_owner_attribution(line) -> None:
    original = "## DEC-001 Existing\n- Decided by: owner\n- Status: OWNER DECISION (agent-bridge approve)\n"
    assert not contract.protected_line_errors("Ledger", original, original + "\n## DEC-002 New\n- Decided by: planner\n- Status: PROPOSED\n", may_change_status=False, append_only=True)
    errors = contract.protected_line_errors("Ledger", original, original + f"\n## DEC-002 New\n{line}\n", may_change_status=False, append_only=True)
    assert any("cannot claim the owner's decision" in e for e in errors)


def test_edit_of_invalid_utf8_prd_becomes_a_named_planner_check(repo, clock) -> None:
    edit = change([("docs/PRD.md", "- No GUI.", "- No GUI or web screens.")])
    eng = adopt(repo, clock, planner=[edit, edit], builder=["one", "two"], supervisor=[replan(), ok("continue"), DONE])
    eng.cfg.project.prd.write_bytes(PRD.encode() + b"\xff")
    eng.kickoff("go")
    assert eng.run() == 0
    assert "docs/PRD.md: cannot read as UTF-8" in eng.backends["planner"].sent[1]
    assert eng.cfg.project.prd.read_bytes().endswith(b"\xff")




def test_decide_auto_approve_stops_after_two_automatic_answers(repo, clock) -> None:
    eng = adopt(repo, clock, planner=[QUESTIONS] * 4, builder=[], supervisor=[])
    eng.decide(repo / "owner.md", text=REVIEW, auto_approve=True)
    assert eng.run() == 3 and eng.st.phase == "INTERVIEW"
    assert len(eng.backends["planner"].sent) == 3
    assert "DECIDE AUTOMATIC INTERVIEW LIMIT" in review_log(repo)
