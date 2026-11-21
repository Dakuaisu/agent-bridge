from __future__ import annotations

import multiprocessing
from multiprocessing.synchronize import Barrier
from pathlib import Path

import pytest

from agent_bridge import registry


def _update_projects(root: Path, worker: int, gate: Barrier) -> None:
    for i in range(12):
        gate.wait(timeout=10)
        registry.remember(root / f"new-{worker}-{i}", "new")
        gate.wait(timeout=10)
        registry.forget(root / f"old-{worker}-{i}")


def test_concurrent_remember_and_forget_do_not_lose_updates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    root = tmp_path.resolve()
    for worker in range(4):
        for i in range(12):
            registry.remember(root / f"old-{worker}-{i}", "old")

    ctx = multiprocessing.get_context("spawn")
    gate = ctx.Barrier(4)
    workers = [ctx.Process(target=_update_projects, args=(root, worker, gate)) for worker in range(4)]
    try:
        for process in workers:
            process.start()
        for process in workers:
            process.join(timeout=15)
        assert [process.exitcode for process in workers] == [0] * 4
    finally:
        for process in workers:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)

    assert {item["repo"] for item in registry.projects()} == {
        str(root / f"new-{worker}-{i}") for worker in range(4) for i in range(12)
    }


@pytest.mark.parametrize("corrupt", [b'{"projects":', b"null", b'{"projects":{}}', b'{"projects":[{"repo":"existing"},42]}', b"\xff"])
@pytest.mark.parametrize("operation", ["remember", "forget"])
def test_registry_mutations_preserve_corrupt_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt: bytes, operation: str,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    path = registry.registry_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(corrupt)

    repo = tmp_path / "repo"
    if operation == "remember":
        registry.remember(repo, "new")
    else:
        registry.forget(repo)

    assert path.read_bytes() == corrupt


def test_partial_registry_still_lists_valid_projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    path = registry.registry_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"projects":[{"repo":"/existing","name":"Existing"},{"repo":42}]}')

    assert registry.projects() == [{"repo": "/existing", "name": "Existing"}]
