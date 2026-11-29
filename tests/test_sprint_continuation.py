from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge import cli, contract, runtime
from agent_bridge.backends.base import TransientError
from agent_bridge.config import ConfigError, load_config
from agent_bridge.engine import State, StateError
from agent_bridge.live import render_event
from agent_bridge.planner import ContractEngine, PlanError, load_questions
from agent_bridge.protocol import Edit, parse_planner
from agent_bridge.repo import Repo
from agent_bridge.report import render_report
from agent_bridge.statedir import StateDir, atomic_write_json
from agent_bridge.tui.model import ProjectWatcher, stream_line

from fixtures import PRD, QUESTIONS, change, plan_text
from harness import DONE, make_engine, ok, review_log
from test_audit import adopt
from test_cli import fakes, run  # noqa: F401 (fixture re-export)
from test_planner import REVIEW, replan
from test_tui import app_for


@pytest.mark.parametrize("cap", ["nan", "+inf", "-inf"])
def test_cost_cap_requires_finite_value(tmp_path, cap) -> None:
    cfg = tmp_path / "bridge.toml"
    cfg.write_text(f"version = 1\n[budget]\nmax_cost_usd = {cap}\n")
    with pytest.raises(ConfigError, match="budget.max_cost_usd"):
        load_config(cfg)


@pytest.mark.parametrize("raw", [b"[]", b"null", b'{"schema":9}', b'{"schema":1,"future":{}}'])
def test_bad_protected_state_is_visible_and_not_overwritten(repo, fakes, raw) -> None:
    (repo / "bridge.toml").write_text("version = 1\n")
    sd = StateDir(repo)
    sd.state.write_bytes(raw)
    with pytest.raises(StateError, match="protected state"):
        State.load(sd.state)
    assert run("pin", "--new-builder", "--repo", str(repo)) == 2
    assert "protected state" in ProjectWatcher(repo).refresh().error
    assert sd.state.read_bytes() == raw
def test_snapshot_preserves_distinct_non_utf8_path_identities(tmp_path, monkeypatch) -> None:
    repo = Repo(tmp_path)
    monkeypatch.setattr(repo, "raw", lambda *args: b"?? caf\xe9.txt\0?? caf\xe8.txt\0" if args[0] == "status" else b"")
    stats = {b"caf\xe9.txt": 3, b"caf\xe8.txt": 3}
    monkeypatch.setattr(repo, "out", lambda *args: "")
    monkeypatch.setattr(repo, "head", lambda: None)
    lstat = os.lstat

    def fake_stat(path, *a, **kw):
        if isinstance(path, bytes) and os.path.basename(path) in stats:
            return SimpleNamespace(st_size=stats[os.path.basename(path)], st_mtime_ns=1, st_ctime_ns=1)
        return lstat(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", fake_stat)
    before = repo.snapshot()
    assert len(before.status) == 2
    for suffix, size in ((b"\xe9", 4), (b"\xe8", 5)):
        stats[b"caf" + suffix + b".txt"] = size
        after = repo.snapshot()
        assert before.fingerprint() != after.fingerprint()
        assert repo.changed_paths(before, after) == [f"caf\\x{suffix.hex()}.txt"]
        before = after
