from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_bridge import registry
from agent_bridge.engine import State
from agent_bridge.statedir import BridgeLock, StateDir, control_dir
from agent_bridge.tui.app import App
from conftest import git


def test_status_refuses_legacy_state_from_a_repo_subdirectory(repo: Path) -> None:
    (repo / "bridge.toml").write_text("version = 1\n")
    legacy = repo / ".bridge" / "state.json"
    legacy.parent.mkdir()
    State(exchange=17).save(legacy)
    original = legacy.read_bytes()
    subdir = repo / "src"
    subdir.mkdir()

    result = subprocess.run([sys.executable, "-m", "agent_bridge", "status", "--json"],
                            cwd=subdir, capture_output=True, text=True, timeout=10)

    assert result.returncode == 2, result.stderr
    assert "manual migration" in result.stderr and str(legacy) in result.stderr
    assert not (control_dir(repo) / "state.json").exists()
    assert legacy.read_bytes() == original


def test_discovery_from_a_parent_containing_state_home(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = repo.parent
    monkeypatch.setenv("XDG_STATE_HOME", str(workspace / "state"))
    (repo / "bridge.toml").write_text("version = 1\n")
    sd = StateDir(repo)
    State(phase="COMPLETE", exchange=17).save(sd.state)
    registry.remember(repo, "existing")

    app = App(workspace, show_all=True, splash=False)
    rows = app.project_rows()

    assert [(row.repo, row.status, row.exchange) for row in rows] == [
        (workspace.resolve(), "new", 0), (repo.resolve(), "complete", 17),
    ]
    assert not control_dir(workspace).exists()


def test_unmigrated_project_stays_visible_and_refreshes_after_copy(repo: Path) -> None:
    (repo / "bridge.toml").write_text("version = 1\n")
    legacy = repo / ".bridge" / "state.json"
    legacy.parent.mkdir()
    State(phase="COMPLETE", exchange=17).save(legacy)
    original = legacy.read_bytes()

    app = App(repo, splash=False)

    assert app.snap.configured
    assert app.project_rows()[0].status == "state error"
    assert "manual migration" in "\n".join(app.render(24, 80).text())
    assert "manual migration" in (app.why_run() or "")
    external = control_dir(repo) / "state.json"
    assert not external.exists()

    external.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    external.touch(mode=0o600)
    external.write_bytes(original)
    snap = app.watcher.refresh()

    assert (snap.error, snap.status, snap.state.exchange) == (None, "complete", 17)
    assert legacy.read_bytes() == original


def test_cli_and_tui_resolve_state_for_the_configured_repo(repo: Path, tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    (repo / "bridge.toml").write_text('version = 1\n[project]\nrepo = "../checkout"\n')
    sd = StateDir(checkout)
    State(exchange=17).save(sd.state)
    subdir = repo / "src"
    subdir.mkdir()

    with BridgeLock(sd.lock) as lock:
        lock.acquire({"argv": ["run"]})
        result = subprocess.run([sys.executable, "-m", "agent_bridge", "status", "--json"],
                                cwd=subdir, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        app = App(subdir, splash=False)
        status = json.loads(result.stdout)
        rows = app.project_rows()
        assert [(row.repo, row.exchange) for row in rows] == [(repo.resolve(), 17)]
        assert status["exchange"] == app.snap.state.exchange == 17
        assert app.snap.holder is not None and status["running"]["pid"] == app.snap.holder["pid"]
    assert not control_dir(repo).exists()
