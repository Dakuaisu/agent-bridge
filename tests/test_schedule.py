from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from agent_bridge.backends.base import Event, SessionLimit, Timeout, ToolCall
from agent_bridge.backends.fake import FakeBackend, FakeStep
from agent_bridge.backends.opencode import version_ok
from agent_bridge.clock import FakeClock
from agent_bridge.config import ConfigError, RoleConfig, load_config, rewrite_schedule
from agent_bridge import runtime
from agent_bridge.engine import State
from agent_bridge.planner import ContractEngine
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


SUPERVISOR_SWITCH = "[supervisor.after]\nat = '2026-10-06 13:00:00+05:30'\nmodel = 'astra'\n"


def maker(repo: Path, clock: FakeClock, made: list[FakeBackend], script: list):
    def make_backend(rc: RoleConfig) -> FakeBackend:
        made.append(FakeBackend(rc, repo=repo, project="demo", clock=clock, script=script))
        return made[-1]

    return make_backend


def test_an_interrupted_turn_is_aborted_on_the_engine_that_ran_it(repo: Path, clock: FakeClock) -> None:
    toml = "[builder]\nengine = 'opencode'\nmodel = 'openai/old'\n[opencode]\nport = 4150\n" + SWITCH.replace("model", "engine = 'claude-code'\nmodel")
    made: list[FakeBackend] = []
    eng = make_engine(repo, clock, builder=["done"], supervisor=[], toml=toml, make_backend=maker(repo, clock, made, ["done"]))
    eng.kickoff("go")
    eng.st.pending["in_flight"] = True
    eng.st.sessions["builder"] = {"engine": "opencode", "id": "ses_old", "closed": False}
    clock.advance(7200)
    eng._recover_in_flight()
    assert [(b.cfg.model, b.session_id, b.aborts) for b in made] == [("openai/old", "ses_old", 1)]
    assert eng.backends["builder"].aborts == 0


