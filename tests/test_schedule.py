from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from agent_bridge.backends.base import SessionLimit
from agent_bridge.backends.fake import FakeBackend, FakeStep
from agent_bridge.backends.opencode import version_ok
from agent_bridge.clock import FakeClock
from agent_bridge.config import ConfigError, RoleConfig, load_config
from agent_bridge.engine import State
from agent_bridge.statedir import StateDir

from harness import BASE_TOML, make_engine, ok, review_log

SWITCH = "[builder.after]\nat = '2026-10-06 13:00:00+05:30'\nmodel = 'astra'\n"


def state(repo: Path) -> State:
    return State.load(StateDir(repo).state)


def test_stop_at_pauses_the_run(repo: Path, clock: FakeClock) -> None:
    eng = make_engine(
        repo, clock, builder=[FakeStep(text="r", advance=3600)] * 5, supervisor=[ok("next")] * 5,
        toml="[budget]\nstop_at = '2026-10-06 14:00:00+05:30'\n",
    )
    eng.kickoff("go")
    assert eng.run() == 3
    assert "stop_at reached: 2026-10-06 14:00" in state(repo).pause["detail"]
    assert (clock.now().hour, clock.now().minute) == (14, 0)


def test_stop_at_wakes_a_usage_limit_sleep(repo: Path, clock: FakeClock) -> None:
    reset = clock.now() + timedelta(hours=10)
    eng = make_engine(
        repo, clock, builder=[SessionLimit("limit", reset_at=reset)], supervisor=[],
        toml="[budget]\nstop_at = '2026-10-06 13:00:00+05:30'\n",
    )
    eng.kickoff("go")
    assert eng.run() == 3
    assert "stop_at reached" in state(repo).pause["detail"]
    assert clock.now().hour == 13


def _switching_engine(repo: Path, clock: FakeClock, builder: list, after: list, supervisor: list):
    made: list[FakeBackend] = []

    def make_backend(rc: RoleConfig) -> FakeBackend:
        made.append(FakeBackend(rc, repo=repo, project="demo", clock=clock, script=after))
        return made[-1]

    eng = make_engine(repo, clock, builder=builder, supervisor=supervisor, toml=SWITCH, make_backend=make_backend)
    return eng, made


def test_builder_switches_model_at_the_configured_time(repo: Path, clock: FakeClock) -> None:
    eng, made = _switching_engine(
        repo, clock,
        builder=[FakeStep(text="did step 1", advance=3600, files={"a.txt": "1"})],
        after=[FakeStep(text="did step 2", files={"b.txt": "2"}), FakeStep(text="did step 3", files={"c.txt": "3"})],
        supervisor=[ok("do step 2"), ok("do step 3")],
    )
    old = eng.backends["builder"]
    eng.kickoff("go")
    assert eng.run(exchanges=2) == 0
    assert len(old.sent) == 1 and len(made) == 1 and len(made[0].sent) == 2
    assert "was retired (switched from claude-opus-5-5 to astra" in made[0].sent[0]
    assert "was retired" not in made[0].sent[1]
    assert eng.backends["builder"] is made[0] and made[0].cfg.model == "astra"
    assert "BUILDER SWITCHED" in review_log(repo) and "BUILDER ROTATED" in review_log(repo)
    registry = json.loads((repo / ".bridge" / "sessions.json").read_text())
    builders = [e for e in registry if e["role"] == "builder"]
    assert [e["model"] for e in builders] == ["claude-opus-5-5", "astra"]
    assert builders[0]["retired"] is not None and builders[1]["retired"] is None


def test_builder_usage_limit_sleeps_only_until_the_switch(repo: Path, clock: FakeClock) -> None:
    reset = clock.now() + timedelta(hours=10)
    eng, made = _switching_engine(
        repo, clock,
        builder=[SessionLimit("Claude usage limit", reset_at=reset)],
        after=[FakeStep(text="done on astra", files={"b.txt": "2"}), FakeStep(text="more", files={"c.txt": "3"})],
        supervisor=[ok("next")],
    )
    eng.kickoff("go")
    assert eng.run(exchanges=1) == 0
    assert clock.now().hour == 13 and clock.now().minute == 0
    assert len(made) == 1 and len(made[0].sent) == 2


