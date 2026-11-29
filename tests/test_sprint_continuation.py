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
from agent_bridge.journal import log_tail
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


def test_initial_plan_gate_rejects_queued_decide_and_kickoff(repo, clock, fakes) -> None:
    eng = make_engine(repo, clock, engine_cls=ContractEngine, builder=[], supervisor=[], planner=[QUESTIONS])
    eng.plan_new("original project idea", auto_approve=False)
    eng.sd.inbox_put("decide", {"doc": str(repo / "owner.md"), "text": REVIEW}, "fixture")
    assert eng.run() == 3 and eng.st.phase == "INTERVIEW"
    assert eng.st.replan is None and not eng.backends["builder"].sent
    assert "OWNER INPUT SET ASIDE (decide)" in review_log(repo)
    before = eng.sd.state.read_bytes()
    assert run("run", "--kickoff", "not yet", "--repo", str(repo)) == 2
    assert eng.sd.state.read_bytes() == before
    fakes.scripts["planner"] = [plan_text()]
    assert run("say", "use your recommendations", "--repo", str(repo)) == 3
    assert State.load(eng.sd.state).phase == "PLAN_REVIEW"


def test_answer_to_bounded_decide_keeps_its_allowance(repo, clock, fakes) -> None:
    eng = adopt(repo, clock, builder=[], supervisor=[], planner=[])
    doc = repo / "notes.md"
    doc.write_text(REVIEW)
    fakes.scripts["planner"] = [QUESTIONS, change([("docs/OPEN.md", "The owner supplies it.", "Use the sample.")], kickoff="Work on sample.")]
    fakes.scripts["builder"] = ["first", "second"]
    fakes.scripts["supervisor"] = [ok("continue"), DONE]
    assert run("decide", str(doc), "--loop", "1", "--repo", str(repo)) == 3
    assert State.load(eng.sd.state).planning["resume_exchanges"] == 1
    assert run("say", "use the sample", "--repo", str(repo)) == 0
    st = State.load(eng.sd.state)
    assert st.exchange == 1 and st.phase == "SUPERVISOR_TURN"
    assert len(fakes.backends["supervisor"].sent) == 1


def test_later_decisions_document_is_visibly_refused_while_first_waits(repo, clock) -> None:
    eng = adopt(repo, clock, planner=[QUESTIONS], builder=[], supervisor=[])
    for name in ("a", "b"):
        eng.sd.inbox_put("decide", {"doc": str(repo / f"{name}.md"), "text": REVIEW + name}, name)
    assert eng.run() == 3 and eng.st.phase == "INTERVIEW"
    assert eng.st.replan["doc"] == "a.md"
    assert len(list((eng.sd.inbox / "delivered").glob("*.json"))) == 1
    refused = list((eng.sd.inbox / "failed").glob("*.error.txt"))
    assert len(refused) == 1 and "a.md are still pending" in refused[0].read_text()
    with pytest.raises(PlanError, match="still pending"):
        eng.decide(repo / "c.md", text=REVIEW)


@pytest.mark.parametrize("reject", [False, True])
def test_only_the_settled_phase_is_released_from_its_cap(repo, clock, reject) -> None:
    edit = change([("docs/PRD.md", "- No GUI.", "- No GUI and no web UI.")], material="yes")
    eng = adopt(repo, clock, planner=[edit], builder=["report", "continue"], supervisor=[replan(), ok("other", scope="none")])
    eng.kickoff("go")
    assert eng.run(exchanges=1) == 0
    for phase in ("phase 1", "phase 2"):
        item, _ = contract.append_open_item(eng.cfg.project.open_items, title=phase, status="OWNER-BLOCKED", body="cap")
        eng.st.blocked["phases"][phase] = f"paused at the re-plan cap, {item}"
        eng.st.replans[phase] = 4
    eng.st.blocked["changes"]["PC-002"] = ["phase 2"]
    result = eng.settle_changes(["PC-001"], reject=reject)[0]
    assert result.outcome == ("rejected" if reject else "approved")
    assert eng.st.replans == {"phase 2": 4}
    assert set(eng.st.blocked["phases"]) == {"phase 2"} and set(eng.st.blocked["changes"]) == {"PC-002"}
    assert "RESOLVED (last proposal settled" in eng.cfg.project.open_items.read_text()
    assert eng.settle_changes(["PC-001"], reject=reject)[0].outcome == "already settled"


