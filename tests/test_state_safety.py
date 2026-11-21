from pathlib import Path

import pytest

from agent_bridge.statedir import BridgeLock, StateDir, atomic_write_json, atomic_write_text
from agent_bridge.safe_write import append_text, open_append
from agent_bridge.contract import ensure_gitignore
from agent_bridge.journal import Journal
from agent_bridge.config import load_config


def test_authoritative_state_and_lock_are_outside_repo(repo: Path) -> None:
    sd = StateDir(repo)
    assert not sd.state.is_relative_to(repo)
    assert not sd.lock.is_relative_to(repo)


def test_control_directory_is_private(repo: Path) -> None:
    sd = StateDir(repo)
    sd.ensure()
    assert sd.control.stat().st_mode & 0o077 == 0


def test_lock_file_is_private(repo: Path) -> None:
    sd = StateDir(repo)
    with BridgeLock(sd.lock) as lock:
        lock.acquire({})
        assert sd.lock.stat().st_mode & 0o077 == 0


def test_atomic_write_within_root_rejects_symlinked_parent(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    destination = tmp_path / "destination"
    destination.mkdir()
    (root / "linked").symlink_to(destination, target_is_directory=True)
    with pytest.raises(OSError):
        atomic_write_text(root / "linked" / "file", "data", root=root)


def test_atomic_write_within_root_rejects_symlinked_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "target"
    target.write_text("original")
    (root / "linked").symlink_to(target)
    with pytest.raises(OSError):
        atomic_write_text(root / "linked", "data", root=root)


def test_direct_append_within_root_rejects_symlinked_parent(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    destination = tmp_path / "destination"
    destination.mkdir()
    (root / "linked").symlink_to(destination, target_is_directory=True)
    with pytest.raises(OSError):
        append_text(root, root / "linked" / "file", "data")


def test_bounded_writes_preserve_normal_content(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "file"
    atomic_write_text(target, "first\n", root=tmp_path)
    append_text(tmp_path, target, "second\n")
    assert target.read_text() == "first\nsecond\n"


def test_control_directory_rejects_repo_local_state_home(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(repo / "state"))
    with pytest.raises(OSError):
        StateDir(repo)


def test_legacy_state_requires_explicit_migration(repo: Path) -> None:
    legacy = repo / ".bridge" / "state.json"
    legacy.parent.mkdir()
    legacy.write_text("{}\n")
    with pytest.raises(OSError, match="manual migration"):
        StateDir(repo)


def test_repo_gitignore_write_requires_a_regular_file(repo: Path) -> None:
    target = repo / "other"
    target.write_text("existing\n")
    (repo / ".gitignore").symlink_to(target)
    with pytest.raises(OSError):
        ensure_gitignore(repo)


def test_json_writer_accepts_explicit_trusted_root(tmp_path: Path) -> None:
    target = tmp_path / "records" / "state.json"
    atomic_write_json(target, {"status": "ready"}, root=tmp_path)
    assert '"status": "ready"' in target.read_text()


def test_bounded_atomic_write_preserves_existing_permissions(tmp_path: Path) -> None:
    target = tmp_path / "document"
    target.write_text("old")
    target.chmod(0o664)
    atomic_write_text(target, "new", root=tmp_path)
    assert target.stat().st_mode & 0o777 == 0o664


def test_streaming_append_remains_beneath_trusted_root(tmp_path: Path) -> None:
    target = tmp_path / "logs" / "stream"
    with open_append(tmp_path, target) as stream:
        stream.write("first\n")
    with open_append(tmp_path, target) as stream:
        stream.write("second\n")
    assert target.read_text() == "first\nsecond\n"


def test_journal_rejects_linked_state_directory(repo: Path, tmp_path: Path, clock) -> None:
    sd = StateDir(repo)
    destination = tmp_path / "logs"
    destination.mkdir()
    sd.root.symlink_to(destination, target_is_directory=True)
    with pytest.raises(OSError):
        Journal(sd, clock, echo=False).event("ready")


def test_state_layout_rejects_linked_state_directory(repo: Path, tmp_path: Path) -> None:
    sd = StateDir(repo)
    destination = tmp_path / "layout"
    destination.mkdir()
    sd.root.symlink_to(destination, target_is_directory=True)
    with pytest.raises(OSError):
        sd.ensure()


def test_configured_internal_rule_link_targets_regular_repo_file(repo: Path) -> None:
    (repo / "bridge.toml").write_text("version = 1\n")
    target = repo / "RULES.md"
    target.write_text("old\n")
    (repo / "CLAUDE.md").symlink_to(target.name)
    cfg = load_config(repo / "bridge.toml")
    atomic_write_text(cfg.project.rules[0], "updated\n", root=cfg.project.repo)
    assert target.read_text() == "updated\n"
    assert (repo / "CLAUDE.md").is_symlink()


def test_bounded_atomic_write_rejects_outside_target(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(OSError):
        atomic_write_text(tmp_path / "outside", "data", root=root)
