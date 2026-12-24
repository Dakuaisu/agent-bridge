"""The planner role and the contract around the loop (docs/DESIGN.md section 6).

ContractEngine is the engine the CLI runs: the core loop plus the approval gate, re-planning,
owner decisions, the blocked set, SCOPE checks and contract drift.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shlex
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from agent_bridge import contract, owner, prompts
from agent_bridge.backends.base import BackendError, Reply, select_text
from agent_bridge.clock import iso
from agent_bridge.config import ROLES, Config, ConfigError, config_from_dict, load_config
from agent_bridge.engine import EXIT_OK, EXIT_PAUSED, EXIT_UNSUPPORTED, Engine, new_pending
from agent_bridge.protocol import (
    Block,
    PlannerOutput,
    SupervisorOutput,
    display_token,
    parse_planner,
    render,
    render_questions,
    scope_tokens,
)
from agent_bridge.repo import Snapshot
from agent_bridge.safe_write import atomic_write, read_file, unlink
from agent_bridge.statedir import atomic_write_json, atomic_write_text, read_record

PLAN_RETRIES = 1
MAX_AUTO_INTERVIEWS = 2
MAX_REFUSED_REPLANS = 3


class PlanError(Exception):
    pass


@dataclass(frozen=True)
class Settlement:
    outcome: str  # approved | rejected | already settled | refused
    message: str


def planning_phase(st) -> str:
    phase = st.phase
    if phase == "PAUSED":
        phase = (st.pause or {}).get("resume")
    if phase == "SLEEPING":
        phase = (st.sleep or {}).get("resume")
    return phase or "IDLE"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


class ContractEngine(Engine):
    _contract_before: dict[Path, bytes | None] | None = None

    # ------------------------------------------------------------------ helpers

    @property
    def auto_approve(self) -> bool:
        return bool((self.st.contract or {}).get("auto_approve") or (self.st.planning or {}).get("auto_approve"))

    def writable(self) -> list[str]:
        return [contract.rel(self.cfg, p) for p in self.cfg.planning_docs()]

    def rel(self, path: Path | str) -> str:
        return contract.rel(self.cfg, Path(path))

    def changes(self) -> list[dict[str, Any]]:
        return self.sd.plan_changes(self.st.blocked)

    def _save_change(self, record: dict[str, Any]) -> None:
        atomic_write_json(self.sd.plan / "changes" / f"{record['id']}.json", record, root=self.sd.repo)

    def current_phase(self) -> str | None:
        done = {contract.phase_token(d["phase"]) or d["phase"].lower() for d in self.st.phases_done}
        for h in contract.headings(_read(self.cfg.project.prd)):
            token = contract.phase_token(h.title)
            if token and token not in done:
                return h.title
        return None

    def _rehash_contract(self, results: list[contract.EditResult]) -> None:
        if self.st.contract is not None:
            hashes = self.st.contract.get("hashes", {})
            for result in results:
                name = self.rel(result.path)
                before = result.before_hash()
                if name in hashes and hashes[name] == before:
                    hashes[name] = hashlib.sha256(result.rendered()).hexdigest()

    def blocked_map(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for pc, tokens in self.st.blocked.get("changes", {}).items():
            for token in tokens:
                found.setdefault(token, f"waiting on {pc}")
        for token, reason in self.st.blocked.get("phases", {}).items():
            found[token] = reason
        return found

    # ------------------------------------------------------------------ the loop

    def can_run(self) -> bool:
        return self.st.contract is not None or planning_phase(self.st) in ("PLANNING", "INTERVIEW", "DRAFTING", "PLAN_REVIEW")

    def kickoff(self, text: str, *, origin: str = "owner") -> None:
        if self.st.contract is None:
            raise PlanError("approve a contract before kicking off builder work; initial planning was left unchanged")
        super().kickoff(text, origin=origin)

    def run(self, *, exchanges: int | None = None) -> int:
        if not self.can_run():
            self.j.console(
                "No approved contract. Start a project with `agent-bridge new`, or adopt this repo's PRD and rules "
                "with `agent-bridge approve`."
            )
            return EXIT_UNSUPPORTED
        if self.st.contract is not None:
            if problem := contract.owner_settings_problem(self.cfg, self.st.contract):
                self.j.console(f"cannot start: {problem}")
                self.j.review("RUN REFUSED: UNAPPROVED OWNER SETTINGS", problem)
                return EXIT_UNSUPPORTED
            if "owner_settings" not in self.st.contract:
                self.st.contract["owner_settings"] = self.cfg.owner_settings()
                self.save()
            changed = contract.drifted(self.cfg, self.st.contract.get("hashes", {}))
            if changed and changed != self.st.contract.get("outside_drift"):
                self.st.contract["outside_drift"] = changed
                self.save()
                self.j.review(
                    "CONTRACT CHANGED OUTSIDE A TURN",
                    f"{', '.join(changed)} differ from the approved versions. If you changed them, approve the current files "
                    "with `agent-bridge approve --reapprove`.",
                )
                self.j.console(f"warning: {', '.join(changed)} changed since approval; review them with `agent-bridge approve`")
        return super().run(exchanges=exchanges)

    def step(self) -> int | None:
        if self.st.contract is None and not self.can_run():
            self.j.console("No approved contract; refusing to dispatch work.")
            return EXIT_UNSUPPORTED
        if self.st.phase == "INTERVIEW":
            self.j.console("The planner is waiting for your answers: `agent-bridge say \"<answers>\"`.")
            return EXIT_PAUSED
        if self.st.phase == "PLAN_REVIEW":
            self.j.console("The plan is waiting for your approval: review the files, then `agent-bridge approve`.")
            return EXIT_PAUSED
        return super().step()

    # ------------------------------------------------------------------ talking to the planner

    def _ask_planner(self, blocks: list[Block], heading: str) -> PlannerOutput | int | None:
        self._apply_switch("planner")
        backend = self.backends["planner"]
        rotate_reason = self.st.rotate.pop("planner", None)
        if rotate_reason:
            old = self.retire_session("planner", rotate_reason)
            self.j.review(f"PLANNER ROTATED ({rotate_reason})", f"retired session {old}; the plan is in the contract files")
        if backend.session_id is None:
            role = prompts.planner_role(self.cfg, self.enforcement["planner"], self.writable())
            backend.system_prompt = role
            blocks = [Block("bridge", role), *self._interview_so_far(), *blocks]
        message = render(blocks)
        self.j.transcript(f"PLANNER | to planner ({backend.describe()}): {heading}", message)
        self.j.event("message", recipient="planner", heading=heading, blocks=[{"origin": b.origin, "note": b.note} for b in blocks])
        before = self.repo.snapshot()
        try:
            reply = self._send("planner", message)
        except BackendError as e:
            self._tripwire("planner", Reply(text="", session_id="", tool_calls=e.tool_calls), before, self.repo.snapshot())
            return self._turn_failed("planner", e)
        after = self.repo.snapshot()
        self._tripwire("planner", reply, before, after)
        self._check_models("planner", reply)
        self.j.transcript("PLANNER | planner reply", reply.text)
        for key in ("timeouts_planner", "questions_planner", "errors_planner", "limit_sleep_s", "limit_unknown_planner"):
            self.st.counters.pop(key, None)
        if reply.context_tokens and reply.context_tokens >= self.cfg.rotation.planner_max_context_tokens:
            self.st.rotate["planner"] = f"context reached {reply.context_tokens:,} tokens"
        out = parse_planner(select_text(reply, ("QUESTIONS:", "PLAN:", "CHANGE:", "NO CHANGE:")))
        self.j.event("planner_output", form=out.kind, errors=out.errors)
        return out

    def _interview_so_far(self) -> list[Block]:
        """For a planner session that replaces another one mid-interview: what only the old session was told."""
        pl = self.st.planning or {}
        if self.st.phase != "PLANNING" or not (pl.get("batches") or pl.get("fix")):
            return []
        blocks = [
            Block("bridge", "This is a fresh planner session that continues an interview another session started. Nothing from it is in your context; the idea and the interview so far follow."),
            Block("owner", pl["idea"], note="(verbatim; the project idea)"),
        ]
        answers = pl.get("answers", [])
        for n in range(1, pl.get("batches", 0) + 1):
            if questions := _read(self.sd.plan / f"questions-{n}.md").strip():
                blocks.append(Block("bridge", f"The planner's questions, round {n}:\n{questions}"))
            if n <= len(answers) and (n < len(answers) or pl.get("fix")):
                blocks.append(Block("owner", answers[n - 1], note=f"(verbatim; the owner's answers to round {n})"))
        return blocks

    def _tracked_files(self) -> int:
        return len([line for line in self.repo.out("ls-files").splitlines() if line])

    # ------------------------------------------------------------------ new: interview, drafting

    def plan_new(self, idea: str, *, auto_approve: bool) -> None:
        self.st.planning = {
            "stage": "interview",
            "idea": idea,
            "auto_approve": auto_approve,
            "batches": 0,
            "answers": [],
            "attempts": 0,
        }
        self.st.phase = "PLANNING"
        self.save()
        self.j.event("plan_new", idea=idea, auto_approve=auto_approve)

    def planning_step(self) -> int | None:
        pl = self.st.planning or {}
        stage = pl.get("stage", "interview")
        if pl.get("fix"):
            blocks = [Block("bridge", prompts.planner_fix(pl["fix"]))]
        elif stage == "interview":
            blocks = [
                Block("owner", pl["idea"], note="(verbatim; the project idea)"),
                Block("bridge", prompts.planner_interview(self.cfg, self._tracked_files())),
            ]
        else:
            blocks = []
            if pl.get("auto_answers"):
                blocks.append(Block("bridge", prompts.AUTO_ANSWERS))
            elif pl.get("answers"):
                blocks.append(Block("owner", pl["answers"][-1], note="(verbatim; the owner's answers to your questions)"))
            blocks.append(Block("bridge", prompts.planner_draft(self.cfg, _read(self.cfg.path), may_ask_again=pl.get("batches", 0) < 2)))
        out = self._ask_planner(blocks, heading=stage)
        if not isinstance(out, PlannerOutput):
            return out
        pl.pop("fix", None)
        if out.kind == "questions" and not out.errors and (stage == "interview" or pl.get("batches", 0) < 2):
            return self._interview(out, pl, purpose="new")
        if stage == "interview":
            return self._plan_retry(out.errors or ["return QUESTIONS first: the owner answers them before you draft the plan"])
        if out.kind == "plan":
            errors, files, warnings = self.validate_plan(out)
            if errors:
                return self._plan_retry(errors)
            self.write_plan(out, files, warnings)
            if pl.get("auto_approve"):
                self.approve_plan(auto=True)
                return None
            self.st.phase = "PLAN_REVIEW"
            self.save()
            self.notify("needs_you", "the plan is ready for review", "read it, then approve (UI: a, or `agent-bridge approve`)")
            self.j.console(self.plan_summary())
            return EXIT_PAUSED
        return self._plan_retry(out.errors or [f"expected {'QUESTIONS or PLAN' if stage == 'interview' else 'PLAN'}, got {out.kind}"])

    def _interview(self, out: PlannerOutput, pl: dict[str, Any], *, purpose: str) -> int | None:
        rp = self.st.replan if purpose == "decide" else None
        counter = rp if rp is not None else pl
        counter["batches"] = counter.get("batches", 0) + 1
        batch = counter["batches"]
        pl["questions"] = [asdict(q) for q in out.questions]
        pl["interview_for"] = purpose
        if rp is not None and self._exchange_limit is not None:
            pl["resume_exchanges"] = max(0, self._exchange_limit - self._replies_this_run)
        text = render_questions(out.questions)
        atomic_write_text(self.sd.plan / f"questions-{batch}.md", text + "\n", root=self.sd.repo)
        self.st.planning = pl
        auto = counter.get("auto_approve")
        if rp is not None and auto and batch > MAX_AUTO_INTERVIEWS:
            rp["auto_approve"] = False
            rp.pop("auto_answers", None)
            auto = False
            self.j.review("DECIDE AUTOMATIC INTERVIEW LIMIT", f"After {MAX_AUTO_INTERVIEWS} automatic answers, the planner's questions need the owner.")
        if auto:
            if purpose == "decide":
                self.st.replan["auto_answers"] = True
                self.st.phase = "REPLANNING"
            else:
                pl["auto_answers"] = True
                pl["stage"] = "draft"
            self.save()
            self.j.event("interview_auto", purpose=purpose, questions=len(out.questions))
            return None
        self.st.phase = "INTERVIEW"
        self.save()
        self.notify("needs_you", f"the planner asks {len(out.questions)} questions", "answer them (UI: i, or `agent-bridge say`)")
        self.j.event("interview", purpose=purpose, questions=len(out.questions))
        self.j.console(f"The planner asks:\n\n{text}\n\nAnswer with `agent-bridge say \"<answers>\"`, or `agent-bridge say \"use your recommendations\"`.")
        return EXIT_PAUSED

    def awaiting_answers(self) -> bool:
        """The planner is waiting for the owner: an open interview, or planning paused on failed checks."""
        if self.st.phase == "INTERVIEW":
            return True
        pause = self.st.pause or {}
        return self.st.phase == "PAUSED" and pause.get("resume") in ("PLANNING", "INTERVIEW") and (self.st.planning or {}).get("stage") != "approved"

    def answer_run_limit(self, default: int | None = None) -> int | None:
        return (self.st.planning or {}).get("resume_exchanges", default)

    def plan_answer(self, text: str) -> None:
        if self.st.phase == "PAUSED":
            self.st.pause = None
            unlink(self.sd.repo, self.sd.paused)
        pl = self.st.planning or {}
        pl.pop("fix", None)
        answer = text.strip() or "use your recommendations (the owner sent an empty reply)"
        pl.setdefault("answers", []).append(answer)
        pl.pop("auto_answers", None)
        pl["attempts"] = 0
        if pl.get("interview_for") == "decide" and self.st.replan is not None:
            self.st.replan.setdefault("answers", []).append(answer)
            self.st.phase = "REPLANNING"
        else:
            pl["stage"] = "draft"
            self.st.phase = "PLANNING"
        pl.pop("resume_exchanges", None)
        self.st.planning = pl
        self.save()
        self.j.event("owner_answers", text=answer)

    def _plan_retry(self, errors: list[str]) -> int | None:
        pl = self.st.planning or {}
        pl["attempts"] = pl.get("attempts", 0) + 1
        atomic_write_text(self.sd.plan / "errors.md", "\n".join(f"- {e}" for e in errors) + "\n", root=self.sd.repo)
        if pl["attempts"] > PLAN_RETRIES:
            return self.pause("plan", "the planner's output failed the bridge's checks twice:\n" + "\n".join(errors), resume="PLANNING")
        pl["fix"] = errors
        self.st.planning = pl
        self.save()
        self.j.event("plan_rejected", errors=errors)
        return None

    def validate_plan(self, out: PlannerOutput) -> tuple[list[str], dict[Path, str], list[str]]:
        cfg = self.cfg
        errors, warnings = list(out.errors), []
        wanted = {p.resolve(): self.rel(p) for p in cfg.planning_docs()}
        files: dict[Path, str] = {}
        for f in out.files:
            path = (cfg.project.repo / f.path).resolve()
            if path not in wanted:
                errors.append(f"{f.path}: not one of the contract files ({', '.join(wanted.values())})")
                continue
            files[path] = f.content
        for path, name in wanted.items():
            if path not in files and path != cfg.path.resolve():
                errors.append(f"missing file {name}")
        prd = cfg.project.prd.resolve()
        if prd in files:
            errors += contract.lint_prd(files[prd])
        rules = cfg.project.rules[0].resolve()
        if rules in files and not files[rules].strip():
            errors.append(f"{self.rel(rules)} is empty")
        decisions = cfg.project.decisions.resolve()
        if decisions in files and "## DEC-" not in files[decisions]:
            errors.append(f"{self.rel(decisions)} has no '## DEC-' entries")
        if not out.kickoff.strip():
            errors.append("no KICKOFF")
        if cfg.path.resolve() in files:
            errors += self._check_planner_config(files[cfg.path.resolve()], warnings)
        return errors, files, warnings

    def _check_planner_config(self, text: str, warnings: list[str]) -> list[str]:
        try:
            new = config_from_dict(tomllib.loads(text), self.cfg.path)
        except tomllib.TOMLDecodeError as e:
            return [f"bridge.toml: not valid TOML: {e}"]
        except ConfigError as e:
            return [f"bridge.toml: {p}" for p in e.problems]
        errors = self._config_identity_errors(new)
        owner_only = new.owner_only_settings()
        if owner_only:
            if (self.st.planning or {}).get("auto_approve"):
                errors.append(f"bridge.toml: {', '.join(owner_only)} is the owner's to set, never the planner's under --auto-approve")
            else:
                warnings.append(f"bridge.toml sets {', '.join(owner_only)}: an owner-only setting; check it before approving")
        return errors

    def _config_identity_errors(self, new: Config) -> list[str]:
        errors = []
        old = self.cfg
        if new.project.repo != old.project.repo:
            errors.append('bridge.toml: project.repo must stay "."')
        for key in ("prd", "decisions", "open_items"):
            if getattr(new.project, key) != getattr(old.project, key):
                errors.append(f"bridge.toml: keep project.{key} as {self.rel(getattr(old.project, key))}")
        if new.project.rules[0] != old.project.rules[0]:
            errors.append(f"bridge.toml: keep project.rules starting with {self.rel(old.project.rules[0])}")
        for role in ROLES:
            a, b = old.role(role), new.role(role)
            if (a.engine, a.model) != (b.engine, b.model):
                errors.append(f"bridge.toml: keep [{role}] engine and model as given ({a.engine}, {a.model})")
        return errors

    def write_plan(self, out: PlannerOutput, files: dict[Path, str], warnings: list[str]) -> None:
        cfg = self.cfg
        pl = self.st.planning or {}
        status = contract.AUTONOMOUS if pl.get("auto_approve") else "PROPOSED"
        for path, content in files.items():
            if path == cfg.project.decisions.resolve():
                content = contract.normalize_seeded_ledger(content, status)
            atomic_write_text(path, content, root=self.cfg.project.repo)
        self.cfg = load_config(cfg.path)
        rules = self.cfg.project.rules[0]
        atomic_write_text(rules, contract.apply_block(_read(rules), self.cfg), root=self.cfg.project.repo)
        link = contract.ensure_agents_symlink(self.cfg.project.repo, rules)
        if link not in ("ok", "created"):
            warnings.append(link)
        contract.ensure_gitignore(self.cfg.project.repo, (".bridge/", ".omo/") if self.cfg.uses_opencode() else (".bridge/",))
        pl.update(stage="review", summary=out.summary, kickoff=out.kickoff, warnings=warnings, files=[self.rel(p) for p in files])
        self.st.planning = pl
        atomic_write_text(self.sd.plan / "plan.md", self.plan_summary(), root=self.sd.repo)
        self.save()
        self.j.event("plan_written", files=pl["files"], warnings=warnings)

    def plan_summary(self) -> str:
        pl = self.st.planning or {}
        lines = ["# Plan drafted by the planner", "", pl.get("summary", "").strip(), "", "Files written (uncommitted):"]
        lines += [f"- {f}" for f in pl.get("files", [])]
        if pl.get("warnings"):
            lines += ["", "Check before approving:"] + [f"- {w}" for w in pl["warnings"]]
        lines += ["", "The builder's first instruction:", "", pl.get("kickoff", "").strip(), ""]
        lines.append("Edit the files if you like, then approve with `agent-bridge approve`.")
        return "\n".join(lines)

    # ------------------------------------------------------------------ approval

    def _required_hashes(self) -> dict[str, str]:
        try:
            hashes = contract.contract_hashes(self.cfg)
        except OSError as e:
            raise PlanError(f"cannot read the full contract: {e}") from e
        missing = [name for name, digest in hashes.items() if digest is None]
        if missing:
            raise PlanError(f"cannot approve: required contract files {', '.join(missing)} missing")
        if self.cfg.source_hash != hashes[self.rel(self.cfg.path)]:
            raise PlanError("the configuration changed during approval; review it and retry")
        return hashes

    def approve_plan(self, *, auto: bool = False, adopt: bool = False) -> list[str]:
        self.cfg = load_config(self.cfg.path)
        cfg = self.cfg
        when = iso(self.now())
        notes: list[str] = []
        decisions = cfg.project.decisions
        hashes = self._required_hashes()
        if adopt:
            notes += [f"warning: {p}" for p in contract.lint_prd(_read(cfg.project.prd))]
        elif not auto:
            text = _read(decisions)
            for dec in contract.seeded_decisions(text):
                block = re.search(rf"^##\s+{dec}\b.*?(?=^##\s|\Z)", text, re.MULTILINE | re.DOTALL)
                if block and re.search(r"^-\s*Status:\s*PROPOSED\s*$", block.group(0), re.MULTILINE):
                    contract.set_decision_status(decisions, dec, f"APPROVED by the owner {when[:10]}", root=self.sd.repo)
        listing = "\n".join(f"- {p}: sha256 {h}" for p, h in hashes.items())
        if adopt:
            title, by, status = "Existing contract adopted by the owner", "owner", "OWNER DECISION (agent-bridge approve)"
        elif auto:
            title, by, status = "Plan approved under --auto-approve", "planner (the owner chose --auto-approve)", contract.AUTONOMOUS
        else:
            title, by, status = "Plan approved by the owner", "owner", "OWNER DECISION (agent-bridge approve)"
        if decisions.exists() or not adopt:
            dec, _ = contract.append_decision(decisions, title=title, decided_by=by, status=status, body=f"Recorded by agent-bridge at {when}.\n\n{listing}", root=self.sd.repo)
            notes.append(f"recorded {dec} in {self.rel(decisions)}")
        self.st.contract = {"approved_at": when, "by": by, "hashes": hashes, "owner_settings": cfg.owner_settings(), "auto_approve": auto, "drift": [], "outside_drift": []}
        if not adopt:
            pl = self.st.planning or {}
            pl["stage"] = "approved"
            self.st.planning = pl
            self.kickoff(pl.get("kickoff", "").strip(), origin="planner")
        self.save()
        self.j.review(f"CONTRACT APPROVED ({by})", listing)
        self.j.event("contract_approved", by=by, hashes=hashes)
        return notes

    def record_done(self, names: list[str], *, reason: str = "") -> list[str]:
        """Phases the owner says were complete before agent-bridge; recorded as the owner's word, not verified."""
        if self.st.contract is None:
            raise PlanError("there is no approved contract yet: adopt it with `agent-bridge approve` first")
        titles = [h.title for h in contract.headings(_read(self.cfg.project.prd)) if contract.phase_token(h.title)]
        by_token = {contract.phase_token(t): t for t in titles}
        done = {contract.phase_token(d["phase"]) or str(d["phase"]).lower() for d in self.st.phases_done}
        wanted = []
        for name in names:
            token = contract.phase_token(name) or contract.phase_token(f"Phase {name}")
            if token not in by_token:
                raise PlanError(f"{name!r} is not a phase heading in {self.rel(self.cfg.project.prd)} (found: {', '.join(titles) or 'none'})")
            wanted.append(token)
        notes = []
        when = iso(self.now())
        for token in dict.fromkeys(wanted):
            title = re.sub(r"[*_`]+", "", by_token[token]).strip()
            if token in done:
                notes.append(f"{title}: already recorded as complete")
                continue
            evidence = f"\n\nEvidence given by the owner: {reason.strip()}" if reason.strip() else ""
            dec, _ = contract.append_decision(
                self.cfg.project.decisions,
                root=self.sd.repo,
                title=f"{title} complete before agent-bridge",
                decided_by="owner",
                status="OWNER DECISION (agent-bridge approve --done)",
                body=f"Recorded by agent-bridge at {when}. The owner states this phase was complete before the project moved "
                f"to agent-bridge; the supervisor has not verified it under agent-bridge.{evidence}",
            )
            self.st.phases_done.append({"phase": title, "exchange": self.st.exchange, "at": when, "by": "owner", "dec": dec})
            done.add(token)
            self.j.review(f"PHASE RECORDED AS COMPLETE: {title} (owner, {dec})")
            self.j.event("phase_recorded", phase=title, dec=dec)
            notes.append(f"recorded {title} as complete ({dec} in {self.rel(self.cfg.project.decisions)})")
        self.save()
        return notes

    def reapprove_contract(self, *, title: str = "Contract re-approved by the owner", reason: str = "", via: str = "agent-bridge approve") -> list[str]:
        changed = contract.drifted(self.cfg, (self.st.contract or {}).get("hashes", {}))
        self.cfg = load_config(self.cfg.path)
        hashes = self._required_hashes()
        listing = "\n".join(f"- {p}: sha256 {h}" for p, h in hashes.items())
        why = f"{reason}\n\n" if reason else ""
        dec, _ = contract.append_decision(
            self.cfg.project.decisions,
            root=self.sd.repo,
            title=title,
            decided_by="owner",
            status=f"OWNER DECISION ({via})",
            body=f"{why}Changed since the last approval: {', '.join(changed) or 'nothing'}.\n\n{listing}",
        )
        self.st.contract = {**(self.st.contract or {}), "hashes": hashes, "owner_settings": self.cfg.owner_settings(),
                            "drift": [], "outside_drift": [], "approved_at": iso(self.now())}
        self.save()
        self.j.review("CONTRACT RE-APPROVED (owner)", listing)
        return [f"re-approved {', '.join(changed) or 'the unchanged contract'}; recorded {dec}"]

    def _change_copy(self, record: dict[str, Any]) -> dict[str, Any]:
        fixed = {k: record.get(k) for k in ("id", "title", "reason", "edits", "dec", "diff", "affects", "weakens", "open_item")}
        return {"record": fixed, "diff": _read(self.cfg.project.repo / record["diff"]) if record.get("diff") else ""}

    def _valid_change_copy(self, trusted: Any, pc: str) -> bool:
        if not isinstance(trusted, dict) or set(trusted) != {"record", "diff", "before"}:
            return False
        record, before = trusted["record"], trusted["before"]
        if not isinstance(record, dict) or set(record) != {"id", "title", "reason", "edits", "dec", "diff", "affects", "weakens", "open_item"}:
            return False
        if record["id"] != pc or record["diff"] != f".bridge/plan/changes/{pc}.diff":
            return False
        if not all(isinstance(record[k], str) for k in ("title", "reason", "dec")) or not isinstance(trusted["diff"], str):
            return False
        if not isinstance(record["weakens"], bool) or not isinstance(record["affects"], list) or not all(isinstance(x, str) for x in record["affects"]):
            return False
        if record["open_item"] is not None and not isinstance(record["open_item"], str):
            return False
        edits = record["edits"]
        if not isinstance(edits, list) or not edits:
            return False
        allowed = {p.resolve() for p in self.cfg.planning_docs()}
        for edit in edits:
            if not isinstance(edit, dict) or set(edit) != {"path", "find", "replace"} or not all(isinstance(v, str) for v in edit.values()):
                return False
            if not edit["find"] or (self.cfg.project.repo / edit["path"]).resolve() not in allowed:
                return False
        contract_paths = {p.resolve() for p in self.cfg.contract_files()}
        expected = {self.rel((self.cfg.project.repo / e["path"]).resolve()) for e in edits if (self.cfg.project.repo / e["path"]).resolve() in contract_paths}
        return isinstance(before, dict) and set(before) == expected and all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in before.values())

    def waiting_changes(self) -> list[dict[str, Any]]:
        return [c for c in self.changes() if c.get("status") == "awaiting" and isinstance(c.get("id"), str) and re.fullmatch(r"PC-\d+", c["id"])]

    def approve_changes(self, ids: list[str], *, reject: bool = False, reason: str = "") -> list[str]:
        return [result.message for result in self.settle_changes(ids, reject=reject, reason=reason)]

    def settle_changes(self, ids: list[str], *, reject: bool = False, reason: str = "") -> list[Settlement]:
        waiting = {c["id"]: c for c in self.waiting_changes()}
        chosen = ids or (list(waiting) if not reject else [])
        results_out: list[Settlement] = []
        for pc in dict.fromkeys(chosen):
            record = waiting.get(pc)
            if record is None:
                previous = self.st.change_settlements.get(pc)
                intended = "rejected" if reject else "approved"
                if previous == intended:
                    results_out.append(Settlement("already settled", f"{pc}: already {previous}"))
                else:
                    detail = f"already {previous}; not changed" if previous else "not a plan change waiting for the owner"
                    results_out.append(Settlement("refused", f"{pc}: {detail}"))
                continue
            trusted_path = self.sd.trusted_changes / f"{pc}.json"
            trusted = read_record(self.sd.control, trusted_path)
            try:
                valid = self._valid_change_copy(trusted, pc)
            except (OSError, ValueError):
                valid = False
            if not valid:
                results_out.append(Settlement("refused", f"{pc}: protected proposal is missing or invalid; not settled. Ask for a new re-plan"))
                continue
            display_file = read_record(self.sd.repo, self.sd.plan / "changes" / f"{pc}.json")
            display = {k: display_file.get(k) for k in trusted["record"]}
            try:
                diff = read_file(self.sd.repo, self.sd.repo / trusted["record"]["diff"]).decode("utf-8")
            except (OSError, UnicodeError):
                diff = None
            if display_file.get("status") != "awaiting" or {"record": display, "diff": diff} != {"record": trusted["record"], "diff": trusted["diff"]}:
                self.j.review(
                    f"PLAN CHANGE {pc} ALTERED ON DISK",
                    f".bridge/plan/changes/{pc}.json or its diff no longer match what the planner proposed; "
                    + ("it was rejected as the planner proposed it" if reject else "nothing was applied"),
                )
                if not reject:
                    results_out.append(Settlement("refused", f"{pc}: its files in .bridge/plan/changes changed after the planner proposed it; not applied. Reject it, or ask for a new re-plan"))
                    continue
            record = {**display_file, **trusted["record"]} if display_file else dict(trusted["record"])
            when = iso(self.now())
            if reject:
                record.update(status="rejected", settled=when, reason_rejected=reason)
                contract.set_decision_status(self.cfg.project.decisions, record["dec"], f"REJECTED by the owner: {reason or 'no reason given'}", root=self.sd.repo)
                self.st.supervisor_notes.append(f'The owner rejected {pc} ({record["title"]}): "{reason}". The plan is unchanged.')
                results_out.append(Settlement("rejected", f"{pc}: rejected"))
            else:
                from agent_bridge.protocol import Edit

                try:
                    results = contract.apply_edits_in_memory(self.cfg, [Edit(**e) for e in record["edits"]], self.cfg.planning_docs())
                except contract.EditError as e:
                    results_out.append(Settlement("refused", f"{pc}: cannot apply any more ({e}); reject it, or ask for a new re-plan"))
                    continue
                if any(r.before_hash() != trusted["before"][self.rel(r.path)] for r in results if self.rel(r.path) in trusted["before"]):
                    results_out.append(Settlement("refused", f"{pc}: a contract file changed since the proposal; not applied. Reject it, or ask for a new re-plan"))
                    continue
                contract.write_results(results, root=self.sd.repo)
                self._rehash_contract(results)
                record.update(status="approved", settled=when)
                contract.set_decision_status(self.cfg.project.decisions, record["dec"], f"APPROVED by the owner {when[:10]}", root=self.sd.repo)
                self.st.planner_queue.append(f"The owner approved plan change {pc} {record['title']} ({record['dec']}; diff {record['diff']}). Re-read the changed parts.")
                self.st.supervisor_notes.append(f"The owner approved {pc} ({record['title']}); it is now part of the contract.")
                results_out.append(Settlement("approved", f"{pc}: approved and applied"))
            if record.get("open_item"):
                contract.set_open_status(self.cfg.project.open_items, record["open_item"], f"RESOLVED ({record['status']} by the owner {when[:10]})", root=self.sd.repo)
            self._release_settled_phase(pc, when)
            self.st.change_settlements[pc] = record["status"]
            self.save()
            try:
                self._save_change(record)
            except OSError as e:
                self.j.review(f"PLAN CHANGE {pc} DISPLAY WRITE FAILED", str(e))
            unlink(self.sd.control, trusted_path)
            self.j.review(f"PLAN CHANGE {pc} {record['status'].upper()} by the owner", reason)
        self.save()
        return results_out

    def _release_settled_phase(self, pc: str, when: str) -> None:
        st = self.st
        waiting = st.blocked.get("changes", {})
        links = st.blocked.get("change_phases", {})
        tokens = set(waiting.pop(pc, [])) | set(links.pop(pc, []))
        for phase in sorted(tokens):
            reason = st.blocked.get("phases", {}).get(phase, "")
            cap = re.fullmatch(r"paused at the re-plan cap, (OPEN-\d+)", reason)
            if not cap or any(phase in affects or phase in links.get(other, []) for other, affects in waiting.items()):
                continue
            contract.set_open_status(self.cfg.project.open_items, cap[1], f"RESOLVED (last proposal settled {when[:10]})", root=self.sd.repo)
            del st.blocked["phases"][phase]
            st.replans.pop(phase, None)
            st.replan_history.pop(phase, None)
            self.j.review(f"RE-PLAN PAUSE LIFTED for {display_token(phase)}", f"{pc} was the last waiting change for this phase.")

    # ------------------------------------------------------------------ owner decisions

    def decide(self, doc: Path, *, auto_approve: bool = False, text: str | None = None) -> None:
        if self.st.contract is None:
            raise PlanError("there is no approved contract yet; `agent-bridge approve` first")
        active = self.st.replan or {}
        if active.get("source") == "owner" and isinstance(active.get("doc_text"), str):
            raise PlanError(f"decisions from {active['doc']} are still pending; finish that request before submitting {self.rel(doc)}")
        if text is None:
            try:
                text = doc.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as e:
                raise PlanError(f"{doc}: cannot read decisions document: {e}") from e
        problems = []
        if not re.search(r"(?m)^#{1,6}\s+D\d+\b", text):
            problems.append("no D-items (headings like '## D1 - ...')")
        if not re.search(r"(?im)^#{1,6}\s+done when", text) or not re.search(r"(?m)^\s*-\s*\[[ xX]\]", text):
            problems.append('no "Done when" checklist (a "## Done when" heading with "- [ ]" items)')
        if problems:
            raise PlanError(f"{doc}: " + "; ".join(problems))
        if self.st.phase == "WAITING" and self.st.wait:
            self.j.event("wait_dropped", reason="owner decisions arrived")
            self.st.wait = None
        if self.st.review:
            self.j.event("review_skipped", reason="owner decisions arrived", exchange=self.st.exchange)
        self.st.replan = {"source": "owner", "doc": self.rel(doc), "doc_text": text, "attempt": 0, "auto_approve": auto_approve, "answers": []}
        if self.st.phase == "PAUSED":
            self.st.pause = None
            unlink(self.sd.repo, self.sd.paused)
        self.st.sleep = None
        self.st.phase = "REPLANNING"
        self.save()
        self.j.event("decide", doc=self.rel(doc), auto_approve=auto_approve)

    def handle_inbox_item(self, kind: str, data: dict[str, Any]) -> bool:
        if kind == "approve":
            for line in self.approve_changes(list(data.get("ids", [])), reject=bool(data.get("reject")), reason=str(data.get("reason", ""))):
                self.j.console(line)
            return False
        if kind == "decide":
            if not isinstance(data.get("text"), str):
                raise PlanError("decide has no captured owner text; submit the document again")
            self.decide(Path(data["doc"]), auto_approve=bool(data.get("auto_approve")), text=data["text"])
            return False
        return super().handle_inbox_item(kind, data)

    # ------------------------------------------------------------------ re-planning

    def handle_directives(self, out: SupervisorOutput) -> int | str | None:
        if out.replan is None:
            return None
        st = self.st
        label = out.replan.phase or self.current_phase() or "the current phase"
        token = contract.phase_token(label) or label.strip().lower()
        if token in st.blocked.get("phases", {}):
            st.supervisor_notes.append(
                f"{display_token(token)} is paused ({st.blocked['phases'][token]}). Do not REPLAN it again: direct other "
                "unblocked work, use WAIT, or end at the owner-blocked boundary."
            )
            self.j.event("replan_refused", phase=label, reason=st.blocked["phases"][token])
            review = st.review if st.review is not None else {}
            refused = review.get("refused_replans", 0) + 1
            review["refused_replans"] = refused
            st.review = review
            if refused >= MAX_REFUSED_REPLANS:
                return self.pause("re-plan refused", f"the supervisor kept requesting re-plans of paused phases (last: {display_token(token)})")
            return "again"
        count = st.replans.get(token, 0) + 1
        history = st.replan_history.setdefault(token, [])
        history.append(out.replan.problem)
        cap = self.cfg.budget.max_replans_per_phase
        if count > cap:
            item, _ = contract.append_open_item(
                self.cfg.project.open_items,
                root=self.sd.repo,
                title=f"{display_token(token)}: re-plan cap reached",
                status="OWNER-BLOCKED",
                body=(
                    f"The supervisor asked to re-plan {display_token(token)} {count} times (cap {cap}). The phase is paused: "
                    "no work is directed into it until the owner decides (`agent-bridge decide <doc>`) or settles its "
                    "waiting plan changes.\n\nRe-plan requests, oldest first:\n" + "\n".join(f"{i}. {p}" for i, p in enumerate(history, 1))
                ),
            )
            st.blocked.setdefault("phases", {})[token] = f"paused at the re-plan cap, {item}"
            st.supervisor_notes.append(
                f"{display_token(token)} reached the re-plan cap ({cap}); the bridge paused it and recorded {item} as OWNER-BLOCKED. "
                "Direct other unblocked work, use WAIT, or end at the owner-blocked boundary."
            )
            self.j.review(f"RE-PLAN CAP REACHED for {display_token(token)}: phase paused, {item}", out.replan.problem)
            return "again"
        st.replans[token] = count
        if st.review:
            st.review.pop("refused_replans", None)
        st.replan = {
            "source": "supervisor",
            "phase": label,
            "token": token,
            "problem": out.replan.problem,
            "verdict": out.verdict,
            "report": (st.review or {}).get("report"),
            "exchange": st.exchange,
            "attempt": 0,
        }
        st.phase = "REPLANNING"
        self.j.event("replan", phase=label, problem=out.replan.problem, count=count)
        self.j.console(f"[{self.now():%H:%M:%S}] REPLAN ({label}): {out.replan.problem}")
        return None

    def _planner_context(self, token: str | None = None) -> str:
        st = self.st
        hashes = (st.contract or {}).get("hashes", {})
        lines = [
            f"Contract approved {(st.contract or {}).get('approved_at', '(not yet)')}: "
            + ", ".join(f"{p} (sha256 {str(h)[:12]})" for p, h in hashes.items())
        ]
        done = ", ".join(d["phase"] for d in st.phases_done) or "none"
        lines.append(f"Phases verified complete: {done}. Current phase: {self.current_phase() or 'unknown'}.")
        waiting = self.waiting_changes()
        if waiting:
            lines.append("Plan changes waiting for the owner: " + "; ".join(f"{c['id']} {c['title']}" for c in waiting))
        rejected = [c for c in self.changes() if c.get("status") == "rejected"]
        if rejected:
            lines.append("Rejected by the owner: " + "; ".join(f"{c['id']} {c['title']} ({c.get('reason_rejected', '')})" for c in rejected))
        if st.blocked.get("phases"):
            lines.append("Paused phases: " + "; ".join(f"{display_token(t)} ({r})" for t, r in st.blocked["phases"].items()))
        if token:
            lines.append(f"Re-plans for {display_token(token)} so far: {st.replans.get(token, 0)} of {self.cfg.budget.max_replans_per_phase}.")
        return "\n".join(lines)

    def replanning(self) -> int | None:
        st = self.st
        rp = st.replan or {}
        source = rp.get("source")
        if source == "owner" and not isinstance(rp.get("doc_text"), str):
            return self.pause("plan", "the pending decide has no captured owner text; run `agent-bridge decide <doc>` again")
        if rp.get("fix"):
            blocks = [Block("bridge", prompts.planner_fix(rp["fix"]))]
        elif source == "owner":
            blocks = [
                Block("bridge", f"The owner ran `agent-bridge decide {rp['doc']}`. Its contents follow, verbatim."),
                Block("owner", rp["doc_text"], note=f"(verbatim; binding; the contents of {rp['doc']})"),
            ]
            if rp.get("answers"):
                blocks.append(Block("owner", rp["answers"][-1], note="(verbatim; the owner's answers to your questions)"))
            elif rp.get("auto_answers"):
                blocks.append(Block("bridge", prompts.AUTO_ANSWERS))
            blocks += [Block("bridge", self._planner_context()), Block("bridge", prompts.planner_decide(self.cfg, rp["doc"], self.writable()))]
        else:
            report = _read(Path(rp["report"]))[-8000:] if rp.get("report") else ""
            blocks = [
                Block("supervisor", f"REPLAN ({rp['phase']}): {rp['problem']}\n\nMy VERDICT on the builder's last turn: {rp.get('verdict') or '(none)'}"),
                Block("bridge", f"The builder report the supervisor was reviewing (exchange {rp.get('exchange')}), last 8,000 characters:\n{report}"),
                Block("bridge", self._planner_context(rp.get("token"))),
                Block("bridge", prompts.planner_replan(self.cfg, self.writable())),
            ]
        out = self._ask_planner(blocks, heading=f"re-plan ({source})")
        if not isinstance(out, PlannerOutput):
            return out
        rp.pop("fix", None)
        if out.kind == "questions" and not out.errors:
            if source == "owner":
                return self._interview(out, dict(st.planning or {}), purpose="decide")
            item, _ = contract.append_open_item(
                self.cfg.project.open_items,
                root=self.sd.repo,
                title=f"The planner needs the owner to re-plan {rp.get('phase')}",
                status="OWNER-BLOCKED",
                body=f"Re-plan request: {rp.get('problem')}\n\nThe planner's questions:\n{render_questions(out.questions)}",
            )
            return self._answer_supervisor(
                f"The planner cannot re-plan {rp.get('phase')} without the owner. Its questions are recorded as {item} "
                f"(OWNER-BLOCKED):\n{render_questions(out.questions)}"
            )
        if out.kind == "no_change" and not out.errors:
            text = f"NO CHANGE: {out.reason}" + (f"\n\n{out.to_supervisor}" if out.to_supervisor else "")
            return self._answer_supervisor(text)
        if out.kind != "change" or out.errors:
            return self._replan_retry(out.errors or [f"expected CHANGE or NO CHANGE, got {out.kind}"])
        if source == "owner" and not out.kickoff.strip():
            return self._replan_retry(["a CHANGE for owner decisions needs a KICKOFF for the builder"])
        try:
            results = contract.apply_edits_in_memory(self.cfg, out.edits, self.cfg.planning_docs())
        except contract.EditError as e:
            return self._replan_retry([str(e)])
        problems = self._check_change(results)
        if problems:
            return self._replan_retry(problems)
        try:
            assessment = contract.assess(self.cfg, out.edits, out.material, results=results)
        except contract.EditError as e:
            return self._replan_retry([str(e)])
        return self._record_change(out, results, assessment)

    def _check_change(self, results: list[contract.EditResult]) -> list[str]:
        """What a plan change may not do, whatever it calls itself: touch the owner's settings, or rewrite who decided what."""
        cfg = self.cfg
        owner_source = (self.st.replan or {}).get("source") == "owner"
        errors: list[str] = []
        for r in results:
            path = Path(r.path).resolve()
            if path == cfg.path.resolve():
                errors += self._check_config_change(r.after)
            elif path == cfg.project.decisions.resolve():
                errors += contract.protected_line_errors(self.rel(path), r.before, r.after, may_change_status=False, append_only=True)
            elif path == cfg.project.open_items.resolve():
                errors += contract.protected_line_errors(self.rel(path), r.before, r.after, may_change_status=owner_source)
        return errors

    def _check_config_change(self, text: str) -> list[str]:
        try:
            new = config_from_dict(tomllib.loads(text), self.cfg.path)
        except tomllib.TOMLDecodeError as e:
            return [f"bridge.toml: not valid TOML: {e}"]
        except ConfigError as e:
            return [f"bridge.toml: {p}" for p in e.problems]
        errors = self._config_identity_errors(new)
        if new.owner_settings() != self.cfg.owner_settings():
            errors.append(f"bridge.toml: {', '.join(self.cfg.owner_settings())} are the owner's to change; a plan change may not touch them")
        return errors

    def _replan_retry(self, errors: list[str]) -> int | None:
        rp = self.st.replan or {}
        rp["attempt"] = rp.get("attempt", 0) + 1
        if rp["attempt"] > PLAN_RETRIES:
            if rp.get("source") == "owner":
                return self.pause("plan", "the planner's answer to the owner's decisions failed the bridge's checks twice:\n" + "\n".join(errors), resume="REPLANNING")
            self.j.review("RE-PLAN FAILED THE CHECKS TWICE", "\n".join(errors))
            return self._answer_supervisor(
                "The planner's answer failed the bridge's checks twice (" + "; ".join(errors) + "). The plan is unchanged; "
                "continue under the current contract."
            )
        rp["fix"] = errors
        self.st.replan = rp
        self.save()
        self.j.event("replan_rejected", errors=errors)
        return None

    def _answer_supervisor(self, text: str) -> None:
        st = self.st
        review = st.review or {}
        review.setdefault("planner", []).append(text)
        st.review = review
        st.replan = None
        st.phase = "SUPERVISOR_TURN"
        self.save()
        return None

    def _next_change_id(self) -> str:
        if not self.st.plan_change_seq:  # legacy approval: recover the highest allocated id
            ids = list(self.st.blocked.get("changes", {}))
            for directory in (self.sd.plan / "changes", self.sd.trusted_changes):
                ids += [p.stem for p in directory.glob("PC-*.json")]
            ids += re.findall(r"(?m)^- Change: (PC-\d+)\b", _read(self.cfg.project.decisions))
            self.st.plan_change_seq = max((int(pc[3:]) for pc in ids if re.fullmatch(r"PC-\d{1,12}", pc)), default=0)
        self.st.plan_change_seq += 1
        self.save()  # reserve the id even if writing the proposal is interrupted
        return f"PC-{self.st.plan_change_seq:03d}"

    def _record_change(self, out: PlannerOutput, results: list[contract.EditResult], assessment: contract.Assessment) -> int | None:
        st, cfg = self.st, self.cfg
        rp = st.replan or {}
        source = rp.get("source")
        pc = self._next_change_id()
        diff_path = self.sd.plan / "changes" / f"{pc}.diff"
        atomic_write_text(diff_path, contract.unified_diff(cfg, results), root=self.sd.repo)
        diff_rel = f".bridge/plan/changes/{pc}.diff"
        affects = sorted(out.affects | assessment.affects)
        if source == "owner":
            outcome = "owner"
        elif assessment.weakens:
            outcome = "awaiting"
        elif not assessment.material:
            outcome = "applied"
        elif self.auto_approve:
            outcome = "autonomous"
        else:
            outcome = "awaiting"
        status = {
            "owner": f"OWNER DECISION ({rp.get('doc')})",
            "applied": "APPLIED (non-material)",
            "autonomous": contract.AUTONOMOUS,
            "awaiting": "AWAITING OWNER",
        }[outcome]
        decided_by = (
            f"planner (the owner's decisions in {rp.get('doc')})"
            if source == "owner"
            else f"planner (re-plan requested by the supervisor at exchange {rp.get('exchange')})"
        )
        why_wait = f"\n\nWhy it waits for the owner: {'; '.join(assessment.reasons)}" if outcome == "awaiting" and assessment.reasons else ""
        body = f"Reason: {out.reason}\n\n{out.ledger}".strip() + why_wait
        if outcome != "awaiting":
            contract.write_results(results, root=self.sd.repo)
            self._rehash_contract(results)
        dec, line = contract.append_decision(cfg.project.decisions, title=f"{pc} {out.title}", decided_by=decided_by, status=status, change=f"{pc} ({diff_rel})", body=body, root=self.sd.repo)
        if outcome == "owner":
            addressed = owner.addressed_decisions(rp["doc_text"])
            for item in owner.ledger_items(cfg.project.decisions):
                if item.kind == "decision" and item.ident in addressed:
                    contract.set_decision_status(cfg.project.decisions, item.ident, f"RESOLVED (owner decision {dec})", root=self.sd.repo)
        record: dict[str, Any] = {
            "id": pc,
            "title": out.title,
            "reason": out.reason,
            "material": assessment.material,
            "planner_material": out.material,
            "weakens": assessment.weakens,
            "reasons": assessment.reasons,
            "affects": affects,
            "edits": [asdict(e) for e in out.edits],
            "diff": diff_rel,
            "status": outcome,
            "dec": dec,
            "dec_line": line,
            "source": source,
            "exchange": st.exchange,
            "created": iso(self.now()),
            "open_item": None,
        }
        shown = ", ".join(display_token(t) for t in affects) or "see the diff"
        if outcome == "awaiting":
            item, _ = contract.append_open_item(
                cfg.project.open_items,
                root=self.sd.repo,
                title=f"{pc} {out.title} waits for the owner",
                status="OWNER-BLOCKED",
                body=(
                    f"The planner proposed a plan change that needs the owner's approval: "
                    f"{'it weakens an exit criterion or a threshold' if assessment.weakens else 'it is material'}.\n\n"
                    f"Reason: {out.reason}\nAffects: {shown}\nDiff: {diff_rel}\nLedger: {dec}\n\n"
                    f"Approve with `agent-bridge approve {pc}`, or reject with `agent-bridge approve --reject {pc} --reason \"...\"`. "
                    "Until then the affected requirements and phases are blocked."
                ),
            )
            record["open_item"] = item
            st.blocked.setdefault("changes", {})[pc] = affects
            if rp.get("token"):
                st.blocked.setdefault("change_phases", {})[pc] = [rp["token"]]
        else:
            record["applied_at"] = iso(self.now())
            if source != "owner":
                st.planner_queue.append(f"The plan changed: {pc} {out.title} ({dec}; diff {diff_rel}). Re-read the changed parts: {shown}.")
        self._save_change(record)
        if outcome == "awaiting":
            protected = self._change_copy(record)
            paths = {p.resolve() for p in cfg.contract_files()}
            protected["before"] = {self.rel(r.path): r.before_hash() for r in results if r.path.resolve() in paths}
            atomic_write_json(self.sd.trusted_changes / f"{pc}.json", protected, root=self.sd.control)
        self.j.review(f"PLAN CHANGE {pc} ({outcome}): {out.title}", f"{status}; affects {shown}; {dec}; diff {diff_rel}")
        if outcome == "awaiting":
            self.notify("needs_you", f"{pc} waits for your approval", out.title)
        self.j.event("plan_change", id=pc, outcome=outcome, affects=affects, dec=dec)
        if source == "owner":
            st.replans, st.replan_history = {}, {}
            st.blocked["phases"] = {}
            st.rotate["supervisor"] = "the owner's decisions were applied"
            st.complete = None
            st.replan = None
            st.review = None
            pl = st.planning or {}
            if pl.get("interview_for") == "decide":
                # The decide interview is over: left in place it would read as unfinished planning.
                for key in ("interview_for", "questions", "auto_answers", "fix"):
                    pl.pop(key, None)
                st.planning = pl if pl.get("stage") else None
            st.pending = new_pending(planner=[f"{out.kickoff.strip()}\n\n(The plan change is {pc}, recorded as {dec}; diff {diff_rel}.)"])
            st.phase = "BUILDER_TURN"
            self.save()
            return None
        if outcome == "awaiting":
            text = (
                f"{pc} {out.title}: NOT applied; it waits for the owner "
                f"({'it weakens an exit criterion or a threshold' if assessment.weakens else 'material change'}). "
                f"Recorded as {dec} and {record['open_item']}. Until the owner settles it, {shown} are blocked."
            )
        else:
            text = f"{pc} {out.title}: applied ({status}); recorded as {dec}; diff {diff_rel}. Affects: {shown}."
        if out.to_supervisor:
            text += f"\n\n{out.to_supervisor}"
        return self._answer_supervisor(text)

    # ------------------------------------------------------------------ hooks into the core loop

    def blocked_tokens(self) -> list[str]:
        return [f"{display_token(t)} ({reason})" for t, reason in sorted(self.blocked_map().items())]

    def supervisor_contract_blocks(self) -> list[Block]:
        blocks = []
        blocked = self.blocked_tokens()
        if blocked:
            blocks.append(Block("bridge", f"Blocked: {', '.join(blocked)}. Your SCOPE must avoid them."))
        phases = [h.title for h in contract.headings(_read(self.cfg.project.prd)) if contract.phase_token(h.title)]
        done = {contract.phase_token(d["phase"]) or d["phase"].lower() for d in self.st.phases_done}
        if phases and all(contract.phase_token(t) in done for t in phases):
            blocks.append(
                Block(
                    "bridge",
                    f"Every phase in the PRD is verified complete ({', '.join(phases)}). If nothing else in the contract is "
                    "open, the project is complete: write PROJECT COMPLETE. Items that only the owner can do do not keep it "
                    "open, and work outside the PRD is not a reason to re-plan.",
                )
            )
        return blocks

    def scope_violation(self, out: SupervisorOutput) -> str | None:
        blocked = self.blocked_map()
        if not blocked or out.complete:
            return None
        if out.scope and (hit := out.scope & set(blocked)):
            self._scope_hit = sorted(hit)
            return "scope"
        mentioned = scope_tokens(out.reply or "") & set(blocked)
        if mentioned:
            self.j.review(
                f"SUPERVISOR REPLY MENTIONS BLOCKED ITEMS at exchange {self.st.exchange}",
                f"{', '.join(display_token(t) for t in sorted(mentioned))} (sent: a mention can be a warning to stay away)",
            )
        return None

    def scope_nudge_text(self, out: SupervisorOutput) -> str:
        blocked = self.blocked_map()
        hit = ", ".join(f"{display_token(t)} ({blocked[t]})" for t in getattr(self, "_scope_hit", []))
        return (
            f"Your SCOPE ({out.scope_text}) includes blocked items: {hit}. They wait for the owner. Direct work outside "
            "them, use WAIT, or write SCOPE: none. Reply again in the required shape."
        )

    def scope_refused(self, out: SupervisorOutput) -> int:
        held = self.sd.plan / f"held-reply-{self.st.exchange:04d}.md"
        atomic_write_text(held, out.raw, root=self.sd.repo)
        return self.pause(
            "scope",
            f"the supervisor directed work into blocked items twice ({', '.join(display_token(t) for t in getattr(self, '_scope_hit', []))}); "
            f"its reply was held, not sent: {held}",
            resume="SUPERVISOR_TURN",
        )

    def before_builder_turn(self) -> None:
        self._contract_before = self._contract_contents() if self.st.contract else None

    def _contract_contents(self) -> dict[Path, bytes | None]:
        contents: dict[Path, bytes | None] = {}
        for path in self.cfg.contract_files():
            if path.is_relative_to(self.sd.repo):
                try:
                    contents[path] = read_file(self.sd.repo, path)
                except OSError:
                    contents[path] = None
        return contents

    def after_builder_audit(self, before: Snapshot, after: Snapshot) -> list[str]:
        if not self.st.contract or self._contract_before is None:
            return []
        contents = self._contract_contents()
        paths = sorted(p for p in contents if self._contract_before.get(p) != contents[p])
        if not paths:
            return []
        changed = [self.rel(p) for p in paths]
        diffs: list[str] = []
        hints: list[str] = []
        for path, name in zip(paths, changed):
            old, new = self._contract_before.get(path), contents[path]
            old_text, new_text = [(b or b"").decode("utf-8", errors="replace").splitlines(keepends=True) for b in (old, new)]
            preview = "".join(difflib.unified_diff(old_text, new_text, fromfile=f"before/{name}", tofile=f"after/{name}"))
            diffs.append(preview or f"{name}: bytes or file availability changed\n")
            if old is None:
                hints.append(f"{name}: no readable pre-turn copy; ask the owner before removing or replacing it.")
                continue
            saved = self.sd.control / "contract-before" / hashlib.sha256(old).hexdigest()
            if not saved.exists():
                atomic_write(self.sd.control, saved, old)
            if path.resolve() != path:
                hints.append(f"{name}: the path now resolves elsewhere; inspect it before restoring from {saved}.")
            else:
                hints.append(f"`cp {shlex.quote(str(saved))} {shlex.quote(str(path))}`")
        diff = "".join(diffs)[:3000]
        restore = "\n".join(hints)
        self.st.contract["drift"] = sorted(set(self.st.contract.get("drift", [])) | set(changed))
        self.j.review(f"CONTRACT CHANGED BY THE BUILDER at exchange {self.st.exchange}", f"{', '.join(changed)}\n{diff}\nPre-turn restore:\n{restore}")
        return [
            f"The builder changed {', '.join(changed)} during its turn. The contract changes only through the planner; have the "
            f"builder restore the pre-turn version unless the owner decided otherwise.\n{restore}\n{diff}"
        ]

    def on_phase_complete(self, phase: str) -> None:
        if self.st.contract is None:
            return
        dec, _ = contract.append_decision(
            self.cfg.project.decisions,
            root=self.sd.repo,
            title=f"{phase} complete",
            decided_by=f"supervisor (verified at exchange {self.st.exchange})",
            status="VERIFIED (phase boundary)",
            body="Recorded by agent-bridge from the supervisor's PHASE COMPLETE directive: the supervisor verified this phase's exit criteria in the repo.",
        )
        self.st.phases_done[-1]["dec"] = dec

    def status_lines(self) -> list[str]:
        """Contract facts for `status`."""
        lines = []
        c = self.st.contract
        if c:
            lines.append(f"contract:    approved {c.get('approved_at')} by {c.get('by')}" + (" (auto-approve)" if c.get("auto_approve") else ""))
            drift = contract.drifted(self.cfg, c.get("hashes", {}))
            if drift:
                lines.append(f"             changed since approval: {', '.join(drift)}")
        else:
            lines.append("contract:    not approved yet")
        for change in self.waiting_changes():
            lines.append(f"waiting:     {change['id']} {change['title']} (affects {', '.join(display_token(t) for t in change['affects']) or '?'})")
        for token, reason in self.st.blocked.get("phases", {}).items():
            lines.append(f"paused:      {display_token(token)} ({reason})")
        return lines


def load_questions(sd_plan: Path) -> str:
    files = sorted((p for p in sd_plan.glob("questions-*.md") if p.stem.removeprefix("questions-").isdigit()),
                   key=lambda p: int(p.stem.removeprefix("questions-")))
    return files[-1].read_text(encoding="utf-8", errors="replace") if files else ""


def to_json(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)