def test_new_saves_idea_before_failed_preflight_and_resumes(tmp_path, fakes, monkeypatch) -> None:
    repo = tmp_path / "project"
    original = runtime.preflight
    monkeypatch.setattr(runtime, "preflight", lambda *a: (["fixture unavailable"], []))
    assert run("new", "recoverable idea", "--repo", str(repo)) == 2
    sd = StateDir(repo)
    assert State.load(sd.state).planning["idea"] == "recoverable idea"
    monkeypatch.setattr(runtime, "preflight", original)
    fakes.scripts["planner"] = [QUESTIONS]
    assert run("run", "--repo", str(repo)) == 3
    assert "recoverable idea" in fakes.backends["planner"].sent[0]


@pytest.mark.parametrize("paused", [False, True])
def test_initial_planner_backoff_is_resumable(repo, clock, paused) -> None:
    eng = make_engine(repo, clock, engine_cls=ContractEngine, builder=[], supervisor=[], planner=[TransientError("fixture outage")])
    eng.plan_new("original idea", auto_approve=False)
    eng.step()
    assert eng.st.phase == "SLEEPING"
    if paused:
        eng.pause("stop", "fixture stop")
    assert app_for(repo).why_run() is None
    again = make_engine(repo, clock, engine_cls=ContractEngine, builder=[], supervisor=[], planner=[QUESTIONS])
    assert again.run() == 3 and again.st.phase == "INTERVIEW"
    assert "original idea" in again.backends["planner"].sent[0] and sum(clock.slept) >= 60
    assert not again.backends["builder"].sent


def test_dashboard_worker_imports_installed_bridge_in_isolated_mode(repo) -> None:
    app = app_for(repo)
    app.launch("fixture", ["status", "--repo", str(repo)])
    assert app.runner.jobs[0].proc.cmd[:4] == [sys.executable, "-I", "-m", "agent_bridge"]
    result = subprocess.run([sys.executable, "-I", "-c", "import agent_bridge; print(agent_bridge.__file__)"],
                            cwd=repo, capture_output=True, text=True, check=True)
    assert Path(result.stdout.strip()).is_file() and not Path(result.stdout.strip()).is_relative_to(repo)


@pytest.mark.parametrize("stage", ["adopt", "draft", "reapprove"])
def test_approval_checks_all_rules_before_recording_state(repo, clock, stage) -> None:
    eng = adopt(repo, clock, builder=[], supervisor=[], planner=[])
    old = eng.st.contract
    if stage != "reapprove":
        eng.st.contract = None
    eng.cfg.path.write_text("version = 1\n[project]\nrules = ['CLAUDE.md', 'extra.md']\n")
    ledger = eng.cfg.project.decisions.read_bytes()
    with pytest.raises(PlanError, match="extra.md"):
        if stage == "reapprove":
            eng.reapprove_contract()
        else:
            eng.approve_plan(adopt=stage == "adopt")
    assert eng.cfg.project.decisions.read_bytes() == ledger
    assert eng.st.contract == (old if stage == "reapprove" else None)
    app = app_for(repo)
    app.act_plan()
    assert "extra.md" in [tab.title for tab in app.modals[-1].tabs]


