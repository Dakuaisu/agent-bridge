from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import tui_scenes as scenes
from test_cli import fakes  # noqa: F401 - re-export the fake-backend fixture
from test_tui import app_for, keys, last_argv, screen, type_text

from agent_bridge import cli
from agent_bridge.config import load_config, rewrite_schedule
from agent_bridge.statedir import StateDir
from agent_bridge.tui.app import App
from agent_bridge.tui.modals import Form


@pytest.fixture
def schedule_app(tmp_path: Path) -> App:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    app = app_for(repo)
    app.key("t")
    assert isinstance(app.modals[-1], Form) and app.modals[-1].title == "SCHEDULE"
    return app


def focus(app: App, label: str) -> None:
    form = app.modals[-1]
    assert isinstance(form, Form)
    for _ in range(40):
        if form.current().label == label:
            return
        app.key("tab")
    pytest.fail(f"field not found: {label}")


def fill_switch(app: App, role: str, at: str, to: str) -> None:
    focus(app, next(f.label for f in app.modals[-1].fields if f.label.startswith(f"Switch the {role} ")))
    app.key(" ")
    focus(app, f"{role.capitalize()} at")
    type_text(app, at)
    app.key("tab")
    type_text(app, to)


@pytest.mark.usefixtures("fakes")
def test_schedule_form_sets_stop_time_and_switches_for_builder_and_supervisor(schedule_app: App) -> None:
    type_text(schedule_app, "2030-01-02 04:00")
    fill_switch(schedule_app, "builder", "2030-01-02 04:00", "claude-code:claude-haiku-4-5")
    keys(schedule_app, "tab", "right")
    fill_switch(schedule_app, "supervisor", "2030-01-02 05:00", "opencode:openai/astra")
    schedule_app.key("ctrl-s")
    argv = last_argv(schedule_app)
    assert argv[:3] == ["schedule", "--stop-at", "2030-01-02 04:00"]
    assert argv[argv.index("--builder-switch-to") + 1] == "claude-code:claude-haiku-4-5"
    assert argv[argv.index("--builder-switch-effort") + 1] == "low"
    assert argv[argv.index("--supervisor-switch-to") + 1] == "opencode:openai/astra"
    assert "--planner-switch-at" not in argv

    assert cli.main(argv) == 0
    cfg = load_config(schedule_app.repo / "bridge.toml")
    assert cfg.budget.stop_at is not None and f"{cfg.budget.stop_at:%Y-%m-%d %H:%M}" == "2030-01-02 04:00"
    assert cfg.switches["builder"].role.model == "claude-haiku-4-5" and cfg.switches["builder"].role.variant == "low"
    assert cfg.switches["supervisor"].role.engine_model() == "openai/astra" and f"{cfg.switches['supervisor'].at:%H:%M}" == "05:00"

    schedule_app.tick()
    shown = screen(schedule_app)
    assert "stops 01-02 04:00" in shown and "→ 01-02 04:00 haiku-4-5" in shown and "→ 01-02 05:00 astra" in shown


@pytest.mark.usefixtures("fakes")
def test_schedule_form_clears_what_it_set(schedule_app: App) -> None:
    type_text(schedule_app, "2030-01-02 04:00")
    fill_switch(schedule_app, "supervisor", "2030-01-02 04:00", "claude-code:claude-haiku-4-5")
    schedule_app.key("ctrl-s")
    assert cli.main(last_argv(schedule_app)) == 0

    app = app_for(schedule_app.repo)
    app.key("t")
    keys(app, "ctrl-a", "ctrl-k")
    focus(app, next(f.label for f in app.modals[-1].fields if f.label.startswith("Switch the supervisor ")))
    keys(app, " ", "ctrl-s")
    argv = last_argv(app)
    assert argv[argv.index("--stop-at") + 1] == "none" and "--no-supervisor-switch" in argv
    assert not any(a.endswith("-switch-at") for a in argv)
    assert cli.main(argv) == 0
    cfg = load_config(app.repo / "bridge.toml")
    assert cfg.budget.stop_at is None and cfg.switches == {}


def test_unchanged_schedule_is_not_submitted(schedule_app: App) -> None:
    schedule_app.key("ctrl-s")
    form = schedule_app.modals[-1]
    assert isinstance(form, Form) and form.error == "nothing changed"


def test_switch_needs_engine_and_model(schedule_app: App) -> None:
    fill_switch(schedule_app, "supervisor", "04:00", "astra")
    schedule_app.key("ctrl-s")
    form = schedule_app.modals[-1]
    assert isinstance(form, Form) and "ENGINE:MODEL" in (form.error or "")


@pytest.mark.usefixtures("fakes")
def test_cli_schedule_accepts_a_time_of_day(tmp_path: Path) -> None:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    assert cli.main(["schedule", "--stop-at", "04:00", "--repo", str(repo)]) == 0
    stop = load_config(repo / "bridge.toml").budget.stop_at
    assert stop is not None and (stop.hour, stop.minute) == (4, 0)
    assert timedelta(0) < stop - datetime.now().astimezone() <= timedelta(days=1)
    assert cli.main(["schedule", "--supervisor-switch-at", "05:00", "--repo", str(repo)]) == 2
    assert cli.main(["schedule", "--planner-switch-at", "05:00", "--planner-switch-to", "claude-code:claude-haiku-4-5", "--repo", str(repo)]) == 0
    assert load_config(repo / "bridge.toml").switches["planner"].role.model == "claude-haiku-4-5"


