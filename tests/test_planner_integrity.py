from __future__ import annotations

from pathlib import Path

import pytest

from agent_bridge import contract
from agent_bridge.clock import FakeClock
from fixtures import change
from harness import DONE, ok
from test_planner import adopt, replan


def waiting_proposal(repo: Path, clock: FakeClock):
    edit = change([("docs/PRD.md", "- tests for R-2 pass", "- tests for R-2 pass\n- JSON output")], material="yes")
    eng = adopt(repo, clock, planner=[edit], builder=["x", "y"], supervisor=[replan(), ok("go", scope="none"), DONE])
    eng.kickoff("go")
    eng.run()
    return eng


@pytest.mark.parametrize("invalid", [None, "{", "null", "{}", '{"record": {}}'])
@pytest.mark.parametrize("reject", [False, True])
def test_settlement_requires_valid_protected_record(repo: Path, clock: FakeClock, invalid: str | None, reject: bool) -> None:
    eng = waiting_proposal(repo, clock)
    path = eng.sd.trusted_changes / "PC-001.json"
    if invalid is None:
        path.unlink()
    else:
        path.write_text(invalid)
    before = (repo / "docs/PRD.md").read_text()
    eng.approve_changes(["PC-001"], reject=reject)
    assert (repo / "docs/PRD.md").read_text() == before
    assert eng.waiting_changes()[0]["status"] == "awaiting"
    assert "PC-001" in eng.st.blocked["changes"]


def test_approval_refuses_contract_file_changed_since_proposal(repo: Path, clock: FakeClock) -> None:
    eng = waiting_proposal(repo, clock)
    path = repo / "docs/PRD.md"
    path.write_text(path.read_text() + "\nUnreviewed change.\n")
    before = path.read_text()
    eng.approve_changes(["PC-001"])
    assert path.read_text() == before
    assert eng.waiting_changes()[0]["status"] == "awaiting"


def test_approval_updates_clean_edited_contract_hash(repo: Path, clock: FakeClock) -> None:
    eng = waiting_proposal(repo, clock)
    before = dict(eng.st.contract["hashes"])
    eng.approve_changes(["PC-001"])
    assert eng.st.contract["hashes"]["docs/PRD.md"] == contract.sha256_file(repo / "docs/PRD.md")
    assert eng.st.contract["hashes"]["CLAUDE.md"] == before["CLAUDE.md"]
    assert contract.drifted(eng.cfg, eng.st.contract["hashes"]) == []


@pytest.mark.parametrize("missing", [False, True])
def test_approval_refuses_altered_or_missing_display_diff(repo: Path, clock: FakeClock, missing: bool) -> None:
    eng = waiting_proposal(repo, clock)
    diff = repo / ".bridge/plan/changes/PC-001.diff"
    if missing:
        diff.unlink()
    else:
        diff.write_text("changed")
    before = (repo / "docs/PRD.md").read_text()
    eng.approve_changes(["PC-001"])
    assert (repo / "docs/PRD.md").read_text() == before
    assert eng.waiting_changes()[0]["status"] == "awaiting"


@pytest.mark.parametrize("mode", ["automatic", "owner", "manual"])
def test_change_does_not_approve_existing_same_file_or_other_file_drift(repo: Path, clock: FakeClock, mode: str) -> None:
    edit = change([("docs/PRD.md", "- tests for R-2 pass", "- tests for R-2 pass\n- JSON output")], material="yes")
    eng = adopt(repo, clock, planner=[edit], builder=["x", "y"], supervisor=[replan(), ok("go", scope="none"), DONE])
    original = dict(eng.st.contract["hashes"])
    prd, rules = repo / "docs/PRD.md", repo / "CLAUDE.md"
    prd.write_text(prd.read_text() + "\nUnreviewed drift.\n")
    rules.write_text(rules.read_text() + "\nOther drift.\n")
    if mode == "owner":
        from agent_bridge.protocol import parse_planner

        out = parse_planner(edit + "\nKICKOFF:\nContinue work.\n")
        eng.st.replan = {"source": "owner", "doc": "decisions.md", "doc_text": "## D1\nContinue work."}
        eng._record_change(out, contract.apply_edits_in_memory(eng.cfg, out.edits, eng.cfg.planning_docs()),
                           contract.assess(eng.cfg, out.edits, out.material))
    else:
        eng.st.contract["auto_approve"] = mode == "automatic"
        eng.kickoff("go")
        eng.run()
        if mode == "manual":
            eng.approve_changes(["PC-001"])
    assert "JSON output" in prd.read_text()
    assert eng.st.contract["hashes"]["docs/PRD.md"] == original["docs/PRD.md"]
    assert eng.st.contract["hashes"]["CLAUDE.md"] == original["CLAUDE.md"]
    assert set(contract.drifted(eng.cfg, eng.st.contract["hashes"])) == {"docs/PRD.md", "CLAUDE.md"}
