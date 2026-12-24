"""agent-bridge: a planner, a supervisor and a builder agent, run against one repo."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BufferedReader
from pathlib import Path
from typing import Any

from agent_bridge import __version__, contract, owner, registry, runtime
from agent_bridge.backends.claude_code import neutral_dir
from agent_bridge.clock import RealClock, iso
from agent_bridge.config import CLAUDE_EFFORTS, CONFIG_NAME, ENGINES, ROLES, Config, ConfigError, format_moment, load_config, render_config_template
from agent_bridge.engine import ConfirmationUnavailable, State, StateError
from agent_bridge.journal import LOG_TAIL_BYTES, TRUNCATED_LINE, log_tail, read_events
from agent_bridge.live import format_seconds, render_event
from agent_bridge.planner import ContractEngine, PlanError
from agent_bridge.protocol import display_token
from agent_bridge.report import review_warnings, usage_lines, write_report
from agent_bridge.statedir import LockHeld, StateDir, atomic_write_json, atomic_write_text, lock_holder, read_json

EXIT_OK, EXIT_USAGE, EXIT_PAUSED = 0, 2, 3


# ------------------------------------------------------------------ helpers


def now() -> datetime:
    return RealClock().now()


def read_text_arg(value: str) -> str:
    if value.startswith("@"):
        try:
            return Path(value[1:]).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            raise runtime.UsageError(f"cannot read {value[1:]}: {e}") from None
    return value


def parse_role(value: str) -> tuple[str, str]:
    engine, sep, model = value.partition(":")
    if not sep or engine not in ENGINES or not model:
        raise runtime.UsageError(f"{value!r}: use ENGINE:MODEL with ENGINE one of {', '.join(ENGINES)}")
    return engine, model


def roles_from(a: argparse.Namespace) -> dict[str, tuple[str, str]]:
    return {role: parse_role(getattr(a, role)) for role in ROLES if getattr(a, role, None)}


def _port_available(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def pick_port(*, repo: Path, port: int | None = None) -> int:
    try:
        return registry.claim_opencode_port(repo, [port] if port is not None else range(4100, 4200),
                                            (lambda _: True) if port is not None else _port_available)
    except (OSError, ValueError) as e:
        raise runtime.UsageError(f"could not assign a port for {repo}: {e}") from e


def _project_state(repo: Path) -> StateDir:
    try:
        return StateDir(repo)
    except OSError as e:
        raise runtime.UsageError(f"cannot open project state: {e}") from e


def load_project(a: argparse.Namespace) -> tuple[Path, Config, StateDir]:
    repo = runtime.find_repo(a.repo)
    cfg = load_config(runtime.config_path(repo, a.config))
    registry.remember(repo if a.config is None else cfg.project.repo, cfg.project.name)
    return cfg.project.repo, cfg, _project_state(cfg.project.repo)


def _locked_config(path: Path, sd: StateDir) -> Config:
    """Reload after locking the repo identified by the initial config read."""
    cfg = load_config(path)
    if cfg.project.repo != sd.repo:
        raise runtime.UsageError(f"{path}: project.repo changed while starting the command; retry")
    return cfg


def positive_loop_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if count <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def run_mode(a: argparse.Namespace, default_forever: bool = True) -> int | None:
    """Exchanges to run: None means forever."""
    if getattr(a, "loop", None):
        return a.loop
    if getattr(a, "forever", False) or default_forever:
        return None
    return 1


def background_run_argv(a: argparse.Namespace, repo: Path, cfg: Config) -> list[str]:
    exchanges = run_mode(a)
    mode = ["--forever"] if exchanges is None else ["--loop", str(exchanges)]
    return ["run", *mode, "--repo", str(repo), "--config", str(cfg.path)]


def read_answers() -> str:
    print("\nYour answers (finish with an empty line; an empty answer means: use your recommendations):")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not line.strip():
            break
        lines.append(line)
    return "\n".join(lines) or "use your recommendations"


def ask(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def confirm_each(sd: StateDir):
    def confirm(verdict: str, reply: str) -> str | None:
        print("=" * 70 + f"\nVERDICT: {verdict}\n" + "-" * 70 + f"\n{reply}\n" + "=" * 70)
        try:
            choice = input("[enter] send   e edit   n discard > ").strip().lower()
        except EOFError as e:
            raise ConfirmationUnavailable from e
        if choice == "n":
            return None
        if choice == "e":
            draft = sd.root / "draft.md"
            atomic_write_text(draft, reply, root=sd.repo)
            subprocess.run([os.environ.get("EDITOR", "nano"), str(draft)])
            text = draft.read_text(encoding="utf-8")
            return text if text.strip() else None
        return reply

    return confirm


def converse(engine, exchanges: int | None) -> int:
    """Run, and while a terminal is attached answer the planner and approve the plan inline."""
    code = engine.run(exchanges=exchanges)
    while sys.stdin.isatty():
        if engine.st.phase == "INTERVIEW":
            exchanges = engine.answer_run_limit(exchanges)
            engine.plan_answer(read_answers())
            if exchanges == 0:
                print("Answers saved; start a new run explicitly to continue.")
                return EXIT_OK
        elif engine.st.phase == "PLAN_REVIEW":
            if not ask("\nApprove the plan and start building? [y/N] "):
                print("Not approved. Edit the files if you like, then `agent-bridge approve`.")
                return EXIT_PAUSED
            for note in engine.approve_plan():
                print(note)
        else:
            break
        code = engine.run(exchanges=exchanges)
    return code


def start(engine: ContractEngine, argv: list[str], body: Callable[[], int]) -> int:
    fatal, warnings = runtime.preflight(engine)
    for w in warnings:
        engine.j.console(f"warning: {w}")
    if fatal:
        for problem in fatal:
            engine.j.console(f"cannot start: {problem}")
        return EXIT_PAUSED if any("login" in p for p in fatal) else EXIT_USAGE
    for line in runtime.banner(engine):
        engine.j.console(line)
    return runtime.run_owned(engine, argv, body)


# ------------------------------------------------------------------ commands


def cmd_init(a: argparse.Namespace) -> int:
    repo = runtime.find_repo(a.repo)
    sd = _project_state(repo)
    with runtime.acquire_project_lock(sd, ["init"]):
        return _init_owned(a, sd)


def _init_owned(a: argparse.Namespace, sd: StateDir) -> int:
    repo = sd.repo
    path = runtime.config_path(repo, a.config)
    if path.exists():
        raise runtime.UsageError(f"{path} already exists; init never overwrites it")
    roles = roles_from(a)
    exists = lambda rel: (repo / rel).exists()  # noqa: E731
    decisions = "docs/TRADEOFFS.md" if exists("docs/TRADEOFFS.md") and not exists("docs/DECISIONS.md") else "docs/DECISIONS.md"
    uses_opencode = any(engine == "opencode" for engine, _ in roles.values())
    port = pick_port(repo=repo, port=a.port) if uses_opencode or a.port is not None else None
    text = render_config_template(
        name=a.name or repo.name,
        created=f"{now():%Y-%m-%d %H:%M}",
        decisions=decisions,
        worklog="docs/WORKLOG.md" if exists("docs/WORKLOG.md") else None,
        supervisor_rules="docs/SUPERVISOR.md" if exists("docs/SUPERVISOR.md") else None,
        roles=roles,
        opencode_port=port,
    )
    atomic_write_text(path, text, root=repo)
    cfg = load_config(path)
    registry.remember(cfg.project.repo, cfg.project.name)
    print(f"wrote {path}")
    for label, p in (("PRD", cfg.project.prd), ("rules", cfg.project.rules[0]), ("ledger", cfg.project.decisions), ("open items", cfg.project.open_items)):
        print(f"  {label:<11} {p.relative_to(repo)}: {'found' if p.exists() else 'missing'}")
    if contract.ensure_gitignore(repo, (".bridge/", ".omo/") if cfg.uses_opencode() else (".bridge/",)):
        print("added .bridge/" + (" and .omo/" if cfg.uses_opencode() else "") + " to .gitignore")
    agents = repo / "AGENTS.md"
    if not agents.exists() and not agents.is_symlink():
        print("suggestion: ln -s CLAUDE.md AGENTS.md  (opencode reads AGENTS.md; Claude Code reads CLAUDE.md)")
    if cfg.project.supervisor_rules:
        print(f"  {'supervisor':<11} {cfg.project.supervisor_rules.relative_to(repo)}: found")
    elif exists("tools/bridge.py"):
        print(
            "legacy: the old tools/bridge.py kept project rules for the supervisor in its SYSTEM and AUTONOMOUS prompts. "
            "Copy the project parts into docs/SUPERVISOR.md and set project.supervisor_rules (docs/MIGRATION.md section 1)."
        )
    warning = runtime.version_warning("opencode", cfg.opencode.accept) if not cfg.uses_opencode() else None
    if warning:
        print(f"warning: {warning}")
    if a.write_rules:
        before, after = runtime.rules_block_diff(cfg)
        sys.stdout.writelines(difflib.unified_diff(before.splitlines(True), after.splitlines(True), "a/CLAUDE.md", "b/CLAUDE.md"))
        atomic_write_text(cfg.project.rules[0], after, root=repo)
        print(f"\nadded the agent-bridge block to {cfg.project.rules[0].relative_to(repo)}")
    if a.adopt_legacy:
        sd.ensure()
        state = State.load(sd.state)
        for note in runtime.import_legacy(sd, cfg, state):
            print(f"legacy: {note}")
        state.save(sd.state, root=sd.control)
    print("\nnext: `agent-bridge check`, then `agent-bridge approve` to adopt the PRD and rules as the contract")
    return EXIT_OK


def cmd_new(a: argparse.Namespace) -> int:
    repo = Path(a.repo or os.getcwd()).resolve()
    repo.mkdir(parents=True, exist_ok=True)
    if runtime.Repo(repo).toplevel() != repo:
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        print(f"initialised a git repo at {repo}")
    if a.background and not a.auto_approve:
        raise runtime.UsageError("--background needs --auto-approve: otherwise the planner's interview needs you")
    idea = read_text_arg(a.idea)
    sd = _project_state(repo)
    argv = ["new", idea[:60]]
    with runtime.acquire_project_lock(sd, argv):
        cfg = _init_new_project(a, sd)
        engine = runtime.build_engine(cfg, sd)
        engine.plan_new(idea, auto_approve=a.auto_approve)
        if not a.background:
            return start(engine, argv, lambda: converse(engine, None))
    pid = runtime.spawn_background(repo, ["run", "--forever", "--repo", str(repo), "--config", str(cfg.path)], sd)
    print(f"planning and building in the background (pid {pid}); watch with `agent-bridge logs -f`")
    return EXIT_OK


def _init_new_project(a: argparse.Namespace, sd: StateDir) -> Config:
    repo = sd.repo
    path = runtime.config_path(repo, a.config)
    taken = [p for p in ("docs/PRD.md", "CLAUDE.md", "docs/DECISIONS.md", "docs/OPEN.md") if (repo / p).exists()] + ([path.name] if path.exists() else [])
    if taken:
        raise runtime.UsageError(f"{', '.join(taken)} already exist; adopt them with `init` and `approve`, or change them with `decide`")
    roles = roles_from(a)
    port = pick_port(repo=repo, port=a.port) if a.port is not None or any(e == "opencode" for e, _ in roles.values()) else None
    atomic_write_text(path, render_config_template(name=a.name or repo.name, created=f"{now():%Y-%m-%d %H:%M}", roles=roles, opencode_port=port), root=repo)
    cfg = load_config(path)
    registry.remember(cfg.project.repo, cfg.project.name)
    contract.ensure_gitignore(repo, (".bridge/", ".omo/") if cfg.uses_opencode() else (".bridge/",))
    return cfg


def cmd_approve(a: argparse.Namespace) -> int:
    if a.reject and a.ids:
        raise runtime.UsageError("--reject cannot be combined with positional approval IDs")
    ids = list(a.ids or []) + ([a.reject] if a.reject else [])
    if a.reapprove and (ids or a.done):
        raise runtime.UsageError("--reapprove cannot be combined with plan-change IDs, --reject or --done")
    if a.done and ids:
        raise runtime.UsageError("--done records phases; settle plan changes in a separate approve")
    repo, cfg, sd = load_project(a)
    argv = ["approve", "--done", *a.done] if a.done else ["approve", *ids]
    try:
        lock = runtime.acquire_project_lock(sd, argv)
    except LockHeld as held:
        pid = held.info.get("pid", "?")
        if ids:
            sd.inbox_put("approve", {"ids": ids, "reject": bool(a.reject), "reason": a.reason or ""}, iso(now()))
            print(f"queued for the running bridge (pid {pid}); applied at its next step boundary")
            return EXIT_OK
        action = "recording phases" if a.done else "approving the plan"
        raise runtime.UsageError(f"a bridge is running (pid {pid}); stop it before {action}") from None
    with lock:
        cfg = _locked_config(cfg.path, sd)
        engine = runtime.build_engine(cfg, sd, live=not (a.done or ids))
        if a.done:
            for line in engine.record_done(a.done, reason=a.reason or ""):
                print(line)
            return EXIT_OK
        if ids:
            results = engine.settle_changes(ids, reject=bool(a.reject), reason=a.reason or "")
            for result in results:
                print(result.message)
            return EXIT_PAUSED if any(result.outcome == "refused" for result in results) else EXIT_OK
        code = _approve_contract(a, engine)
    if a.background and not a.no_run and code == EXIT_OK:
        pid = runtime.spawn_background(repo, background_run_argv(a, repo, cfg), sd)
        print(f"running in the background (pid {pid})")
    return EXIT_OK if code is None else code


def _approve_contract(a: argparse.Namespace, engine: ContractEngine) -> int | None:
    """Approve under ownership; None means there was no approval to act on."""
    st = engine.st
    if a.reapprove and st.contract is None:
        raise runtime.UsageError("there is no contract to re-approve; use `agent-bridge approve` for initial approval")
    if st.contract is None and st.planning and st.planning.get("stage") != "approved" and st.phase != "PLAN_REVIEW":
        raise runtime.UsageError(
            f"the planner has not finished ({st.phase}); `agent-bridge run` continues the planning, or answer it with "
            f"`agent-bridge say`. The last check failures are in {engine.sd.plan / 'errors.md'}"
        )
    if st.phase == "PLAN_REVIEW":
        def approve_and_run() -> int:
            for note in engine.approve_plan():
                print(note)
            return EXIT_OK if a.no_run or a.background else converse(engine, run_mode(a))

        return start(engine, ["approve"], approve_and_run)
    if st.contract is None:
        def adopt() -> int:
            for note in engine.approve_plan(adopt=True):
                print(note)
            if a.no_run or a.background or st.phase not in ("BUILDER_TURN", "SUPERVISOR_TURN", "WAITING"):
                print("contract adopted; start with `agent-bridge run --kickoff \"...\" --forever`")
                return EXIT_OK
            return engine.run(exchanges=run_mode(a))

        return start(engine, ["approve", "--adopt"], adopt)
    changed = contract.drifted(engine.cfg, st.contract.get("hashes", {}))
    if changed:
        builder_drift = set(st.contract.get("drift", []))
        print("Contract files changed since approval:")
        for name in changed:
            print(f"  {name}" + (" (change observed during a builder turn)" if name in builder_drift else ""))
        if a.reapprove:
            for note in engine.reapprove_contract():
                print(note)
        else:
            print("Review these files, then run `agent-bridge approve --reapprove` to accept them.")
    waiting = engine.waiting_changes()
    if waiting:
        print("plan changes waiting for you (approve by id, or --reject ID --reason ...):")
        for c in waiting:
            print(f"  {c['id']} {c['title']} (affects {', '.join(display_token(t) for t in c['affects'])}; diff {c['diff']})")
    elif not changed:
        print("nothing to approve: the contract is approved and unchanged")
    return (EXIT_OK if a.reapprove else EXIT_PAUSED) if changed else None


def cmd_decide(a: argparse.Namespace) -> int:
    repo, cfg, sd = load_project(a)
    doc = Path(a.doc).resolve()
    try:
        text = doc.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        raise runtime.UsageError(f"cannot read decisions document {doc}: {e}") from None
    argv = ["decide", str(doc)]
    try:
        lock = runtime.acquire_project_lock(sd, argv)
    except LockHeld as held:
        sd.inbox_put("decide", {"doc": str(doc), "text": text, "auto_approve": a.auto_approve}, iso(now()))
        print(f"queued for the running bridge (pid {held.info.get('pid', '?')}); the planner takes it at the next step boundary")
        return EXIT_OK
    with lock:
        cfg = _locked_config(cfg.path, sd)
        engine = runtime.build_engine(cfg, sd)
        if engine.st.contract is None:
            raise runtime.UsageError("there is no approved contract yet; `agent-bridge approve` first")
        engine.decide(doc, auto_approve=a.auto_approve, text=text)
        if a.no_run:
            print("decisions queued; `agent-bridge run --forever` applies them")
            return EXIT_OK
        if not a.background:
            return start(engine, argv, lambda: converse(engine, run_mode(a)))
    pid = runtime.spawn_background(repo, background_run_argv(a, repo, cfg), sd)
    print(f"applying the decisions and running in the background (pid {pid})")
    return EXIT_OK


def cmd_run(a: argparse.Namespace) -> int:
    if a.background and a.confirm_each:
        raise runtime.UsageError("--confirm-each needs owner input and cannot be combined with --background")
    repo, cfg, sd = load_project(a)
    if a.background:
        limit = run_mode(a, default_forever=False)
        mode = ["--forever"] if limit is None else ["--loop", str(limit)]
        argv = ["run", *mode, "--repo", str(repo), "--config", str(cfg.path)]
        if a.kickoff:
            kickoff = "@" + str(Path(a.kickoff[1:]).resolve()) if a.kickoff.startswith("@") else a.kickoff
            argv += ["--kickoff=" + kickoff]
        if a.new_builder:
            argv.append("--new-builder")
        if a.new_supervisor:
            argv.append("--new-supervisor")
        pid = runtime.spawn_background(repo, argv, sd)
        print(f"running in the background (pid {pid}); watch with `agent-bridge logs -f`, stop with `agent-bridge stop`")
        return EXIT_OK
    argv = a._argv or ["run"]
    with runtime.acquire_project_lock(sd, argv):
        cfg = _locked_config(cfg.path, sd)
        engine = runtime.build_engine(cfg, sd, echo=not runtime.in_background(), confirm=confirm_each(sd) if a.confirm_each else None)
        if a.kickoff and engine.st.contract is None and engine.can_run():
            raise PlanError("approve a contract before kicking off builder work; saved planning was left unchanged")

        def body() -> int:
            if not engine.can_run():
                return engine.run()
            if a.new_supervisor:
                engine.st.rotate["supervisor"] = "--new-supervisor"
            if a.new_builder:
                engine.st.rotate["builder"] = "--new-builder"
            if a.kickoff:
                engine.kickoff(read_text_arg(a.kickoff))
            engine.save()
            return converse(engine, run_mode(a, default_forever=False))

        return start(engine, argv, body)


def cmd_status(a: argparse.Namespace) -> int:
    repo, cfg, sd = load_project(a)
    info = status_info(cfg, sd)
    if a.json:
        print(json.dumps(info, indent=2, default=str))
    else:
        print(format_status(info))
    return EXIT_OK


def status_info(cfg, sd: StateDir) -> dict[str, Any]:
    st = State.load(sd.state)
    holder = lock_holder(sd.lock)
    events = read_events(sd.events, tail_bytes=4_000_000)
    open_turn = None
    for e in events:
        if e["kind"] == "turn_start":
            open_turn = e
        elif e["kind"] in ("turn_end", "turn_error") and open_turn and e.get("role") == open_turn.get("role"):
            open_turn = None
    last_launch = st.last_launch or next((e["ts"] for e in reversed(events) if e.get("kind") == "launch"), None)
    warnings = review_warnings(sd.review_log, last_launch)
    backends = runtime._factory(cfg, sd)
    roles = {}
    for role in ROLES:
        b = backends[role]
        session = (st.sessions.get(role) or {})
        roles[role] = {
            "engine": b.engine,
            "model": b.cfg.engine_model(),
            "read_only": b.capabilities().read_only,
            "write_guard": b.capabilities().write_guard,
            "session": None if session.get("closed") else session.get("id"),
        }
    waiting = [c for c in sd.plan_changes(st.blocked) if c.get("status") == "awaiting"]
    drift = contract.drifted(cfg, st.contract.get("hashes", {})) if st.contract else []
    t = now()
    turn = None
    if open_turn and holder:
        started = datetime.fromisoformat(open_turn["ts"])
        # Heartbeats ("no output for 30 minutes") are not activity.
        last = datetime.fromisoformat(next(e["ts"] for e in reversed(events) if e.get("type") != "status"))
        turn = {"role": open_turn.get("role"), "running_s": (t - started).total_seconds(), "last_event_s": (t - last).total_seconds()}
    return {
        "project": cfg.project.name,
        "repo": str(cfg.project.repo),
        "running": holder,
        "phase": st.phase,
        "exchange": st.exchange,
        "pause": st.pause,
        "wait": (st.wait or {}).get("active"),
        "sleep": st.sleep,
        "turn": turn,
        "last_verdict": st.last_verdict,
        "roles": roles,
        "contract": {"approved_at": st.contract.get("approved_at"), "by": st.contract.get("by"), "drift": drift} if st.contract else None,
        "waiting_changes": [{"id": c["id"], "title": c["title"], "affects": c["affects"]} for c in waiting],
        "paused_phases": st.blocked.get("phases", {}),
        "owner_queue": len(st.owner_queue) + len(sd.inbox_peek()),
        "decisions_needed": (st.review or {}).get("decisions", []),
        "unchanged_streak": st.counters.get("unchanged", 0),
        "max_unchanged": cfg.budget.max_unchanged_exchanges,
        "warnings_since_launch": [f"{ts} {title}" for ts, title in warnings],
        "warnings_cutoff_known": last_launch is not None,
        "phases_done": st.phases_done,
        "usage": st.usage,
        "max_cost_usd": cfg.budget.max_cost_usd,
    }


def format_status(i: dict[str, Any]) -> str:
    out = [f"agent-bridge status: {i['project']} ({i['repo']})"]
    run = i["running"]
    out.append(f"running:      {'yes, pid ' + str(run.get('pid')) + ' since ' + str(run.get('started')) if run else 'no'}")
    state = f"{i['phase']} (exchange {i['exchange']})"
    if i["pause"]:
        state += f"; paused ({i['pause']['reason']}): {i['pause']['detail']}"
    if i["wait"]:
        w = i["wait"]
        spec = w["spec"]
        state += f"; waiting: {spec['kind']} {spec['target']} (asked by the {w['source']}; ends by {w['deadline']})"
    if i["sleep"]:
        state += f"; sleeping until {i['sleep']['until']} ({i['sleep']['reason']})"
    out.append(f"state:        {state}")
    if i["turn"]:
        t = i["turn"]
        out.append(f"turn:         {t['role']} running for {format_seconds(t['running_s'])}; last event {format_seconds(t['last_event_s'])} ago")
    if i["last_verdict"]:
        out.append(f"last verdict: (exchange {i['last_verdict']['exchange']}) {i['last_verdict']['text']}")
    for role, r in i["roles"].items():
        out.append(f"{role + ':':<13} {r['engine']} {r['model']}; read-only: {r['read_only']}; session {r['session'] or '(new on the next turn)'}")
    c = i["contract"]
    out.append(f"contract:     {'approved ' + str(c['approved_at']) + ' by ' + str(c['by']) if c else 'not approved'}" + (f"; changed since: {', '.join(c['drift'])}" if c and c["drift"] else ""))
    for w in i["waiting_changes"]:
        out.append(f"waiting:      {w['id']} {w['title']} (blocks {', '.join(display_token(t) for t in w['affects'])})")
    for token, reason in i["paused_phases"].items():
        out.append(f"paused phase: {display_token(token)} ({reason})")
    for done in i["phases_done"]:
        out.append(f"phase done:   {done['phase']} (exchange {done['exchange']})")
    if i["decisions_needed"]:
        out.append("decisions:    " + "; ".join(i["decisions_needed"]))
    out.append(f"owner queue:  {i['owner_queue']} message(s) not yet delivered")
    u = i.get("usage") or {}
    if u.get("turns"):
        cost = f"${u['cost_usd']:.2f} at API prices" if "cost_usd" in u else "cost not reported"
        cap = f" (cap per run: ${i['max_cost_usd']:.2f})" if i.get("max_cost_usd") else ""
        out.append(f"usage:        {u['turns']} turns, {cost}{cap}; on a subscription this is not what you are billed")
    out.append(f"budget:       unchanged streak {i['unchanged_streak']}/{i['max_unchanged'] or 'off'}")
    warnings = i["warnings_since_launch"]
    scope = "since the last launch" if i.get("warnings_cutoff_known") else "retained (last launch unknown)"
    out.append(f"warnings:     {len(warnings)} {scope}" + ("".join(f"\n  - {w}" for w in warnings[-5:]) if warnings else ""))
    return "\n".join(out)


def cmd_stop(a: argparse.Namespace) -> int:
    _, _, sd = load_project(a)
    holder = lock_holder(sd.lock)
    if not holder:
        print("no bridge is running on this repo; nothing to stop")
        return EXIT_OK
    sd.request_stop(now=a.now)
    how = "aborts the running turn and stops" if a.now else "stops at the next step boundary (the running turn finishes first)"
    print(f"STOP requested: the bridge (pid {holder.get('pid')}) {how}; any unsent message is saved to {sd.unsent}")
    return EXIT_OK


def cmd_pin(a: argparse.Namespace) -> int:
    _, cfg, sd = load_project(a)
    try:
        lock = runtime.acquire_project_lock(sd, ["pin"])
    except LockHeld as held:
        raise runtime.UsageError(f"a bridge is running (pid {held.info.get('pid', '?')}); stop it before changing sessions") from None
    with lock:
        return _pin_owned(a, _locked_config(cfg.path, sd), sd)


def _pin_owned(a: argparse.Namespace, cfg: Config, sd: StateDir) -> int:
    repo = sd.repo
    sd.ensure()
    st = State.load(sd.state)
    backends = runtime._factory(cfg, sd)
    changed = False
    for role in ROLES:
        if getattr(a, f"new_{role}"):
            info = st.sessions.get(role) or {}
            st.sessions[role] = {**info, "closed": True}
            if role == "builder" and info.get("id"):
                st.rotate[role] = "the owner requested a fresh builder via pin"
            else:
                st.rotate.pop(role, None)
            print(f"{role}: the next turn starts a fresh session")
            changed = True
        sid = getattr(a, role)
        if not sid:
            continue
        backend = backends[role]
        directory = backend.session_directory(sid)
        expected = {str(repo)}
        if backend.engine == "claude-code" and role != "builder":
            expected.add(str(neutral_dir(cfg.project.name, repo, role)))
        if directory is None and not a.force:
            raise runtime.UsageError(f"{role}: cannot find session {sid} to check that it belongs to {repo}; pass --force to pin it anyway")
        if directory is not None and directory not in expected:
            raise runtime.UsageError(f"{role}: session {sid} belongs to {directory}, not this repo; refusing to pin it")
        st.sessions[role] = {"engine": backend.engine, "id": sid, "started": iso(now()), "closed": False, "adopted": True, "needs_role": role == "supervisor"}
        st.rotate.pop(role, None)  # queued for the previous session; it would retire this one
        registry = read_json(sd.sessions, default=[]) or []
        registry.append({"role": role, "engine": backend.engine, "id": sid, "title": "(pinned)", "directory": directory, "created": iso(now()), "retired": None, "adopted": True})
        atomic_write_json(sd.sessions, registry, root=sd.repo)
        print(f"{role}: pinned {sid}" + (f" ({directory})" if directory else " (not verified: --force)"))
        if backend.engine == "opencode":
            print("  note: a session created in the opencode TUI lacks the question deny that `opencode run` adds; the bridge's question polling still catches questions")
        changed = True
    if changed:
        st.save(sd.state, root=sd.control)
    else:
        print("nothing to do: pass --builder ID, --supervisor ID, --planner ID or --new-<role>")
    return EXIT_OK


def cmd_say(a: argparse.Namespace) -> int:
    _, cfg, sd = load_project(a)
    text = read_text_arg(a.message)
    argv = ["say", "(answers)"]
    payload = {"text": text, "to": a.to}
    try:
        lock = runtime.acquire_project_lock(sd, argv)
    except LockHeld as held:
        sd.inbox_put("say", payload, iso(now()))
        print(f"queued for the running bridge (pid {held.info.get('pid', '?')}): delivered at the next step boundary; it ends a wait")
        return EXIT_OK
    with lock:
        engine = runtime.build_engine(_locked_config(cfg.path, sd), sd)
        if engine.awaiting_answers():
            exchanges = engine.answer_run_limit()
            engine.plan_answer(text)
            if exchanges == 0:
                print("Answers saved; start a new run explicitly to continue.")
                return EXIT_OK
            return start(engine, argv, lambda: converse(engine, exchanges))
        sd.inbox_put("say", payload, iso(now()))
    print("queued: delivered when the bridge next runs (`agent-bridge run --forever`)")
    return EXIT_OK


def cmd_review(a: argparse.Namespace) -> int:
    repo, cfg, sd = load_project(a)
    sd.ensure()
    found = owner.collect(cfg.project.decisions, [cfg.project.open_items], sd.plan_changes(State.load(sd.state).blocked))
    text = owner.render_todo(cfg.project.name, repo, found, now())
    atomic_write_text(sd.owner_todo, text, root=repo)
    print(text)
    if a.template:
        target = repo / a.template
        if target.exists():
            raise runtime.UsageError(f"{target} exists; review never overwrites it")
        atomic_write_text(target, owner.review_template(repo, found, now()), root=repo)
        print(f"wrote {target}: write your decisions, then `agent-bridge decide {a.template}`")
    return EXIT_OK


def cmd_usage(a: argparse.Namespace) -> int:
    _, _, sd = load_project(a)
    st = State.load(sd.state)
    if a.json:
        print(json.dumps(st.usage, indent=2))
    else:
        print("\n".join(usage_lines(st.usage, open_sessions=open_sessions(st))))
    return EXIT_OK


def open_sessions(st: State) -> set[str]:
    return {s["id"] for s in st.sessions.values() if s.get("id") and not s.get("closed")}


def cmd_report(a: argparse.Namespace) -> int:
    repo, cfg, sd = load_project(a)
    sd.ensure()
    path = write_report(cfg, sd, State.load(sd.state), now=now(), out=Path(os.path.abspath(a.out)) if a.out else None)
    print(f"wrote {path}")
    return EXIT_OK


def _role_text(engine: str, model: str, role: str) -> str:
    from agent_bridge.config import RoleConfig

    return f"{engine} {RoleConfig(role, engine, model, None, 1).engine_model()}"


def _effort_text(variant: str | None) -> str:
    if variant is None:
        return "default"
    return variant if variant.isprintable() else repr(variant)


@dataclass(frozen=True, slots=True)
class _EngineChanges:
    models: dict[str, tuple[str, str]]
    efforts: dict[str, str | None]
    port: int | None


def cmd_engines(a: argparse.Namespace) -> int:
    _, cfg, sd = load_project(a)
    efforts: dict[str, str | None] = {}
    for role in ROLES:
        value: str | None = getattr(a, f"{role}_effort", None)
        if value is not None:
            if not value.strip() or "\x00" in value:
                raise runtime.UsageError(f"--{role}-effort: expected a non-empty effort name or 'default'")
            efforts[role] = None if value == "default" else value
    wanted = _EngineChanges(roles_from(a), efforts, a.port)
    if not (wanted.models or wanted.efforts or wanted.port is not None):
        for role in ROLES:
            r = cfg.role(role)
            print(f"{role + ':':<12} {r.engine} {r.engine_model()}" + (f" (effort {_effort_text(r.variant)})" if r.variant else ""))
        if cfg.opencode.port:
            print(f"{'opencode:':<12} port {cfg.opencode.port}")
        print("\nchange with, for example: agent-bridge engines --builder opencode:anthropic/claude-opus-5-5   (UI: e)")
        return EXIT_OK
    try:
        lock = runtime.acquire_project_lock(sd, ["engines"])
    except LockHeld as held:
        raise runtime.UsageError(f"a bridge is running (pid {held.info.get('pid', '?')}); stop it first: a run keeps the engines it started with") from None
    with lock:
        return _change_engines_owned(_locked_config(cfg.path, sd), sd, wanted)


def _change_engines_owned(cfg: Config, sd: StateDir, wanted: _EngineChanges) -> int:
    import tomllib

    from agent_bridge.config import config_from_dict, rewrite_roles

    changed = {role: em for role, em in wanted.models.items() if _role_text(*em, role) != _role_text(cfg.role(role).engine, cfg.role(role).model, role)}
    efforts = {role: variant for role, variant in wanted.efforts.items() if role in changed or cfg.role(role).variant != variant}
    port_change = wanted.port is not None and wanted.port != cfg.opencode.port
    if not (changed or efforts or port_change):
        print("nothing to change: those roles already use the requested settings")
        return EXIT_OK
    after = {r: changed.get(r, (cfg.role(r).engine, cfg.role(r).model)) for r in ROLES}
    uses_opencode = any(engine == "opencode" for engine, _ in after.values())
    chosen_port = wanted.port if port_change else (pick_port(repo=sd.repo) if uses_opencode and not cfg.opencode.port else None)
    text = rewrite_roles(cfg.path.read_text(encoding="utf-8"), changed, efforts=efforts, opencode_port=chosen_port)
    try:
        new_cfg = config_from_dict(tomllib.loads(text), cfg.path)
    except tomllib.TOMLDecodeError as e:
        raise runtime.UsageError(f"could not rewrite {cfg.path.name}: {e}; edit it by hand") from None
    for role, (engine, model) in changed.items():
        if _role_text(new_cfg.role(role).engine, new_cfg.role(role).model, role) != _role_text(engine, model, role):
            raise runtime.UsageError(f"could not rewrite [{role}] in {cfg.path.name}; edit it by hand")
    for role, variant in efforts.items():
        if new_cfg.role(role).variant != variant:
            raise runtime.UsageError(f"could not rewrite [{role}] variant in {cfg.path.name}; edit it by hand")
    st = State.load(sd.state)
    drift_before = contract.drifted(cfg, st.contract.get("hashes", {})) if st.contract else []
    if chosen_port is not None and port_change:
        pick_port(repo=sd.repo, port=chosen_port)
    atomic_write_text(cfg.path, text, root=sd.repo)
    for role, (engine, _) in changed.items():
        info = st.sessions.get(role) or {}
        if info.get("id") and info.get("engine") != engine and not info.get("closed"):
            st.sessions[role] = {**info, "closed": True}
    st.save(sd.state, root=sd.control)
    summaries: list[str] = []
    for role in ROLES:
        parts: list[str] = []
        old, new = cfg.role(role), new_cfg.role(role)
        if role in changed:
            parts.append(f"{_role_text(old.engine, old.model, role)} -> {_role_text(new.engine, new.model, role)}")
        if old.variant != new.variant:
            parts.append(f"effort {_effort_text(old.variant)} -> {_effort_text(new.variant)}")
        if parts:
            summaries.append(f"{role}: {', '.join(parts)}")
    if chosen_port is not None:
        summaries.append(f"opencode port {cfg.opencode.port or 'unset'} -> {chosen_port}")
    summary = "; ".join(summaries)
    print(f"changed {summary}")
    if st.contract:
        if drift_before:
            print(f"the contract also changed elsewhere since its approval ({', '.join(drift_before)}): review it, then `agent-bridge approve --reapprove`")
        else:
            engine = runtime.build_engine(new_cfg, sd, live=False, echo=False)
            for line in engine.reapprove_contract(title="Engines changed by the owner", reason=f"Engines: {summary}.", via="agent-bridge engines"):
                print(line)
    for role in changed:
        backend = runtime._factory(new_cfg, sd)[role]
        try:
            backend.version_check()
        except Exception as e:  # noqa: BLE001 - reported for the owner, not fatal here
            print(f"warning: {role}: {e}")
    print("roles whose engine changed start a fresh session on the next turn; `agent-bridge check` verifies the setup")
    return EXIT_OK


def _when(value: str, flag: str) -> str:
    """bridge.toml text for a time: "HH:MM" is the next time the clock reads it; a date and time is kept."""
    from agent_bridge.config import parse_local_datetime

    text = value.strip()
    if m := re.fullmatch(r"(\d{1,2}):(\d{2})", text):
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour > 23 or minute > 59:
            raise runtime.UsageError(f"{flag}: {value!r} is not a time of day")
        current = now()
        moment = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if moment <= current:
            moment += timedelta(days=1)
        return f"{moment:%Y-%m-%d %H:%M}"
    try:
        moment = parse_local_datetime(text)
    except ValueError:
        raise runtime.UsageError(f'{flag}: {value!r} is not a time; use "04:00" or "2026-12-02 04:00"') from None
    if datetime.fromisoformat(text).tzinfo is not None:
        return text
    return f"{moment:%Y-%m-%d %H:%M}" + (f":{moment:%S}" if moment.second else "")


def schedule_lines(cfg: Config) -> list[str]:
    stop = cfg.budget.stop_at
    lines = [f"{'stop at:':<12} {format_moment(stop) if stop else 'not set (runs until PROJECT COMPLETE or a pause)'}"]
    for role in ROLES:
        b = cfg.role(role)
        lines.append(f"{role + ':':<12} {b.engine} {b.engine_model()}" + (f" (effort {_effort_text(b.variant)})" if b.variant else ""))
        if after := cfg.switches.get(role):
            r = after.role
            lines.append(f"{'  from':<12} {format_moment(after.at)}: {r.engine} {r.engine_model()}" + (f" (effort {_effort_text(r.variant)})" if r.variant else ""))
    return lines


def _switch_flags(a: argparse.Namespace, role: str) -> tuple[str | None, str | None, str | None]:
    return getattr(a, f"{role}_switch_at"), getattr(a, f"{role}_switch_to"), getattr(a, f"{role}_switch_effort")


def cmd_schedule(a: argparse.Namespace) -> int:
    _, cfg, sd = load_project(a)
    changing = a.stop_at is not None
    for role in ROLES:
        setting = any(v is not None for v in _switch_flags(a, role))
        removing = getattr(a, f"no_{role}_switch")
        if setting and removing:
            raise runtime.UsageError(f"--no-{role}-switch cannot be combined with the other --{role}-switch flags")
        changing = changing or setting or removing
    if not changing:
        for line in schedule_lines(cfg):
            print(line)
        print('\nchange with, for example: agent-bridge schedule --stop-at 04:00 --supervisor-switch-at 04:00 --supervisor-switch-to opencode:openai/astra   (UI: t)')
        return EXIT_OK
    try:
        lock = runtime.acquire_project_lock(sd, ["schedule"])
    except LockHeld as held:
        raise runtime.UsageError(f"a bridge is running (pid {held.info.get('pid', '?')}); stop it first: a run reads bridge.toml only when it starts") from None
    with lock:
        return _change_schedule_owned(_locked_config(cfg.path, sd), sd, a)


def _change_schedule_owned(cfg: Config, sd: StateDir, a: argparse.Namespace) -> int:
    import tomllib

    from agent_bridge.config import config_from_dict, rewrite_schedule, set_opencode_port

    original = cfg.path.read_text(encoding="utf-8")
    stop: str | None | bool = False
    if a.stop_at is not None:
        stop = None if a.stop_at.strip().lower() in ("", "none", "off") else _when(a.stop_at, "--stop-at")
    switches: dict[str, dict[str, str | None] | None] = {}
    needs_port = False
    for role in ROLES:
        switch_at, switch_to, switch_effort = _switch_flags(a, role)
        if getattr(a, f"no_{role}_switch"):
            switches[role] = None
            continue
        if switch_at is None and switch_to is None and switch_effort is None:
            continue
        current = cfg.switches.get(role)
        at = _when(switch_at, f"--{role}-switch-at") if switch_at is not None else (format_moment(current.at) if current else None)
        if switch_to is not None:
            engine, sep, model = switch_to.partition(":")
            if not sep or engine not in ENGINES or not model.strip():
                raise runtime.UsageError(f"--{role}-switch-to: write ENGINE:MODEL, with ENGINE one of {', '.join(ENGINES)}")
            model = model.strip()
        elif current:
            engine, model = current.role.engine, current.role.model
        else:
            engine = model = ""
        if at is None or not model:
            raise runtime.UsageError(f"a new {role} switch needs both --{role}-switch-at and --{role}-switch-to")
        if switch_effort is not None:
            variant = None if switch_effort == "default" else switch_effort
        else:
            variant = current.role.variant if current and (current.role.engine, current.role.model) == (engine, model) else None
        switches[role] = {"at": at, "engine": engine, "model": model, "variant": variant}
        needs_port = needs_port or engine == "opencode"
    port = pick_port(repo=sd.repo) if needs_port and cfg.opencode.port is None else None
    text = rewrite_schedule(original, stop_at=stop, switches=switches)
    if port is not None:
        text = set_opencode_port(text, port)
    try:
        new_cfg = config_from_dict(tomllib.loads(text), cfg.path)
    except tomllib.TOMLDecodeError as e:
        raise runtime.UsageError(f"could not rewrite {cfg.path.name}: {e}; edit it by hand") from None
    except ConfigError as e:
        raise runtime.UsageError("; ".join(e.problems)) from None
    if schedule_lines(new_cfg) == schedule_lines(cfg) and new_cfg.opencode.port == cfg.opencode.port:
        print("nothing to change: the schedule is already set that way")
        return EXIT_OK
    st = State.load(sd.state)
    drift_before = contract.drifted(cfg, st.contract.get("hashes", {})) if st.contract else []
    atomic_write_text(cfg.path, text, root=sd.repo)
    for line in schedule_lines(new_cfg):
        print(line)
    if port is not None:
        print(f"{'opencode:':<12} port {port}")
    if st.contract:
        if drift_before:
            print(f"the contract also changed elsewhere since its approval ({', '.join(drift_before)}): review it, then `agent-bridge approve --reapprove`")
        else:
            engine = runtime.build_engine(new_cfg, sd, live=False, echo=False)
            summary = "; ".join(" ".join(line.split()) for line in schedule_lines(new_cfg))
            for line in engine.reapprove_contract(title="Schedule changed by the owner", reason=f"Schedule: {summary}.", via="agent-bridge schedule"):
                print(line)
    return EXIT_OK


def cmd_ui(a: argparse.Namespace) -> int:
    if a.config is not None:
        raise runtime.UsageError("ui discovers bridge.toml in the selected project; --config is supported by the CLI commands only")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise runtime.UsageError("the UI needs a terminal; scripts use the subcommands (`agent-bridge --help`)")
    from agent_bridge.tui.app import run_tui

    return run_tui(a.repo, show_all=a.all)


def cmd_logs(a: argparse.Namespace) -> int:
    _, _, sd = load_project(a)
    target = {"transcript": sd.loop_log, "review": sd.review_log, "console": sd.console_log, "serve": sd.serve_log, "events": sd.events}
    chosen = next((k for k in target if getattr(a, k)), None)
    path = target[chosen] if chosen is not None else sd.events
    rendered = chosen is None
    with ExitStack() as files:
        stream = _open_log(path, files)
        pending = b""
        if stream is not None:
            pending = _show_log_snapshot(stream, a, rendered=rendered)
        if a.follow:
            _follow(path, stream, pending, rendered=rendered)
    return EXIT_OK


def _open_log(path: Path, files: ExitStack) -> BufferedReader | None:
    try:
        return files.enter_context(path.open("rb"))
    except FileNotFoundError:
        return None


def _log_event(line: str) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


def _show_log_snapshot(stream: BufferedReader, a: argparse.Namespace, *, rendered: bool) -> bytes:
    """Display a snapshot and leave the stream at the exact byte where following should start."""
    if a.n == 0:
        stream.seek(0, 2)
        return b""
    data = log_tail(stream, None if rendered else a.n)
    pending = b""
    if a.follow:
        complete, newline, pending = data.rpartition(b"\n")
        data = complete + newline
    lines = data.decode("utf-8", errors="replace").splitlines()
    if rendered:
        records = [record for line in lines if (record := _log_event(line)) is not None]
        for record in records[-a.n :]:
            if text := render_event(record):
                print(text, flush=a.follow)
    elif lines:
        print("\n".join(lines[-a.n :]), flush=a.follow)
    return pending


def _follow_read(stream: BufferedReader, pending: bytes, *, rendered: bool) -> bytes:
    if os.fstat(stream.fileno()).st_size < stream.tell():
        stream.seek(0)
        pending = b""
    stop = os.fstat(stream.fileno()).st_size
    while stream.tell() < stop and (data := stream.read(min(65536, stop - stream.tell()))):
        lines = (pending + data).split(b"\n")
        for line in lines[:-1]:
            text = line.decode("utf-8", errors="replace").removesuffix("\r")
            if not rendered:
                print(text, flush=True)
            elif (record := _log_event(text)) is not None and (output := render_event(record)):
                print(output, flush=True)
        pending = lines[-1]
        if len(pending) > LOG_TAIL_BYTES:
            pending = TRUNCATED_LINE + pending[-(LOG_TAIL_BYTES - len(TRUNCATED_LINE)):]
    return pending


def _follow(path: Path, stream: BufferedReader | None, pending: bytes, *, rendered: bool) -> None:
    with ExitStack() as replacements:
        try:
            while True:
                time.sleep(1)
                if stream is not None:
                    try:
                        current = path.stat()
                    except FileNotFoundError:
                        current = None
                    if current is None or os.path.samestat(current, os.fstat(stream.fileno())):
                        pending = _follow_read(stream, pending, rendered=rendered)
                        continue
                    _follow_read(stream, pending, rendered=rendered)
                    stream.close()
                    replacements.close()
                    pending = b""
                stream = _open_log(path, replacements)
                if stream is not None:
                    pending = _follow_read(stream, pending, rendered=rendered)
        except KeyboardInterrupt:
            return


def push_protection(cfg, engine) -> str:
    if cfg.git_push == "allowed":
        return "allowed (owner setting)"
    remotes = [r for r in engine.repo.out("remote").split() if r]
    where = "no remote is configured, so there is nothing to push to; " if not remotes else ""
    builder = engine.backends["builder"]
    if builder.engine == "claude-code":
        how = "denied in Claude Code (permissions.deny: Bash(git push:*)), and remote refs are compared after every builder turn"
    else:
        how = "not enforceable on opencode (its claude-bridge plugin overrides denies); remote refs are compared after every builder turn"
    return f"never: {where}{how}"


def notify_summary(cfg) -> str:
    parts = []
    if cfg.notify.desktop:
        parts.append("desktop notifications" + ("" if sys.platform == "darwin" else " (macOS only: none here)"))
    if cfg.notify.command:
        parts.append(f"`{cfg.notify.command}`")
    return " and ".join(parts) + " on pauses, completion and owner questions" if parts else "off"


def cmd_check(a: argparse.Namespace) -> int:
    repo, cfg, sd = load_project(a)
    print(f"config:       {cfg.path} (valid)")
    engine = runtime.build_engine(cfg, sd, live=False, echo=False)
    fatal, warnings = runtime.preflight(engine)
    for role in ROLES:
        b = engine.backends[role]
        try:
            version = b.version_check()
        except Exception as e:  # noqa: BLE001 - reported, not raised
            version = f"unavailable ({e})"
        cap = b.capabilities()
        print(f"{role + ':':<13} {b.engine} {b.cfg.engine_model()} ({version}); read-only: {cap.read_only}")
        if cap.write_guard:
            print(f"{'writes:':<13} {cap.write_guard}")
    name, email = engine.repo.local_identity()
    print(f"git identity: {name or '(global)'} <{email or 'not set locally'}>")
    print(f"git push:     {push_protection(cfg, engine)}")
    print(f"verify:       {'`' + cfg.project.verify + '` after every builder turn' if cfg.project.verify else 'not set: the supervisor has no test run of its own (project.verify)'}")
    print(f"notify:       {notify_summary(cfg)}")
    ignored = ".bridge/" in (repo / ".gitignore").read_text() if (repo / ".gitignore").exists() else False
    print(f".gitignore:   {'ignores .bridge/' if ignored else 'does not ignore .bridge/ (init adds it)'}")
    agents = repo / "AGENTS.md"
    print(f"AGENTS.md:    {'symlink to ' + os.readlink(agents) if agents.is_symlink() else 'regular file' if agents.exists() else 'missing'}")
    for label, p in (("PRD", cfg.project.prd), *(("rules", p) for p in cfg.project.rules), ("ledger", cfg.project.decisions), ("open items", cfg.project.open_items), ("results", cfg.project.results)):
        print(f"{label + ':':<13} {p.relative_to(repo)} {'(present)' if p.exists() else '(missing)'}")
    st = engine.st
    if st.contract:
        drift = contract.drifted(cfg, st.contract.get("hashes", {}))
        print(f"contract:     approved {st.contract.get('approved_at')}" + (f"; changed since: {', '.join(drift)}" if drift else "; unchanged"))
    else:
        print("contract:     not approved")
    holder = lock_holder(sd.lock)
    print(f"running:      {'pid ' + str(holder.get('pid')) if holder else 'no'}")
    key = "set; stripped from every child" if cfg.billing_mode == "subscription" else "kept (billing.mode = api-key)"
    print(f"API key:      ANTHROPIC_API_KEY {key if os.environ.get('ANTHROPIC_API_KEY') else 'not set'}")
    for w in warnings:
        print(f"warning:      {w}")
    for f in fatal:
        print(f"PROBLEM:      {f}")
    return EXIT_OK if not fatal else (EXIT_PAUSED if any("login" in f for f in fatal) else EXIT_USAGE)


# ------------------------------------------------------------------ parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-bridge", description=__doc__, epilog="With no arguments in a terminal, agent-bridge opens its terminal UI."
    )
    parser.add_argument("--version", action="version", version=f"agent-bridge {__version__}")
    sub = parser.add_subparsers(dest="command")

    def command(name: str, func, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.add_argument("--repo", type=Path, help="the project repo (default: the current git repo)")
        p.add_argument("--config", type=Path, help=f"the config file (default: <repo>/{CONFIG_NAME})")
        p.set_defaults(func=func)
        return p

    def roles(p: argparse.ArgumentParser) -> None:
        for role in ROLES:
            p.add_argument(f"--{role}", metavar="ENGINE:MODEL", help=f"engine and model for the {role}")
        p.add_argument("--port", type=int, help="opencode server port, when a role uses opencode")

    def mode(p: argparse.ArgumentParser) -> None:
        g = p.add_mutually_exclusive_group()
        g.add_argument("--forever", action="store_true", help="run until PROJECT COMPLETE (default)")
        g.add_argument("--loop", type=positive_loop_count, metavar="N", help="run N exchanges")
        g.add_argument("--no-run", action="store_true", help="only record; do not start the loop")
        p.add_argument("--background", action="store_true", help="run detached; watch with `logs -f`")

    p = command("init", cmd_init, "write bridge.toml for an existing repo")
    roles(p)
    p.add_argument("--name", help="project name (default: the repo folder)")
    p.add_argument("--write-rules", action="store_true", help="add the agent-bridge block to CLAUDE.md (shows the diff)")
    p.add_argument("--adopt-legacy", action="store_true", help="adopt an old tools/bridge.py .bridge/ folder")

    p = command("new", cmd_new, "plan a new project with the planner, then build it")
    p.add_argument("idea", help='the idea, or @file')
    roles(p)
    p.add_argument("--name", help="project name")
    p.add_argument("--auto-approve", action="store_true", help="use the planner's recommendations and approve the plan; every choice is logged for review")
    p.add_argument("--background", action="store_true", help="with --auto-approve: plan and build detached")

    p = command("approve", cmd_approve, "approve the plan, adopt an existing contract, or settle waiting plan changes")
    p.add_argument("ids", nargs="*", metavar="PC-n", help="plan changes to approve")
    p.add_argument("--reject", metavar="PC-n", help="reject a waiting plan change")
    p.add_argument("--reapprove", action="store_true", help="explicitly accept changes to the already approved contract")
    p.add_argument("--done", action="append", metavar="PHASE", help='record a phase finished before agent-bridge as complete: 3, "Phase 3" or its heading (repeatable)')
    p.add_argument("--reason", help="why (with --reject), or the evidence (with --done)")
    mode(p)

    p = command("decide", cmd_decide, "apply an owner decisions doc (D-items and a Done when list) through the planner")
    p.add_argument("doc", help="for example docs/OWNER_REVIEW.md")
    p.add_argument("--auto-approve", action="store_true", help="answer the planner's questions with its recommendations")
    mode(p)

    p = command("run", cmd_run, "run the loop on the approved contract")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--forever", action="store_true", help="run until PROJECT COMPLETE or a pause")
    g.add_argument("--loop", type=positive_loop_count, metavar="N", help="run N exchanges (default: 1)")
    p.add_argument("--kickoff", metavar="MSG|@file", help="an owner message for the builder (the supervisor sees it too)")
    p.add_argument("--new-supervisor", action="store_true", help="start a fresh supervisor session")
    p.add_argument("--new-builder", action="store_true", help="start a fresh builder session")
    p.add_argument("--confirm-each", action="store_true", help="show each supervisor reply for send / edit / discard")
    p.add_argument("--background", action="store_true", help="run detached; watch with `logs -f`")

    p = command("status", cmd_status, "what the bridge is doing")
    p.add_argument("--json", action="store_true")

    p = command("stop", cmd_stop, "stop the running bridge at the next step boundary")
    p.add_argument("--now", action="store_true", help="abort the running turn too")

    p = command("pin", cmd_pin, "adopt a session for a role, or start fresh ones")
    for role in ROLES:
        p.add_argument(f"--{role}", metavar="SESSION_ID")
        p.add_argument(f"--new-{role}", action="store_true")
    p.add_argument("--force", action="store_true", help="pin even if the session's directory cannot be checked")

    p = command("say", cmd_say, "send an owner message (or the interview answers)")
    p.add_argument("message", help="the message, or @file")
    p.add_argument("--to", choices=("both", "builder", "supervisor"), default="both")

    p = command("review", cmd_review, "the owner to-do: decisions to review, OWNER-BLOCKED items, waiting plan changes")
    p.add_argument("--template", metavar="PATH", help="also write an OWNER_REVIEW.md skeleton")

    p = command("report", cmd_report, "write the owner-review report")
    p.add_argument("--out", help="write to this path instead of .bridge/reports/")

    p = command("logs", cmd_logs, "show the logs")
    p.add_argument("-f", "--follow", action="store_true")
    p.add_argument("-n", type=int, default=50, help="lines or events to show")
    for name in ("transcript", "review", "console", "serve", "events"):
        p.add_argument(f"--{name}", action="store_true")

    command("check", cmd_check, "check the setup without any model call")

    p = command("engines", cmd_engines, "show or change each role's engine, model and effort")
    roles(p)
    for role in ROLES:
        p.add_argument(
            f"--{role}-effort", metavar="VALUE",
            help=f"effort for the {role}: Claude Code ({', '.join(CLAUDE_EFFORTS)}) or an opencode variant; 'default' clears",
        )

    p = command("usage", cmd_usage, "turns and API-price cost for the project, the last run, each role and each session")
    p.add_argument("--json", action="store_true")

    p = command("schedule", cmd_schedule, "show or change when the run stops and when a role switches model")
    p.add_argument("--stop-at", metavar="WHEN", help='pause the run at this time: "04:00" (the next one), "2026-12-02 04:00", or none')
    for role in ROLES:
        p.add_argument(f"--{role}-switch-at", metavar="WHEN", help=f"from this time on, the {role} uses --{role}-switch-to")
        p.add_argument(f"--{role}-switch-to", metavar="ENGINE:MODEL", help=f"the {role}'s engine and model after the switch")
        p.add_argument(f"--{role}-switch-effort", metavar="VALUE", help=f"the {role}'s effort after the switch; 'default' clears")
        p.add_argument(f"--no-{role}-switch", action="store_true", help=f"remove the {role}'s switch")

    p = command("ui", cmd_ui, "the terminal UI; `agent-bridge` with no arguments opens it too")
    p.add_argument("--all", action="store_true", help="start on the list of all projects (ctrl-a)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "no_run", False) and getattr(args, "background", False):
        parser.error("--no-run cannot be combined with --background")
    args._argv = list(argv) if argv is not None else None
    if not getattr(args, "command", None):
        if sys.stdin.isatty() and sys.stdout.isatty():
            from agent_bridge.tui.app import run_tui

            return run_tui(None)
        parser.print_help()
        return EXIT_OK
    try:
        return args.func(args)
    except (runtime.UsageError, ConfigError, PlanError, StateError) as e:
        print(f"agent-bridge: {e}", file=sys.stderr)
        return EXIT_USAGE
    except LockHeld as e:
        print(f"agent-bridge: {e}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        try:
            print("\ninterrupted; the running turn was ended, the state is saved, and `agent-bridge run` resumes it", file=sys.stderr)
        except OSError:
            pass
        return 130