def write_schedule(repo: Path, extra: str) -> None:
    config = repo / "bridge.toml"
    config.write_text(config.read_text() + "\n" + extra)


@pytest.mark.parametrize("size", [(16, 60), (24, 80), (30, 100), (42, 150)])
def test_a_pending_switch_shows_its_time_at_every_size(tmp_path: Path, size: tuple[int, int]) -> None:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    at = datetime.now() + timedelta(hours=2)
    write_schedule(repo, "".join(f"[{r}.after]\nat = '{at:%Y-%m-%d %H:%M}'\nmodel = 'claude-haiku-4-5'\n" for r in ("supervisor", "builder")))
    assert screen(app_for(repo), *size).count(f"→ {at:%H:%M}") == 2


def test_the_live_turn_keeps_showing_the_model_it_started_on(tmp_path: Path) -> None:
    repo, lock = scenes.running(tmp_path)
    try:
        write_schedule(repo, "[builder.after]\nat = '2020-01-01 04:00'\nengine = 'claude-code'\nmodel = 'claude-haiku-4-5'\n")
        app = app_for(repo)
        assert app.snap.active is not None and app.snap.active.role == "builder"
        builder = app.snap.roles["builder"]
        assert (builder.engine, builder.model) == ("opencode", "anthropic/claude-opus-5-5")
        assert builder.switch == "→ next turn haiku-4-5"
    finally:
        assert lock is not None
        lock.release()


def test_the_schedule_is_readable_while_a_run_holds_the_lock(tmp_path: Path) -> None:
    repo, lock = scenes.running(tmp_path)
    try:
        write_schedule(repo, "[supervisor.after]\nat = '2030-01-02 04:00'\nmodel = 'claude-haiku-4-5'\n")
        app = app_for(repo)
        app.key("t")
        assert not isinstance(app.modals[-1], Form)
        shown = screen(app)
        assert "2030-01-02 04:00: claude-code claude-haiku-4-5" in shown and "Read-only while the bridge runs" in shown
    finally:
        assert lock is not None
        lock.release()


def test_a_passed_stop_time_says_how_to_continue(tmp_path: Path) -> None:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    config = repo / "bridge.toml"
    config.write_text(rewrite_schedule(config.read_text(), stop_at="2020-01-01 04:00"))
    app = app_for(repo)
    app.key("r")
    assert not app.modals and "press t" in app.toast_items[-1][0]
    app.snap.changes = []
    assert "has passed" in screen(app)


def test_an_unreadable_owner_file_is_not_an_empty_todo(tmp_path: Path) -> None:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    items = repo / "docs/OPEN.md"
    text = items.read_text()
    items.unlink()
    items.mkdir()
    app = app_for(repo)
    assert "could not read the owner to-do" in screen(app)
    items.rmdir()
    items.write_text(text)
    app.watcher.refresh()
    assert app.watcher.refresh().unread == []


@pytest.mark.usefixtures("fakes")
def test_editing_effort_keeps_the_exact_switch_time(tmp_path: Path) -> None:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    write_schedule(repo, "[builder.after]\nat = '2030-06-01T12:00:45+01:45'\nengine = 'claude-code'\nmodel = 'claude-haiku-4-5'\n")
    before = load_config(repo / "bridge.toml").switches["builder"].at
    assert cli.main(["schedule", "--builder-switch-effort", "high", "--repo", str(repo)]) == 0
    switch = load_config(repo / "bridge.toml").switches["builder"]
    assert switch.at == before and switch.role.variant == "high"
    assert cli.main(["schedule", "--builder-switch-at", "2030-06-01T12:00:15+01:45", "--repo", str(repo)]) == 0
    assert load_config(repo / "bridge.toml").switches["builder"].at == before - timedelta(seconds=30)


@pytest.mark.usefixtures("fakes")
def test_usage_view_and_command_add_up(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    state = StateDir(repo).state
    data = json.loads(state.read_text())
    data["usage"] = {
        "turns": 5, "cost_usd": 6.0, "roles": {"builder": {"turns": 5, "cost_usd": 6.0}},
        "sessions": {"old-1": {"role": "builder", "model": "opencode openai/astra", "turns": 2, "cost_usd": 1.25}},
        "run": {"started": "2026-12-02T04:00:00+05:30", "turns": 1, "cost_usd": 0.5},
    }
    state.write_text(json.dumps(data))
    assert cli.main(["usage", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "old-1  retired" in out and "$1.25" in out
    assert "$4.75  before sessions were tracked" in out
    app = app_for(repo)
    app.key("u")
    assert "old-1" in screen(app)


def test_the_dashboard_shows_how_long_a_turn_has_been_quiet(tmp_path: Path) -> None:
    repo, lock = scenes.running(tmp_path)
    try:
        app = app_for(repo)
        assert app.snap.active is not None
        now = datetime.now().astimezone()
        app.watcher._ingest({"kind": "agent", "role": "builder", "type": "tool", "tool": "Bash", "text": "ls", "ts": (now - timedelta(minutes=40)).isoformat()})
        app.watcher._ingest({"kind": "agent", "role": "builder", "type": "status", "text": "no output for 30 minutes", "ts": now.isoformat()})
        app.snap = app.watcher.refresh()
        assert "quiet 40" in screen(app)
    finally:
        assert lock is not None
        lock.release()