def test_approved_crlf_edit_rehashes_written_bytes_and_preserves_other_drift(repo, clock) -> None:
    edit = change([("docs/PRD.md", "- No GUI.", "- No GUI or web interface.")], kickoff="Apply it.")
    eng = adopt(repo, clock, planner=[edit], builder=["done"], supervisor=[DONE])
    p = eng.cfg.project.prd
    p.write_bytes(PRD.replace("\n", "\r\n").encode())
    eng.reapprove_contract()
    eng.cfg.project.rules[0].write_text("Owner's independent drift.\n")
    eng.decide(repo / "owner.md", text=REVIEW)
    assert eng.run() == 0
    final = p.read_bytes()
    assert b"web interface.\r\n" in final
    stored = State.load(eng.sd.state).contract["hashes"]
    assert stored["docs/PRD.md"] == hashlib.sha256(final).hexdigest()
    assert contract.drifted(eng.cfg, stored) == ["CLAUDE.md"]


@pytest.mark.parametrize("body,valid", [
    ("--- FIND ---\nold", False), ("--- REPLACE ---\nnew\n--- FIND ---\nold", False),
    ("--- FIND ---\nold\n--- FIND ---\nagain\n--- REPLACE ---\nnew", False),
    ("--- FIND ---\nold\n--- REPLACE ---", True),
])
def test_edit_distinguishes_missing_replace_from_explicit_empty(body, valid) -> None:
    out = parse_planner(f"CHANGE: fixture\nMATERIAL: yes\nREASON: fixture\n=== EDIT docs/PRD.md ===\n{body}\n=== END EDIT ===")
    assert bool(out.edits) is valid and bool(out.errors) is not valid
    if valid:
        assert out.edits[0].replace == ""


