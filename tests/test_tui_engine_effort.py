from __future__ import annotations

from pathlib import Path

import pytest
import tui_scenes as scenes
from test_cli import fakes  # noqa: F401 - re-export the fake-backend fixture
from test_tui import app_for, keys, last_argv, type_text

from agent_bridge import cli
from agent_bridge.config import load_config
from agent_bridge.tui.app import App
from agent_bridge.tui.modals import ChoiceField, Form


@pytest.fixture
def engines_app(tmp_path: Path) -> App:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    app = app_for(repo)
    app.key("e")
    return app


def focus(app: App, label: str) -> ChoiceField:
    form = app.modals[-1]
    assert isinstance(form, Form)
    for _ in form.items():
        current = form.current()
        if isinstance(current, ChoiceField) and current.label == label:
            return current
        app.key("tab")
    pytest.fail(f"choice field not found: {label}")


def test_efforts_start_at_current_values_and_offer_common_choices(engines_app: App) -> None:
    for label, expected in (("Planner eff.", "max"), ("Superv. eff.", "xhigh"), ("Builder eff.", "default")):
        field = focus(engines_app, label)
        assert field.value == expected
        assert {"default", "low", "medium", "high", "xhigh", "max"} <= set(field.options)


@pytest.mark.parametrize(
    ("label", "key", "flag", "value"),
    [
        ("Planner eff.", "right", "--planner-effort", "default"),
        ("Superv. eff.", "right", "--supervisor-effort", "max"),
        ("Builder eff.", "right", "--builder-effort", "low"),
        ("Builder eff.", "left", "--builder-effort", "max"),
    ],
)
def test_effort_only_edit_submits_selected_role(
    engines_app: App, label: str, key: str, flag: str, value: str
) -> None:
    focus(engines_app, label)
    keys(engines_app, key, "ctrl-s")
    argv = last_argv(engines_app)
    assert argv[0] == "engines"
    assert argv[argv.index(flag) + 1] == value
    assert {arg for arg in argv if arg.endswith("-effort")} == {flag}
    assert argv[-2:] == ["--repo", str(engines_app.repo)]


def test_multiple_effort_edits_are_submitted_together(engines_app: App) -> None:
    focus(engines_app, "Planner eff.")
    engines_app.key("right")
    focus(engines_app, "Builder eff.")
    keys(engines_app, "right", "ctrl-s")
    argv = last_argv(engines_app)
    assert argv[argv.index("--planner-effort") + 1] == "default"
    assert argv[argv.index("--builder-effort") + 1] == "low"
    assert "--supervisor-effort" not in argv


@pytest.mark.usefixtures("fakes")
def test_keyboard_effort_changes_reach_the_cli(engines_app: App) -> None:
    focus(engines_app, "Planner eff.")
    engines_app.key("right")
    focus(engines_app, "Builder eff.")
    keys(engines_app, "left", "ctrl-s")

    assert cli.main(last_argv(engines_app)) == 0
    cfg = load_config(engines_app.repo / "bridge.toml")
    assert cfg.role("planner").variant is None
    assert cfg.role("builder").variant == "max"


def test_custom_current_effort_survives_cycling_and_unchanged_submit(tmp_path: Path) -> None:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    config = repo / "bridge.toml"
    config.write_text(config.read_text().replace(
        'model = "anthropic/claude-opus-5-5"',
        'model = "anthropic/claude-opus-5-5"\nvariant = "turbo-plus"',
    ))
    app = app_for(repo)
    app.key("e")
    field = focus(app, "Builder eff.")
    assert field.value == "turbo-plus"
    keys(app, "right", "left")
    assert field.value == "turbo-plus"
    app.key("ctrl-s")
    assert isinstance(app.modals[-1], Form)
    assert app.modals[-1].error == "nothing changed"


def test_custom_current_effort_can_be_cleared(tmp_path: Path) -> None:
    repo, _ = scenes.running(tmp_path, hold_lock=False)
    config = repo / "bridge.toml"
    config.write_text(config.read_text().replace(
        'model = "anthropic/claude-opus-5-5"',
        'model = "anthropic/claude-opus-5-5"\nvariant = "turbo-plus"',
    ))
    app = app_for(repo)
    app.key("e")
    focus(app, "Builder eff.")
    keys(app, "right", "ctrl-s")
    argv = last_argv(app)
    assert argv[argv.index("--builder-effort") + 1] == "default"


def test_preset_and_effort_can_be_changed_together(engines_app: App) -> None:
    engines_app.key("right")
    focus(engines_app, "Builder eff.")
    keys(engines_app, "left", "ctrl-s")
    argv = last_argv(engines_app)
    assert argv[argv.index("--builder") + 1] == "claude-code:claude-opus-5-5"
    assert argv[argv.index("--builder-effort") + 1] == "max"


def test_model_and_effort_can_be_changed_together(engines_app: App) -> None:
    keys(engines_app, "tab", "ctrl-a", "ctrl-k")
    type_text(engines_app, "claude-code:claude-haiku-4-5-20251001")
    focus(engines_app, "Builder eff.")
    keys(engines_app, "right", "ctrl-s")
    argv = last_argv(engines_app)
    assert argv[argv.index("--planner") + 1] == "claude-code:claude-haiku-4-5-20251001"
    assert argv[argv.index("--builder-effort") + 1] == "low"


@pytest.mark.parametrize(("rows", "cols"), [(16, 60), (24, 80), (30, 100), (42, 150)])
def test_effort_fields_remain_visible_while_navigating_at_terminal_sizes(
    engines_app: App, rows: int, cols: int
) -> None:
    for label in ("Planner eff.", "Superv. eff.", "Builder eff."):
        field = focus(engines_app, label)
        screen = engines_app.render(rows, cols)
        assert any(label in line and field.value in line for line in screen.text())


def test_invalid_model_still_blocks_an_effort_change(engines_app: App) -> None:
    engines_app.key("tab")
    keys(engines_app, "ctrl-a", "ctrl-k")
    type_text(engines_app, "invalid")
    focus(engines_app, "Builder eff.")
    keys(engines_app, "right", "ctrl-s")
    form = engines_app.modals[-1]
    assert isinstance(form, Form)
    assert "ENGINE:MODEL" in form.error
    assert not engines_app.runner.jobs


def test_escape_discards_an_effort_edit(engines_app: App) -> None:
    focus(engines_app, "Builder eff.")
    keys(engines_app, "right", "esc")
    assert not engines_app.modals
    assert not engines_app.runner.jobs
