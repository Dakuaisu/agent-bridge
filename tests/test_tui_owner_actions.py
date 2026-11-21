import re
from pathlib import Path

import pytest
import tui_scenes as scenes

from agent_bridge.engine import State
from agent_bridge.owner import TodoItem
from agent_bridge.tui.app import App
from agent_bridge.tui.canvas import Canvas
from agent_bridge.tui.draw import View, dashboard
from agent_bridge.tui.model import Snapshot, next_step


def snapshot(state: State) -> Snapshot:
    root = Path("/tmp/owner-card-test")
    return Snapshot(folder=root, repo=root, root=root, name="example", configured=True, state=state)


def owner_lines(snap: Snapshot, *, width: int = 120, height: int = 40) -> list[str]:
    canvas = Canvas(height, width)
    dashboard(canvas, snap, View())
    side_x = width - 1 - max(34, width * 34 // 100)
    lines = ["".join(row[side_x:]).rstrip() for row in canvas.chars]
    start = next(i for i, line in enumerate(lines) if " OWNER " in line)
    end = next(i for i in range(start + 1, len(lines)) if " PHASES " in lines[i])
    return lines[start:end]


@pytest.mark.parametrize("count", [1, 3])
def test_owner_card_shows_pending_interview_questions_and_answer_key(count: int) -> None:
    snap = snapshot(State(phase="INTERVIEW", planning={"questions": [{"question": "Q"}] * count}))

    card = "\n".join(owner_lines(snap))

    assert f"{count} planner question" in card
    assert re.search(r"\bi\s+answer\b", card)
    assert "nothing waits for you" not in card
    assert "«i»" in next_step(snap)[0]


def test_owner_card_shows_plan_review_keys() -> None:
    snap = snapshot(State(phase="PLAN_REVIEW"))

    card = "\n".join(owner_lines(snap))

    assert "plan" in card.lower() and "review" in card.lower()
    assert re.search(r"\bv\s+read\b", card) and re.search(r"\ba\s+approve\b", card)
    assert "nothing waits for you" not in card
    assert "«v»" in next_step(snap)[0] and "«a»" in next_step(snap)[0]


@pytest.mark.parametrize(
    ("phase", "last_key", "label"),
    [("INTERVIEW", "d", "decide"), ("PLAN_REVIEW", "o", "to-do")],
)
def test_owner_action_labels_fit_before_the_card_border(phase: str, last_key: str, label: str) -> None:
    snap = snapshot(State(phase=phase, planning={"questions": [{"question": "Q"}]}))

    lines = owner_lines(snap, width=100, height=30)

    action_line = next(line for line in lines if re.search(rf"\b{last_key}\s+{label}\b", line))
    assert action_line.endswith("│")
    assert re.search(rf"\b{last_key}\s+{label}\s+│$", action_line)


def test_owner_card_shows_paused_planning_as_answerable() -> None:
    snap = snapshot(State(phase="PAUSED", pause={"resume": "PLANNING", "detail": "checks failed"}))

    card = "\n".join(owner_lines(snap))

    assert re.search(r"\bi\s+answer\b", card)
    assert "nothing waits for you" not in card
    assert "«i»" in next_step(snap)[0]


def test_owner_card_counts_questions_when_an_interview_is_paused() -> None:
    snap = snapshot(State(phase="PAUSED", pause={"resume": "INTERVIEW"}, planning={"questions": [{"question": "Q"}] * 2}))

    card = "\n".join(owner_lines(snap))

    assert "2 planner questions" in card
    assert re.search(r"\bi\s+answer\b", card)


def test_paused_drafting_does_not_count_old_interview_questions() -> None:
    snap = snapshot(State(phase="PAUSED", pause={"resume": "PLANNING"}, planning={"questions": [{"question": "old"}]}))

    card = "\n".join(owner_lines(snap))

    assert "planner question" not in card
    assert re.search(r"\bi\s+answer\b", card)


def test_approved_paused_planning_is_not_an_interview() -> None:
    snap = snapshot(State(phase="PAUSED", pause={"resume": "INTERVIEW"}, planning={"stage": "approved", "questions": [{"question": "old"}]}))

    card = "\n".join(owner_lines(snap))

    assert "nothing waits for you" in card
    assert "«i»" not in next_step(snap)[0]


def test_interview_dashboard_counts_questions_loaded_from_project_files(tmp_path: Path) -> None:
    app = App(scenes.interview(tmp_path), splash=False)
    app.tick()

    screen = "\n".join(app.render(40, 120).text())

    assert "4 planner questions" in screen
    app.key("i")
    assert "THE PLANNER ASKS" in "\n".join(app.render(40, 120).text())


@pytest.mark.parametrize(("key", "title"), [("v", "THE PLAN"), ("a", "APPROVE THE PLAN")])
def test_plan_review_dashboard_keys_open_their_screens(tmp_path: Path, key: str, title: str) -> None:
    app = App(scenes.plan_review(tmp_path), splash=False)
    app.tick()

    app.key(key)

    assert title in "\n".join(app.render(40, 120).text())


def test_owner_card_is_empty_when_only_stale_questions_remain() -> None:
    snap = snapshot(State(phase="IDLE", contract={"hashes": {}}, planning={"questions": [{"question": "old"}]}))

    card = "\n".join(owner_lines(snap))

    assert "nothing waits for you" in card
    assert "planner question" not in card


def test_owner_card_marks_overflow_when_the_terminal_is_short() -> None:
    snap = snapshot(State(phase="INTERVIEW", planning={"questions": [{"question": "Q"}]}, review={"decisions": ["one"]}))
    snap.changes = [{"status": "awaiting", "id": "PC-001"}]
    snap.todo = {
        "decisions": [TodoItem("decision", "DEC-001", "Review this")],
        "blocked": [TodoItem("blocked", "OPEN-001", "Owner needed")],
    }
    snap.drift = ["PRD.md"]

    card = "\n".join(owner_lines(snap, width=100, height=14))

    assert "3 more" in card
    assert re.search(r"\bi\s+answer\b", card)


@pytest.mark.parametrize("phase", ["INTERVIEW", "PLAN_REVIEW"])
@pytest.mark.parametrize("width", [100, 140])
def test_owner_card_keeps_existing_items_visible_during_planning(phase: str, width: int) -> None:
    snap = snapshot(State(phase=phase, planning={"questions": [{"question": "Q"}]}, review={"decisions": ["one"]}))
    snap.changes = [{"status": "awaiting", "id": "PC-001"}]
    snap.todo = {
        "decisions": [TodoItem("decision", "DEC-001", "Review this")],
        "blocked": [TodoItem("blocked", "OPEN-001", "Owner needed")],
    }
    snap.drift = ["PRD.md"]

    card = "\n".join(owner_lines(snap, width=width, height=30))

    assert "PC-001" in card
    assert "builder question" in card
    assert "decision" in card
    assert "OWNER-BLOCKED" in card
    assert "contract changed" in card
    assert re.search(r"\bo\s+to-do\b", card)
    assert re.search(r"\ba\s+approve\b", card)
    if phase == "INTERVIEW":
        assert re.search(r"\bi\s+answer\b", card)
    else:
        assert re.search(r"\bv\s+read\b", card) and re.search(r"\ba\s+approve\b", card)