def test_builder_after_needs_a_time_and_a_model(repo: Path) -> None:
    (repo / "bridge.toml").write_text(BASE_TOML + "[builder.after]\nengine = 'claude-code'\n")
    with pytest.raises(ConfigError) as e:
        load_config(repo / "bridge.toml")
    assert any("builder.after.at" in p for p in e.value.problems) and any("builder.after.model" in p for p in e.value.problems)


def test_builder_after_on_opencode_needs_a_port(repo: Path) -> None:
    (repo / "bridge.toml").write_text(BASE_TOML + "[builder.after]\nat = 2026-12-02T04:00:00\nengine = 'opencode'\nmodel = 'openai/astra'\n")
    with pytest.raises(ConfigError, match="opencode.port"):
        load_config(repo / "bridge.toml")
    (repo / "bridge.toml").write_text(
        BASE_TOML + "[builder.after]\nat = 2026-12-02T04:00:00\nengine = 'opencode'\nmodel = 'openai/astra'\n[opencode]\nport = 4150\n"
    )
    cfg = load_config(repo / "bridge.toml")
    switch = cfg.switches["builder"]
    assert cfg.uses_opencode()
    before, after = switch.at - timedelta(seconds=1), switch.at
    assert cfg.role_at("builder", before).model == "claude-opus-5-5" and cfg.role_at("builder", after).engine_model() == "openai/astra"
    assert cfg.role_at("supervisor", after) == cfg.role("supervisor")


def test_supervisor_switches_model_at_the_configured_time(repo: Path, clock: FakeClock) -> None:
    made: list[FakeBackend] = []

    def make_backend(rc: RoleConfig) -> FakeBackend:
        made.append(FakeBackend(rc, repo=repo, project="demo", clock=clock, script=[ok("do step 3")]))
        return made[-1]

    eng = make_engine(
        repo, clock,
        builder=[FakeStep(text=f"did step {i}", advance=1800, files={f"{i}.txt": "x"}) for i in range(1, 4)],
        supervisor=[ok("do step 2")],
        toml="[supervisor.after]\nat = '2026-10-06 13:00:00+05:30'\nmodel = 'astra'\nvariant = 'high'\n",
        make_backend=make_backend,
    )
    old = eng.backends["supervisor"]
    eng.kickoff("go")
    assert eng.run(exchanges=2) == 0
    assert len(old.sent) == 1 and len(made) == 1 and len(made[0].sent) == 1
    assert eng.backends["supervisor"] is made[0] and made[0].cfg.model == "astra" and made[0].cfg.variant == "high"
    assert made[0].system_prompts[0] is not None
    assert "SUPERVISOR SWITCHED" in review_log(repo)
    registry = json.loads((repo / ".bridge" / "sessions.json").read_text())
    assert [e["model"] for e in registry if e["role"] == "supervisor"] == ["claude-fable-5-1", "astra"]


def test_stop_at_rejects_a_bad_time(repo: Path) -> None:
    (repo / "bridge.toml").write_text(BASE_TOML + "[budget]\nstop_at = '4am'\n")
    with pytest.raises(ConfigError, match="budget.stop_at"):
        load_config(repo / "bridge.toml")


def test_any_opencode_version_by_default(repo: Path) -> None:
    (repo / "bridge.toml").write_text(BASE_TOML)
    accept = load_config(repo / "bridge.toml").opencode.accept
    assert all(version_ok(v, accept) for v in ("1.18.30", "1.19.6", "2.0.1"))
    assert version_ok("1.19.6", "1.19") and not version_ok("1.18.30", "1.19")