def test_verify_that_ends_after_the_switch_uses_the_new_supervisor(repo: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[FakeBackend] = []
    eng = make_engine(
        repo, clock, builder=["r1", "r2"], supervisor=[], toml="verify = 'true'\n" + SUPERVISOR_SWITCH,
        make_backend=maker(repo, clock, made, [ok("next")]),
    )
    monkeypatch.setattr(eng, "_verify", lambda: clock.advance(3700))
    eng.kickoff("go")
    assert eng.run(exchanges=1) == 0
    assert len(made) == 1 and len(made[0].sent) == 1


def test_verify_that_ends_after_stop_at_sends_nothing(repo: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = make_engine(
        repo, clock, builder=["r1"], supervisor=[], toml="verify = 'true'\n[budget]\nstop_at = '2026-10-06 13:00:00+05:30'\n",
    )
    monkeypatch.setattr(eng, "_verify", lambda: clock.advance(3700))
    eng.kickoff("go")
    assert eng.run() == 3
    assert "stop_at reached" in state(repo).pause["detail"] and state(repo).pause["resume"] == "SUPERVISOR_TURN"


def test_an_effort_only_switch_keeps_the_session(repo: Path, clock: FakeClock) -> None:
    made: list[FakeBackend] = []
    eng = make_engine(
        repo, clock, builder=[FakeStep(text="r1", advance=3700, files={"a": "1"})], supervisor=[ok("next")],
        toml=SWITCH.replace("astra", "claude-opus-5-5") + "variant = 'max'\n",
        make_backend=maker(repo, clock, made, [FakeStep(text="r2", files={"b": "1"})]),
    )
    old = eng.backends["builder"]
    eng.kickoff("go")
    assert eng.run(exchanges=1) == 0
    assert made[0].cfg.variant == "max" and made[0].session_id == old.session_id
    assert "retired" not in made[0].sent[0]


def test_a_switch_added_during_a_usage_limit_sleep_ends_it(repo: Path, clock: FakeClock) -> None:
    limit = SessionLimit("limit", reset_at=clock.now() + timedelta(hours=10))
    eng = make_engine(repo, clock, builder=[limit], supervisor=[], toml="[budget]\nmax_wall_time = '10m'\n")
    eng.kickoff("go")
    assert eng.run() == 3 and state(repo).pause["resume"] == "SLEEPING"
    made: list[FakeBackend] = []
    eng = make_engine(repo, clock, builder=[], supervisor=[ok("next")], toml=SWITCH, make_backend=maker(repo, clock, made, ["r1", "r2"]))
    assert eng.run(exchanges=1) == 0
    assert (clock.now().hour, clock.now().minute) == (13, 0) and len(made[0].sent) == 2


def test_preflight_checks_the_switch_target(repo: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "version_warning", lambda *args: None)

    class Missing(FakeBackend):
        def version_check(self) -> str:
            raise runtime.Unsupported("`opencode` not found")

    eng = make_engine(repo, clock, builder=[], supervisor=[], toml=SWITCH, make_backend=lambda rc: Missing(rc, repo=repo, clock=clock, script=[]))
    fatal, _ = runtime.preflight(eng, roles=("builder",))
    assert len(fatal) == 1 and fatal[0].startswith("builder from ") and "not found" in fatal[0]


@pytest.mark.parametrize("value", ["2030-01-02 04:00:00", "2030-01-02T04:00:00+05:30", "2030-01-02 04:00:00.5Z"])
def test_an_unquoted_toml_time_can_be_rewritten(value: str) -> None:
    text = rewrite_schedule(f"[budget]\nstop_at = {value}   # tonight\n", stop_at="2030-01-02 05:00")
    assert text == '[budget]\nstop_at = "2030-01-02 05:00"   # tonight\n'


def test_a_failed_builder_turn_is_still_audited(repo: Path, clock: FakeClock) -> None:
    outside = str(Path.home() / "elsewhere/x.txt")
    calls = [ToolCall.from_input("Write", outside, {"file_path": outside}), ToolCall.from_input("Bash", "", {"command": "git reset --hard && rm -rf /tmp/x"})]
    eng = make_engine(repo, clock, builder=[FakeStep(error=Timeout("too slow"), tool_calls=calls)], supervisor=[])
    eng.kickoff("go")
    assert eng.run() == 3
    assert state(repo).pause["reason"] == "outside the repo" and state(repo).pause["resume"] == "BUILDER_TURN"
    assert "DANGER COMMAND" in review_log(repo)


@pytest.mark.parametrize("mode,code", [("warn", 0), ("pause", 3)])
def test_model_mismatch_can_pause_the_run(repo: Path, clock: FakeClock, mode: str, code: int) -> None:
    eng = make_engine(
        repo, clock, builder=[FakeStep(text="r1", served_model="other"), "r2"], supervisor=[ok("next")], toml=f"[safety]\nmodel_mismatch = '{mode}'\n",
    )
    eng.kickoff("go")
    assert eng.run(exchanges=1) == code
    assert "MODEL MISMATCH" in review_log(repo)
    if mode == "pause":
        assert state(repo).pause["reason"] == "model mismatch" and state(repo).pause["resume"] == "SUPERVISOR_TURN"


def test_a_quiet_turn_alerts_the_owner(repo: Path, clock: FakeClock) -> None:
    got: list[str] = []
    quiet = Event("status", "no output for 30 minutes; still running", data={"quiet_s": 1800})
    eng = make_engine(repo, clock, builder=[FakeStep(text="r1", events=[quiet]), "r2"], supervisor=[ok("next")], notifier=lambda k, t, m: got.append(k))
    eng.kickoff("go")
    assert eng.run(exchanges=1) == 0
    assert got == ["quiet"] and "TURN QUIET (builder)" in review_log(repo)


def test_usage_is_kept_per_session_and_run(repo: Path, clock: FakeClock) -> None:
    eng = make_engine(repo, clock, builder=[FakeStep(text="r1", cost_usd=1.5), "r2"], supervisor=[FakeStep(text=ok("next"), cost_usd=0.25)])
    eng.kickoff("go")
    assert eng.run(exchanges=1) == 0
    usage = state(repo).usage
    assert usage["sessions"]["fake-builder-1"]["turns"] == 2 and usage["sessions"]["fake-builder-1"]["cost_usd"] == 1.5
    assert usage["run"]["turns"] == usage["turns"] == 3 and usage["run"]["cost_usd"] == usage["cost_usd"] == 1.75


def test_a_replacement_planner_session_gets_the_interview(repo: Path, clock: FakeClock) -> None:
    ask = "QUESTIONS:\n1. Which store?\n   Recommendation: sqlite"
    made: list[FakeBackend] = []
    eng = make_engine(
        repo, clock, builder=[], supervisor=[], planner=[ask], engine_cls=ContractEngine,
        toml="[planner.after]\nat = '2026-10-06 13:00:00+05:30'\nmodel = 'astra'\n",
        make_backend=maker(repo, clock, made, [ask, "nonsense", "nonsense", "nonsense"]),
    )
    eng.plan_new("A habit tracker", auto_approve=False)
    assert eng.run() == 3 and eng.st.phase == "INTERVIEW"
    clock.advance(7200)
    eng.plan_answer("Use sqlite")
    eng.run()
    first = made[0].sent[0]
    assert "A habit tracker" in first and "Which store?" in first and first.count("Use sqlite") == 1
    assert "A habit tracker" not in "".join(made[0].sent[1:])
