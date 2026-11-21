from __future__ import annotations

import json
from pathlib import Path
from typing import Final

import pytest

from agent_bridge.cli import main
from agent_bridge.clock import FakeClock, iso
from agent_bridge.config import load_config
from agent_bridge.engine import State
from agent_bridge.journal import Journal, read_events
from agent_bridge.report import render_report, review_entries
from agent_bridge.statedir import StateDir
from agent_bridge.tui.model import ProjectWatcher

from harness import BASE_TOML

APPROVALS: Final = (
    "CONTRACT APPROVED (owner)",
    "CONTRACT APPROVED (planner (the owner chose --auto-approve))",
    "CONTRACT RE-APPROVED (owner)",
    "PLAN CHANGE PC-001 APPROVED by the owner",
)
MILESTONES: Final = (
    "PHASE RECORDED AS COMPLETE: Phase 1 (owner, DEC-002)",
    "PHASE COMPLETE: Phase 2 (verified by the supervisor at exchange 1)",
    "PROJECT COMPLETE at exchange 2",
    "BUILDER ROTATED (Phase 2 complete)",
    "PLANNER ROTATED (context reached 600,000 tokens)",
)
TRIPWIRES: Final = (
    "PLANNER TURN CHANGED THE REPO (session p, exchange 2)",
    "SUPERVISOR TURN CHANGED THE REPO (session s, exchange 2)",
    "REPO CHANGED DURING PLANNER TURN (session p, exchange 3)",
    "REPO CHANGED DURING SUPERVISOR TURN (session s, exchange 3)",
    "SUPERVISOR USED WRITE TOOLS (session s, exchange 4)",
)
ALERTS: Final = (
    *TRIPWIRES,
    "DANGER COMMAND (echo CONTRACT APPROVED) at exchange 5",
    "CONTRACT APPROVED BUT HASHES DO NOT MATCH",
    "PLAN CHANGE PC-002 REJECTED by the owner",
    "CONTRACT CHANGED OUTSIDE A TURN",
)


@pytest.fixture(params=[(), ALERTS], ids=["approval-only", "mixed"])
def review_history(
    request: pytest.FixtureRequest, repo: Path, clock: FakeClock,
) -> tuple[StateDir, tuple[str, ...]]:
    (repo / "bridge.toml").write_text(BASE_TOML, encoding="utf-8")
    sd = StateDir(repo)
    sd.ensure()
    State(contract={"approved_at": iso(clock.now()), "by": "owner", "hashes": {}}).save(
        sd.state, root=sd.control,
    )
    journal = Journal(sd, clock, echo=False)
    journal.event("launch")
    alerts: tuple[str, ...] = request.param
    routine = (*APPROVALS, *MILESTONES) if alerts else APPROVALS
    for title in (*routine, *alerts):
        journal.review(title)
    return sd, alerts


def test_report_counts_only_warnings(
    review_history: tuple[StateDir, tuple[str, ...]], clock: FakeClock,
) -> None:
    sd, alerts = review_history
    cfg = load_config(sd.repo / "bridge.toml")

    text = render_report(cfg, sd, State.load(sd.state), now=clock.now(), report_dir=sd.reports)

    assert f"Warnings in review.log since approval: {len(alerts)} (" in text
    warnings = text.split("## 6.", 1)[1]
    assert all(title not in warnings for title in (*APPROVALS, *MILESTONES))
    for title in alerts:
        assert title in warnings
    if alerts:
        assert f"### Tripwire: a read-only role's turn changed the repo or used write tools ({len(TRIPWIRES)})" in warnings


def test_status_lists_only_warnings(
    review_history: tuple[StateDir, tuple[str, ...]], clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sd, alerts = review_history

    assert main(["status", "--repo", str(sd.repo), "--json"]) == 0

    stamp = clock.now().strftime("%Y-%m-%d %H:%M:%S")
    assert json.loads(capsys.readouterr().out)["warnings_since_launch"] == [
        f"{stamp} {title}" for title in alerts
    ]


def test_tui_snapshot_lists_only_warnings(
    review_history: tuple[StateDir, tuple[str, ...]], clock: FakeClock,
) -> None:
    sd, alerts = review_history

    snapshot = ProjectWatcher(sd.repo).refresh()

    stamp = clock.now().strftime("%Y-%m-%d %H:%M:%S")
    assert snapshot.configured and snapshot.error is None
    assert snapshot.warnings == [(stamp, title) for title in alerts]


def test_unfiltered_audit_still_contains_approval(
    review_history: tuple[StateDir, tuple[str, ...]],
) -> None:
    sd, alerts = review_history
    routine = (*APPROVALS, *MILESTONES) if alerts else APPROVALS
    expected = [*routine, *alerts]

    assert [title for _, title in review_entries(sd.review_log, None)] == expected
    assert [event["title"] for event in read_events(sd.events) if event["kind"] == "review"] == expected
