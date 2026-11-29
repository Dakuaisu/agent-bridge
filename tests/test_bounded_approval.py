from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import tui_scenes as scenes
from test_cli import Fakes
from test_tui import app_for, keys, last_argv, screen

from agent_bridge import cli, runtime
from agent_bridge.engine import State
from agent_bridge.statedir import StateDir
from agent_bridge.tui.modals import Confirm, Viewer

pytest_plugins = ("test_cli",)


def test_plan_approval_defaults_to_one_exchange(tmp_path: Path) -> None:
    app = app_for(scenes.plan_review(tmp_path))
    app.key("a")

    app.key("enter")

    assert last_argv(app) == ["approve", "--loop", "1", "--repo", str(app.repo)]
    assert not app.modals


def test_plan_approval_explains_the_limit_in_a_minimum_size_terminal(tmp_path: Path) -> None:
    app = app_for(scenes.plan_review(tmp_path))

    app.key("a")

    assert "one exchange" in screen(app, h=16, w=60)


def test_approve_only_never_starts_a_loop(tmp_path: Path) -> None:
    app = app_for(scenes.plan_review(tmp_path))
    app.key("a")

    keys(app, "right", "enter")

    assert last_argv(app) == ["approve", "--no-run", "--repo", str(app.repo)]
    app.tick()
    assert not app.view.starting


def test_unlimited_approval_requires_separate_confirmation(tmp_path: Path) -> None:
    app = app_for(scenes.plan_review(tmp_path))
    app.key("a")

    keys(app, "right", "right", "enter", "enter")

    assert isinstance(app.modals[-1], Confirm)
    assert app.runner.jobs == []
    assert app.modals[-1].buttons[app.modals[-1].sel].label == "Cancel"


def test_cancel_unlimited_approval_does_not_launch(tmp_path: Path) -> None:
    app = app_for(scenes.plan_review(tmp_path))
    app.key("a")
    keys(app, "right", "right", "enter", "enter")

    app.key("enter")

    assert app.runner.jobs == []


def test_read_plan_remains_available_without_starting_a_run(tmp_path: Path) -> None:
    app = app_for(scenes.plan_review(tmp_path))
    app.key("a")

    keys(app, "right", "right", "enter", "right", "enter")

    assert isinstance(app.modals[-1], Viewer)
    assert app.runner.jobs == []


def test_confirmed_unlimited_approval_launches_forever(tmp_path: Path) -> None:
    app = app_for(scenes.plan_review(tmp_path))
    app.key("a")
    keys(app, "right", "right", "enter", "enter")

    keys(app, "right", "enter")

    assert last_argv(app) == ["approve", "--forever", "--repo", str(app.repo)]


@pytest.mark.parametrize("command", ["approve", "decide"])
@pytest.mark.parametrize(("mode", "expected"), [((), None), (("--forever",), None), (("--loop", "1"), 1), (("--loop", "3"), 3)])
def test_detached_owner_command_preserves_requested_mode_in_spawned_argv(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, command: str, mode: tuple[str, ...], expected: int | None
) -> None:
    repo = scenes.plan_review(tmp_path)
    config = repo / "custom.toml"
    config.write_text((repo / "bridge.toml").read_text())
    args = ["approve"]
    if command == "decide":
        assert cli.main(["approve", "--no-run", "--repo", str(repo), "--config", str(config)]) == 0
        doc = repo / "OWNER.md"
        doc.write_text("## D1 - Use SQLite\n\n## Done when\n- [ ] Tests pass\n")
        args = ["decide", str(doc)]
    spawned: list[list[str]] = []
    spawn = runtime.spawn_background

    def capture_spawn(project: Path, argv: list[str], sd: StateDir) -> int:
        def popen(child_argv: list[str], **kwargs):
            assert kwargs["cwd"] == repo
            assert kwargs["start_new_session"] is True
            spawned.append(child_argv)
            return SimpleNamespace(pid=12345)

        with monkeypatch.context() as patch:
            patch.setattr(runtime.subprocess, "Popen", popen)
            return spawn(project, argv, sd)

    monkeypatch.setattr(runtime, "spawn_background", capture_spawn)

    assert cli.main([*args, *mode, "--background", "--repo", str(repo), "--config", str(config)]) == 0

    assert len(spawned) == 1
    assert spawned[0][:4] == [sys.executable, "-I", "-m", "agent_bridge"]
    child = cli.build_parser().parse_args(spawned[0][4:])
    assert child.command == "run" and child.loop == expected and child.forever is (expected is None)
    assert child.repo == repo and child.config == config and not child.background
    state = State.load(StateDir(repo).state)
    assert state.contract is not None
    if command == "decide":
        assert state.phase == "REPLANNING"


def test_cli_approve_only_records_plan_without_any_agent_turns(tmp_path: Path, fakes: Fakes) -> None:
    repo = scenes.plan_review(tmp_path)

    assert cli.main(["approve", "--no-run", "--repo", str(repo)]) == 0

    state = State.load(StateDir(repo).state)
    assert state.contract is not None and state.phase == "BUILDER_TURN"
    assert all(not backend.sent for backend in fakes.backends.values())


@pytest.mark.parametrize("command", ["approve", "decide"])
def test_no_run_and_background_cannot_be_combined(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    repo = scenes.plan_review(tmp_path)
    doc = repo / "OWNER.md"
    doc.write_text("## D1 - Use SQLite\n\n## Done when\n- [ ] Tests pass\n")
    if command == "decide":
        assert cli.main(["approve", "--no-run", "--repo", str(repo)]) == 0
    state_path = StateDir(repo).state
    before = state_path.read_bytes()
    args = ["approve"] if command == "approve" else ["decide", str(doc)]
    spawned: list[list[str]] = []
    monkeypatch.setattr(runtime, "spawn_background", lambda project, argv, sd: spawned.append(argv) or 12345)

    try:
        code = cli.main([*args, "--no-run", "--background", "--repo", str(repo)])
    except SystemExit as error:
        code = error.code

    assert code == 2
    assert state_path.read_bytes() == before
    assert spawned == []
