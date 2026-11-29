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


def test_decide_settles_only_addressed_autonomous_decisions(repo, clock) -> None:
    edit = change([("docs/OPEN.md", "The owner supplies it.", "Use the sample.")], kickoff="Apply the sample.")
    eng = adopt(repo, clock, planner=[edit], builder=["applied"], supervisor=[DONE])
    ledger = eng.cfg.project.decisions
    for title in ("Fixture A", "Fixture B", "Fixture C"):
        contract.append_decision(ledger, title=title, decided_by="planner", status=contract.AUTONOMOUS, body="Fixture only.")
    first, second, third = [item.ident for item in owner.ledger_items(ledger) if item.kind == "decision"][-3:]
    doc = f"## D1 Accept the first ({first})\nDecision: accept as is\n\n## D2 Review later ({second})\nDecision: defer\n\n## Done when\n- [ ] D1 applied"
    eng.decide(repo / "owner.md", text=doc)
    assert eng.run() == 0
    items = [item.ident for item in owner.ledger_items(ledger)]
    assert first not in items and second in items and third in items
    assert "RESOLVED (owner decision DEC-" in ledger.read_text()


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


def test_run_pauses_after_repeated_refusal_to_replan_paused_phase(repo, clock) -> None:
    eng = adopt(repo, clock, planner=[], builder=["stable"], supervisor=[replan()] * 4)
    eng.st.blocked["phases"]["phase 1"] = "needs owner"
    eng.kickoff("go")
    assert eng.run() == 3 and eng.st.pause["reason"] == "re-plan refused"
    assert len(eng.backends["supervisor"].sent) == 3 and not eng.backends["planner"].sent


def test_decide_auto_approve_stops_after_two_automatic_answers(repo, clock) -> None:
    eng = adopt(repo, clock, planner=[QUESTIONS] * 4, builder=[], supervisor=[])
    eng.decide(repo / "owner.md", text=REVIEW, auto_approve=True)
    assert eng.run() == 3 and eng.st.phase == "INTERVIEW"
    assert len(eng.backends["planner"].sent) == 3
    assert "DECIDE AUTOMATIC INTERVIEW LIMIT" in review_log(repo)


@pytest.mark.parametrize("committed", [False, True])
def test_builder_contract_audit_compares_and_saves_pre_turn_bytes(repo, clock, committed) -> None:
    eng = adopt(repo, clock, builder=[], supervisor=[])
    path = eng.cfg.project.prd
    original = (PRD + "\nOwner's working-tree note.\n").replace("\n", "\r\n").encode()
    path.write_bytes(original)
    eng.before_builder_turn()
    path.write_text(PRD.replace("- No GUI.", "- No GUI or web screens."))
    notes = eng.after_builder_audit(Snapshot("before"), Snapshot("after" if committed else "before"))
    assert len(notes) == 1 and "+- No GUI or web screens." in notes[0]
    assert "-Owner's working-tree note." in notes[0]
    backup_line = next(line for line in notes[0].splitlines() if line.startswith("`cp "))
    _, backup, dest = shlex.split(backup_line.strip("`"))
    copy = next(p for p in (eng.sd.control / "contract-before").iterdir() if str(p) == backup)
    assert copy.read_bytes() == original and dest == str(path)
    assert "Pre-turn restore" in review_log(repo)


def test_missing_proposal_display_keeps_id_and_owner_can_reject(repo, clock) -> None:
    proposed = change([("docs/PRD.md", "- No GUI.", "- No GUI, no web UI.")], material="yes", title="Fixture proposal")
    # The display copy is absent in this fixture; the protected proposal and blocks are retained.
    eng = adopt(repo, clock, planner=[proposed] * 3, builder=["one", "two", "three", "four"],
                supervisor=[replan(), ok("1", scope="none"), replan(), ok("2", scope="none"), replan(), ok("3", scope="none")])
    eng.kickoff("go")
    assert eng.run(exchanges=2) == 0
    (eng.sd.plan / "changes" / "PC-001.json").unlink()
    assert eng.run(exchanges=1) == 0
    assert [c["id"] for c in eng.waiting_changes()] == ["PC-001", "PC-002", "PC-003"]
    assert [c["id"] for c in ProjectWatcher(repo).refresh().waiting_changes] == ["PC-001", "PC-002", "PC-003"]
    assert eng.approve_changes(["PC-001"], reject=True, reason="fixture declined") == ["PC-001: rejected"]
    assert [c["id"] for c in eng.waiting_changes()] == ["PC-002", "PC-003"]
