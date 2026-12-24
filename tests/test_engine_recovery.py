from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from agent_bridge.backends.base import TransientError
from agent_bridge.clock import FakeClock, iso
from agent_bridge.engine import EXIT_OK, EXIT_PAUSED, State
from agent_bridge.statedir import InboxItem

from harness import DONE, events, make_engine


def test_a_kickoff_ends_a_sleep(repo: Path, clock: FakeClock) -> None:
    eng = make_engine(repo, clock, builder=[TransientError("retry")], supervisor=[], toml="[budget]\nmax_wall_time = '7s'\n")
    eng.kickoff("go")
    assert eng.run() == EXIT_PAUSED
    assert State.load(eng.sd.state).sleep is not None

    eng.kickoff("now")

    saved = State.load(eng.sd.state)
    assert (saved.phase, saved.sleep) == ("BUILDER_TURN", None)


@pytest.mark.parametrize("phase", ["WAITING", "SLEEPING"])
def test_wall_budget_pauses_and_preserves_an_active_delay(repo: Path, clock: FakeClock, phase: str) -> None:
    if phase == "WAITING":
        builder = ["started"]
        supervisor = ["VERDICT: wait\nSCOPE: none\nWAIT FOR FILE missing MAX 60s\nREPLY:\nCheck the file."]
    else:
        builder = [TransientError("retry")]
        supervisor = []
    eng = make_engine(repo, clock, builder=builder, supervisor=supervisor, toml="[budget]\nmax_wall_time = '7s'\n")
    eng.kickoff("go")
    start = clock.now()

    assert eng.run() == EXIT_PAUSED

    assert clock.now() - start == timedelta(seconds=7)
    saved = State.load(eng.sd.state)
    assert saved.pause["reason"] == "budget"
    assert saved.pause["resume"] == phase
    if phase == "WAITING":
        assert saved.wait["active"]["deadline"] == iso(start + timedelta(seconds=60))
        assert saved.wait["pending"] is not None
        assert not events(repo, "wait_end")
    else:
        assert saved.sleep["until"] == iso(start + timedelta(seconds=60))
        assert saved.pending is not None
        assert not events(repo, "sleep_end")

    clock.advance(50)
    restarted = make_engine(repo, clock, builder=["done"], supervisor=[DONE])
    assert restarted.run() == EXIT_OK
    assert clock.now() - start == timedelta(seconds=60)
    assert State.load(eng.sd.state).phase == "COMPLETE"


def test_inbox_recovers_after_state_save_before_ack(repo: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = make_engine(repo, clock, builder=[], supervisor=[])
    stamp = iso(clock.now())
    payload = {"text": "owner input", "to": "both"}
    first = eng.sd.inbox_put("say", payload, stamp)

    def fail_ack(item: InboxItem) -> None:
        raise OSError("injected ack failure")

    with monkeypatch.context() as patch:
        patch.setattr(eng.sd, "inbox_ack", fail_ack)
        with pytest.raises(OSError, match="injected ack failure"):
            eng.take_inbox()
    assert first.exists()
    assert State.load(eng.sd.state).phase == "BUILDER_TURN"

    second = eng.sd.inbox_put("say", payload, stamp)
    assert second != first
    restarted = make_engine(repo, clock, builder=[], supervisor=[])
    restarted.take_inbox()

    assert not restarted.sd.inbox_peek()
    assert [item["text"] for item in State.load(restarted.sd.state).owner_queue] == ["owner input"] * 2
    assert len(events(repo, "owner_message")) == 2


def test_inbox_accepts_a_new_file_with_a_reused_name(repo: Path, clock: FakeClock) -> None:
    eng = make_engine(repo, clock, builder=[], supervisor=[])
    stamp = iso(clock.now())
    payload = {"text": "owner input", "to": "both"}
    first = eng.sd.inbox_put("say", payload, stamp)
    eng.take_inbox()
    second = eng.sd.inbox_put("say", payload, stamp)
    assert second == first

    restarted = make_engine(repo, clock, builder=[], supervisor=[])
    restarted.take_inbox()

    assert [item["text"] for item in State.load(restarted.sd.state).owner_queue] == ["owner input"] * 2


def test_inbox_keeps_a_message_when_its_state_cannot_be_saved(repo: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = make_engine(repo, clock, builder=[], supervisor=[])
    queued = eng.sd.inbox_put("say", {"text": "owner input"}, iso(clock.now()))

    def fail_save() -> None:
        raise OSError("injected state write failure")

    monkeypatch.setattr(eng, "save", fail_save)
    with pytest.raises(OSError, match="injected state write failure"):
        eng.take_inbox()

    assert queued.exists()
    restarted = make_engine(repo, clock, builder=[], supervisor=[])
    assert restarted.take_inbox()
    assert [item["text"] for item in State.load(restarted.sd.state).owner_queue] == ["owner input"]