def test_idle_projects_get_distinct_ports_without_probing_real_ports(repo, tmp_path, fakes, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_port_available", lambda _: True)
    other = tmp_path / "other"
    assert cli.pick_port(repo=repo) == 4100
    assert cli.pick_port(repo=other) == 4101
    with pytest.raises(runtime.UsageError, match="unassigned port"):
        cli.pick_port(repo=other, port=4100)


def test_detached_run_pins_relative_config_and_kickoff(repo, tmp_path, fakes, monkeypatch) -> None:
    nested = repo / "nested"
    nested.mkdir()
    worktree = tmp_path / "configured"
    worktree.mkdir()
    config = nested / "custom.toml"
    config.write_text(f'version = 1\n[project]\nrepo = {json.dumps(str(worktree))}\n')
    kickoff = nested / "kickoff.md"
    kickoff.write_text("fixture instructions\n")
    spawned = []
    monkeypatch.chdir(nested)
    monkeypatch.setattr(runtime, "spawn_background", lambda repo, argv, sd: spawned.append((repo, argv)) or 77)
    assert run("run", "--background", "--config", "custom.toml", "--kickoff", "@kickoff.md") == 0
    work, argv = spawned[0]
    child = cli.build_parser().parse_args(argv)
    assert work == child.repo == worktree and child.config == config and child.kickoff == f"@{kickoff}"


def test_bad_settlement_ids_report_failure_and_mixed_dispositions_are_refused(repo, clock, fakes, capsys) -> None:
    eng = adopt(repo, clock, planner=[], builder=[], supervisor=[])
    before = eng.sd.state.read_bytes()
    assert run("approve", "PC-001", "--reject", "PC-002", "--repo", str(repo)) == 2
    assert eng.sd.state.read_bytes() == before and not eng.sd.inbox_peek()
    assert run("approve", "PC-001", "PC-002", "--repo", str(repo)) == 3
    output = capsys.readouterr().out
    assert all(f"{pc}: not a plan change" in output for pc in ["PC-001", "PC-002"])


def test_ui_loads_diff_and_template_under_configured_worktree(repo, tmp_path, monkeypatch) -> None:
    worktree = tmp_path / "checkout"
    worktree.mkdir()
    (worktree / "docs").mkdir()
    (repo / "bridge.toml").write_text(f'version = 1\n[project]\nrepo = {json.dumps(str(worktree))}\n')
    sd = StateDir(worktree)
    sd.ensure()
    State(contract={}, blocked={"changes": {"PC-001": ["R-1"]}, "phases": {}}).save(sd.state)
    (sd.plan / "changes" / "PC-001.diff").write_text("worktree diff\n")
    app = app_for(repo)
    app.change_picker()
    app.key("enter")
    assert "worktree diff" in app.modals[-1].tabs[0].load()
    app.modals.clear()
    app.act_decide()
    form = app.modals[-1]
    form.buttons[1].action(form, app)
    job = app.runner.jobs[-1]
    assert job.argv[-2:] == ["--config", str(repo / "bridge.toml")]
    expected = worktree / "docs/OWNER_REVIEW.md"
    expected.touch()
    job.code = 0
    job.then(job)
    assert app.editor[1] == expected
    app.editor = None
    form.fields[0].edit.text = "docs/OTHER.md"
    assert str(expected) in job.then(job) and app.editor is None


def test_current_interview_questions_win_over_stale_display_files(repo) -> None:
    (repo / "bridge.toml").write_text("version = 1\n")
    sd = StateDir(repo)
    sd.ensure()
    (sd.plan / "questions-9.md").write_text("batch nine")
    (sd.plan / "questions-10.md").write_text("batch ten")
    assert load_questions(sd.plan) == "batch ten"
    State(phase="INTERVIEW", planning={"questions": [{"number": 1, "text": "current batch"}]}).save(sd.state)
    assert "current batch" in ProjectWatcher(repo).refresh().questions


def test_manual_fresh_builder_retires_once_and_receives_handoff(repo, clock, fakes) -> None:
    eng = adopt(repo, clock, builder=[], supervisor=[], planner=[])
    eng.kickoff("go")
    eng.st.sessions["builder"] = {"engine": "claude-code", "id": "old", "closed": False}
    eng.save()
    atomic_write_json(eng.sd.sessions, [{"id": "old", "retired": None}])
    assert run("pin", "--new-builder", "--repo", str(repo)) == 0
    fakes.scripts["builder"], fakes.scripts["supervisor"] = ["done"], [DONE]
    assert run("run", "--repo", str(repo)) == 0
    assert "requested a fresh builder via pin" in fakes.backends["builder"].sent[0]
    rows = json.loads(eng.sd.sessions.read_bytes())
    assert len([r for r in rows if r["id"] == "old" and r.get("retired")]) == 1


def test_live_kickoff_origin_matches_dashboard() -> None:
    record = {"kind": "kickoff", "ts": "2026-11-29T18:00:00+00:00", "text": "Review the fixture."}
    for attrs, expect in [({}, "owner"), ({"origin": "owner"}, "owner"), ({"origin": "planner"}, "planner")]:
        event = {**record, **attrs}
        assert expect in render_event(event) and stream_line(event).role == expect


def test_report_and_watchers_use_persisted_launch_dates(repo, clock, fakes, monkeypatch) -> None:
    eng = adopt(repo, clock, planner=[], builder=[], supervisor=[])
    monkeypatch.setattr(runtime, "start_caffeinate", lambda *_: None)
    first = eng.now()
    runtime.run_owned(eng, ["run"], lambda: 0)
    clock.advance(86400)
    eng.j.review("Fixture old warning")
    clock.advance(86400)
    monkeypatch.setattr(runtime, "rotate_logs", lambda sd: rotated(sd))

    def rotated(sd):
        sd.events.rename(sd.events.with_name("events.jsonl.1"))
        return ["events.jsonl"]

    runtime.run_owned(eng, ["run"], lambda: 0)
    eng.sd.events.write_text('{"kind":"fixture","ts":"2026-10-08T12:01:00+05:30"}\n')
    st = State.load(eng.sd.state)
    report = render_report(eng.cfg, eng.sd, st, now=eng.now() + timedelta(days=1), report_dir=eng.sd.repo)
    assert first.isoformat() in report and "3d" in report
    assert not cli.status_info(eng.cfg, eng.sd)["warnings_since_launch"]
    snap = ProjectWatcher(repo).refresh()
    assert snap.warnings_cutoff_known and not snap.warnings


def test_report_distinguishes_measurements_from_examples_and_unknown_kinds(repo, clock) -> None:
    eng = adopt(repo, clock, planner=[], builder=[], supervisor=[])
    header = "| id | what | value | kind |\n| --- | --- | --- | --- |\n"
    eng.cfg.project.results.write_text(f"```md\n{header}| outside | sample | 3 | real |\n```\n\n{header}"
                                       "| real-1 | measurement | 5 | real |\n"
                                       "| simulated | model | 2 | realistic simulation |\n")
    report = render_report(eng.cfg, eng.sd, eng.st, now=eng.now(), report_dir=repo)
    assert "Real results (1)" in report and "outside: sample" not in report
    assert "simulated: model" in report.split("Rows with no valid kind", 1)[1]


def test_log_snapshot_reads_only_the_tail_and_keeps_partial_line(capsys) -> None:
    class Counted(io.BytesIO):
        count = 0

        def read(self, n=-1):
            data = super().read(n)
            self.count += len(data)
            return data

    source = Counted((b"fixture\n" * 2048) + b"latest\npartial")
    pending = cli._show_log_snapshot(source, SimpleNamespace(n=1, follow=True), rendered=False)
    assert pending == b"partial" and capsys.readouterr().out == "latest\n"
    assert source.count < len(source.getvalue()) and source.tell() == len(source.getvalue())
    giant = Counted(b"a" * 250)
    assert log_tail(giant, 1, max_bytes=40) == b"[earlier bytes omitted] " + b"a" * 40


def test_manual_confirmation_survives_eof_without_regenerating_reply(repo, clock, monkeypatch) -> None:
    eng = make_engine(repo, clock, builder=["first", "second"], supervisor=[ok("continue"), DONE])
    assert run("run", "--background", "--confirm-each", "--repo", str(repo)) == 2
    eng.confirm = cli.confirm_each(eng.sd)

    def closed(*_):
        raise EOFError

    monkeypatch.setattr("builtins.input", closed)
    eng.kickoff("go")
    assert eng.run() == 3 and "continue" in eng.sd.unsent.read_text()
    assert len(eng.backends["builder"].sent) == 1
    eng.confirm = None
    assert eng.run() == 3
    monkeypatch.setattr("builtins.input", lambda *_: "")
    eng.confirm = cli.confirm_each(eng.sd)
    assert eng.run() == 0
    assert "continue" in eng.backends["builder"].sent[1] and len(eng.backends["supervisor"].sent) == 2


@pytest.mark.parametrize("cap", ["nan", "+inf", "-inf"])
def test_cost_cap_requires_finite_value(tmp_path, cap) -> None:
    cfg = tmp_path / "bridge.toml"
    cfg.write_text(f"version = 1\n[budget]\nmax_cost_usd = {cap}\n")
    with pytest.raises(ConfigError, match="budget.max_cost_usd"):
        load_config(cfg)


@pytest.mark.parametrize("outcome", ["exit", "phase", "success"])
def test_smoke_exit_and_phase_checks_use_only_a_stub(tmp_path, outcome) -> None:
    stub = tmp_path / "bridge-stub"
    stub.write_text(f"#!{sys.executable}\n"
                    "import json, os, sys\nfrom pathlib import Path\n"
                    "action, *args = sys.argv[1:]\n"
                    "path = Path(args[args.index('--repo') + 1]) / 'fixture-phase'\n"
                    "if action == 'status': print(json.dumps({'phase': path.read_text()})); sys.exit(0)\n"
                    f"path.write_text({{'new': {'IDLE' if outcome == 'phase' else 'INTERVIEW'!r}, 'say': 'PLAN_REVIEW', 'approve': 'COMPLETE'}}[action])\n"
                    f"sys.exit({{'new': {2 if outcome == 'exit' else 3}, 'say': 3, 'approve': 0}}[action])\n")
    stub.chmod(0o700)
    env = dict(os.environ, HOME=str(tmp_path), TMPDIR=str(tmp_path), AGENT_BRIDGE_SMOKE_BIN=str(stub), AGENT_BRIDGE_SMOKE_PYTHON=sys.executable)
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(["/bin/bash", "scripts/smoke.sh", "opencode"], cwd=project, env=env, capture_output=True, text=True)
    assert "XDG_STATE_HOME=" in result.stdout
    if outcome == "success":
        assert result.returncode == 0
    else:
        assert result.returncode == 1 and f"expected {outcome}" in result.stderr


def test_weakening_checks_actual_changed_lines_and_successive_versions(repo, clock) -> None:
    eng = adopt(repo, clock, builder=[], supervisor=[])
    path = eng.cfg.project.prd
    initial = "## Phase 1 - Sample\nOutline\n\n### Exit criteria\n- Keep rows stable.\n"
    path.write_text(initial)
    lowered = initial.replace("Keep rows stable.", "Keep most rows stable.")
    assert contract.assess(eng.cfg, [Edit("docs/PRD.md", initial.strip(), lowered.strip())], False).weakens
    added = initial.strip() + "\n- Match the sample exactly."
    first = Edit("docs/PRD.md", initial.strip(), added)
    assert not contract.assess(eng.cfg, [first], True).weakens
    second = Edit("docs/PRD.md", "- Match the sample exactly.", "- Match most of the sample.")
    assert contract.assess(eng.cfg, [first, second], True).weakens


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


def test_engine_port_only_edit_preserves_roles_and_sessions(repo, clock, fakes) -> None:
    eng = adopt(repo, clock, planner=[], builder=[], supervisor=[], toml="[builder]\nengine = 'opencode'\n[opencode]\nport = 4010\n")
    eng.st.sessions["builder"] = {"id": "old", "closed": False}
    eng.save()
    app = app_for(repo)
    app.act_engines()
    form = app.modals[-1]
    next(field for field in form.fields if getattr(field, "label", "") == "opencode port").edit.text = "4113"
    form.buttons[0].action(form, app)
    assert "4113" in app.runner.jobs[-1].argv
    assert run("engines", "--port", "4113", "--repo", str(repo)) == 0
    cfg = load_config(eng.cfg.path)
    assert cfg.opencode.port == 4113 and cfg.roles == eng.cfg.roles
    assert State.load(eng.sd.state).sessions == eng.st.sessions


def test_dashboard_completion_toasts_read_the_job_project_state(repo, clock) -> None:
    eng = adopt(repo, clock, planner=[], builder=[], supervisor=[])
    eng.st.phase = "INTERVIEW"
    eng.save()
    app = app_for(repo)
    app.act_answer()
    form = app.modals[-1]
    form.buttons[0].action(form, app)
    answer = app.runner.jobs[-1]
    answer.code = 3
    assert "more questions" in answer.then(answer)
    eng.st.phase = "PLAN_REVIEW"
    eng.save()
    assert "plan is drafted" in answer.then(answer)
    eng.st.phase = "PLANNING"
    eng.save()
    assert answer.then(answer) is None

    app.runner.jobs.clear()
    app.act_engines()
    form = app.modals[-1]
    next(field for field in form.fields if getattr(field, "label", "") == "Builder").edit.text = "claude-code:fixture-model"
    form.buttons[0].action(form, app)
    settings = app.runner.jobs[-1]
    eng.cfg.project.prd.write_text("Owner's independent drift.\n")
    settings.code = 0
    assert "review still required" in settings.then(settings)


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
