from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
import tui_scenes as scenes
from test_cli import fakes  # noqa: F401 - re-export the fake-backend fixture
from test_tui import app_for, keys, last_argv, screen, type_text

from agent_bridge import cli
from agent_bridge.config import load_config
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
    assert "stops 01-02 04:00" in shown and "→ haiku-4-5 04:00" in shown and "→ astra 05:00" in shown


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
