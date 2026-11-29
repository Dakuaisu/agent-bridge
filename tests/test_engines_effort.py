import tomllib
from pathlib import Path

import pytest

from agent_bridge import cli, contract
from agent_bridge.backends.claude_code import ClaudeCodeBackend
from agent_bridge.backends.opencode import OpencodeBackend
from agent_bridge.config import config_from_dict, load_config, rewrite_roles
from agent_bridge.engine import State
from agent_bridge.statedir import BridgeLock, StateDir


def test_rewrite_effort_only_preserves_other_settings_and_quotes_variants(tmp_path: Path) -> None:
    text = (
        'version = 1\n\n[planner]\nvariant = "high" # keep planner custom effort\n\n'
        '[builder]\nengine = "opencode"\nmodel = "example/custom"\n'
        'timeout = "45m"\n# variant = "original" # keep this note\n\n[opencode]\nport = 4181\n'
    )
    variant = 'custom "quoted" \\name # \U0001f680\n[billing]'

    rewritten = rewrite_roles(text, {}, efforts={"builder": variant})

    original = tomllib.loads(text)
    assert tomllib.loads(rewritten) == {**original, "builder": {**original["builder"], "variant": variant}}
    assert "# keep this note" in rewritten
    assert 'variant = "high" # keep planner custom effort' in rewritten
    assert config_from_dict(tomllib.loads(rewritten), tmp_path / "bridge.toml").role("builder").variant == variant


def test_rewrite_clear_suppresses_inherited_role_effort(tmp_path: Path) -> None:
    text = 'version = 1\n\n[supervisor]\n# variant = "high"\n'

    rewritten = rewrite_roles(text, {}, efforts={"supervisor": None})

    cfg = config_from_dict(tomllib.loads(rewritten), tmp_path / "bridge.toml")
    assert cfg.role("supervisor").variant is None
    assert cfg.role("planner").variant == "max"


def test_rewrite_combined_effort_overrides_model_default(tmp_path: Path) -> None:
    text = 'version = 1\n\n[supervisor]\nmodel = "custom-model"\nvariant = "low"\n'

    rewritten = rewrite_roles(text, {"supervisor": ("claude-code", "claude-fable-5-1")}, efforts={"supervisor": "max"})

    cfg = config_from_dict(tomllib.loads(rewritten), tmp_path / "bridge.toml")
    assert cfg.role("supervisor").model == "claude-fable-5-1"
    assert cfg.role("supervisor").variant == "max"


@pytest.fixture
def engines_config(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tmp_path = repo
    path = tmp_path / "bridge.toml"
    path.write_text(
        'version = 1\n[planner]\nvariant = "low" # owner choice\n'
        '[builder]\nvariant = "medium"\n[opencode]\nport = 4181\n',
        encoding="utf-8",
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/PRD.md").write_text("# Test contract\n")
    (tmp_path / "CLAUDE.md").write_text("# Test rules\n")
    monkeypatch.setattr(ClaudeCodeBackend, "version_check", lambda self: "fake claude")
    monkeypatch.setattr(OpencodeBackend, "version_check", lambda self: "fake opencode")
    return path


def engines(path: Path, *args: str) -> int:
    return cli.main(["engines", "--repo", str(path.parent), "--config", str(path), *args])


def test_cli_effort_only_reapproves_without_closing_sessions(
    engines_config: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    old_cfg = load_config(engines_config)
    sd = StateDir(old_cfg.project.repo)
    sessions = {"planner": {"engine": "claude-code", "id": "p-1", "closed": False}}
    State(sessions=sessions, contract={"hashes": contract.contract_hashes(old_cfg)}).save(sd.state)

    assert engines(engines_config, "--planner-effort", "max", "--supervisor-effort", "default") == 0

    cfg = load_config(engines_config)
    assert cfg.role("planner").variant == "max"
    assert cfg.role("supervisor").variant is None
    assert cfg.role("builder").variant == "medium"
    st = State.load(sd.state)
    assert st.sessions == sessions
    assert st.contract is not None and contract.drifted(cfg, st.contract["hashes"]) == []
    out = capsys.readouterr().out
    assert "planner: effort low -> max" in out
    assert "supervisor: effort xhigh -> default" in out


def test_cli_combined_updates_use_target_engine_and_close_only_switched_session(engines_config: Path) -> None:
    sd = StateDir(engines_config.parent.resolve())
    sessions = {
        "planner": {"engine": "claude-code", "id": "p-1", "closed": False},
        "builder": {"engine": "claude-code", "id": "b-1", "closed": False},
    }
    State(sessions=sessions).save(sd.state)
    variant = 'custom "preset" \\path'

    assert engines(
        engines_config, "--builder", "opencode:example/custom", "--builder-effort", variant,
        "--planner", "claude-code:claude-sonnet", "--planner-effort", "low",
    ) == 0

    cfg = load_config(engines_config)
    assert cfg.role("builder").engine == "opencode"
    assert cfg.role("builder").variant == variant
    assert cfg.role("planner").model == "claude-sonnet"
    assert cfg.role("planner").variant == "low"
    saved = State.load(sd.state).sessions
    assert saved == {**sessions, "builder": {**sessions["builder"], "closed": True}}


def test_cli_effort_change_does_not_approve_existing_drift(engines_config: Path) -> None:
    cfg = load_config(engines_config)
    sd = StateDir(cfg.project.repo)
    approval = {"hashes": contract.contract_hashes(cfg)}
    State(contract=approval).save(sd.state)
    cfg.project.rules[0].write_text("Unapproved change\n", encoding="utf-8")

    assert engines(engines_config, "--builder-effort", "max") == 0

    assert load_config(engines_config).role("builder").variant == "max"
    assert State.load(sd.state).contract == approval
    assert not cfg.project.decisions.exists()


@pytest.mark.parametrize("bad_effort", ['bad "effort"\n[builder]', "", "  "])
def test_cli_rejects_invalid_effort_without_partial_write(engines_config: Path, bad_effort: str) -> None:
    original = engines_config.read_bytes()

    assert engines(engines_config, "--planner-effort", "max", "--builder-effort", bad_effort) == 2

    assert engines_config.read_bytes() == original


def test_cli_effort_only_respects_running_lock(engines_config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sd = StateDir(engines_config.parent.resolve())
    original = engines_config.read_bytes()
    lock = BridgeLock(sd.lock)
    lock.acquire({"argv": ["run"]})

    with lock:
        assert engines(engines_config, "--builder-effort", "max") == 2

    assert "stop it first" in capsys.readouterr().err
    assert engines_config.read_bytes() == original


def test_cli_identical_model_with_no_effort_flag_keeps_custom_variant(engines_config: Path) -> None:
    original = engines_config.read_bytes()

    assert engines(engines_config, "--planner", "claude-code:anthropic/claude-fable-5-1") == 0

    assert engines_config.read_bytes() == original
