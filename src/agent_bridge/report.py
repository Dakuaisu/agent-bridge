"""The owner-review report (docs/DESIGN.md 6.10). Every fact comes from the repo, the ledger, the
state and the logs; nothing is taken from an agent's prose."""

from __future__ import annotations

import os
import re
from datetime import datetime
from itertools import count
from pathlib import Path
from agent_bridge.safe_write import reserve, unlink
from typing import Any, Final

from agent_bridge import owner
from agent_bridge.config import Config, format_duration
from agent_bridge.protocol import display_token
from agent_bridge.repo import Repo
from agent_bridge.statedir import StateDir, atomic_write_text

WARNING_GROUPS = [
    ("Tripwire: a read-only role's turn changed the repo or used write tools", re.compile(
        r"(?:(?:PLANNER|SUPERVISOR) (?:TURN CHANGED THE REPO|USED WRITE TOOLS)"
        r"|REPO CHANGED DURING (?:PLANNER|SUPERVISOR) TURN)\b"
    )),
    ("Served-model mismatches", re.compile(r"MODEL MISMATCH\b")),
    ("Contract drift", re.compile(r"CONTRACT CHANGED\b")),
    ("Danger commands", re.compile(r"DANGER COMMAND\b")),
    ("Commit attribution and authors", re.compile(r"(?:COMMIT (?:ATTRIBUTION|AUTHOR)|REMOTE REFS MOVED)\b")),
    ("Question tool aborts", re.compile(r"QUESTION TOOL\b")),
    ("Usage limits", re.compile(r"USAGE LIMIT\b")),
    ("Pauses", re.compile(r"(?:PAUSED|RE-PLAN CAP REACHED)\b")),
]
_REVIEW_ENTRY = re.compile(r"^=== (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (.*?) ===$", re.MULTILINE)
# Match full writer headings so similarly worded warnings stay visible.
_ROUTINE_REVIEW_HEADING: Final = re.compile(
    r"CONTRACT APPROVED \((?:owner|planner \(the owner chose --auto-approve\))\)"
    r"|CONTRACT RE-APPROVED \(owner\)"
    r"|PLAN CHANGE PC-[0-9]{3,} APPROVED by the owner"
    r"|PHASE RECORDED AS COMPLETE: .+ \(owner, DEC-[0-9]+\)"
    r"|PHASE COMPLETE: .+ \(verified by the supervisor at exchange [0-9]+\)"
    r"|PROJECT COMPLETE at exchange [0-9]+"
    r"|(?:BUILDER|PLANNER) ROTATED \(.+\)"
    r"|(?:BUILDER|SUPERVISOR|PLANNER) SWITCHED"
)


def github_base(url: str | None) -> str | None:
    if not url:
        return None
    m = re.match(r"(?:git@github\.com:|https://github\.com/)([^/]+)/(.+?)(?:\.git)?$", url.strip())
    return f"https://github.com/{m.group(1)}/{m.group(2)}" if m else None


class Linker:
    def __init__(self, repo: Repo, report_dir: Path) -> None:
        self.repo = repo
        self.report_dir = report_dir
        self.github = github_base(repo.remote_url())

    def file(self, path: Path | None, line: int | None) -> str:
        if path is None:
            return ""
        try:
            rel = path.resolve().relative_to(self.repo.root.resolve())
        except ValueError:
            rel = path
        target = os.path.relpath(path.resolve(), self.report_dir.resolve())
        anchor = f"#L{line}" if line else ""
        label = f"{rel}:{line}" if line else str(rel)
        return f"[{label}]({target}{anchor})"

    def commit(self, sha: str | None) -> str:
        if not sha:
            return "not committed yet"
        short = sha[:7]
        return f"[{short}]({self.github}/commit/{sha})" if self.github else short

    def line_commit(self, path: Path | None, line: int | None) -> str:
        if path is None or not line or not path.exists():
            return self.commit(None)
        return self.commit(self.repo.line_commit(path, line))

    def text_commit(self, path: Path, text: str) -> str:
        needle = next((ln.strip() for ln in text.splitlines() if len(ln.strip()) > 8), "")
        if not needle:
            return self.commit(None)
        rel = str(path.resolve().relative_to(self.repo.root.resolve()))
        sha = self.repo.out("log", "-n1", "--format=%H", "-S", needle, "--", rel).strip()
        return self.commit(sha or None)


def parse_results(path: Path) -> tuple[list[dict[str, str]], str | None]:
    """Rows of the results register; the second value explains a missing or unreadable register."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return [], f"there is no results register ({path.name} does not exist)"
    except OSError as e:
        return [], f"cannot read results register ({path.name}): {e}"
    rows = []
    for _, header, cells in owner.table_rows(text):
        keys = {value.strip(" *_`").casefold() for value in header}
        if not ({"value", "kind"} <= keys and keys & {"id", "result id"}
                and keys & {"what", "what was measured", "measurement", "metric", "measure"}):
            continue
        rows.append({key.strip(" *_`").casefold(): cell for key, cell in zip(header, cells)})
    if not rows:
        return [], f"the results register ({path.name}) has no rows"
    return rows, None


def _col(row: dict[str, str], *names: str) -> str:
    for key, value in row.items():
        if any(n in key for n in names):
            return value
    return ""


def review_entries(path: Path, since: str | None) -> list[tuple[str, str]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    cutoff = since[:19].replace("T", " ") if since else ""
    return [(m.group(1), m.group(2)) for m in _REVIEW_ENTRY.finditer(text) if m.group(1) >= cutoff]


def review_warnings(path: Path, since: str | None) -> list[tuple[str, str]]:
    """Read warnings without removing routine approvals or milestones from the audit."""
    return [(ts, title) for ts, title in review_entries(path, since) if not _ROUTINE_REVIEW_HEADING.fullmatch(title)]


def _money(entry: dict[str, Any]) -> str:
    return f"${entry['cost_usd']:.2f}" if "cost_usd" in entry else "not reported"


def usage_lines(usage: dict[str, Any], *, open_sessions: set[str] | None = None) -> list[str]:
    """Lifetime, current-run, per-role and per-session usage; the sessions and the untracked rest add up to the lifetime."""
    if not usage.get("turns"):
        return ["No agent turns recorded yet."]
    run = usage.get("run") or {}
    out = [f"{'project':<12} {usage['turns']:>5} turns  {_money(usage):>13}"]
    if run.get("turns"):
        out.append(f"{'last run':<12} {run['turns']:>5} turns  {_money(run):>13}  since {str(run.get('started', ''))[:16].replace('T', ' ')}")
    out += ["", "BY ROLE"]
    for role, r in (usage.get("roles") or {}).items():
        tokens = f"  {r.get('input_tokens', 0) + r.get('cache_read_input_tokens', 0) + r.get('cache_creation_input_tokens', 0):,} in / {r.get('output_tokens', 0):,} out"
        out.append(f"{role:<12} {r.get('turns', 0):>5} turns  {_money(r):>13}{tokens}")
    sessions = usage.get("sessions") or {}
    out += ["", "BY SESSION (newest first)"]
    for sid, s in reversed(sessions.items()):
        state = "" if open_sessions is None or sid in open_sessions else "  retired"
        out.append(f"{s['role']:<12} {s['turns']:>5} turns  {_money(s):>13}  {s.get('model', '?')}  {sid}{state}")
    turns = usage["turns"] - sum(s["turns"] for s in sessions.values())
    if turns > 0:
        rest = usage.get("cost_usd", 0.0) - sum(s.get("cost_usd", 0.0) for s in sessions.values())
        out.append(f"{'(earlier)':<12} {turns:>5} turns  {_money({'cost_usd': max(0.0, rest)}) if 'cost_usd' in usage else 'not reported':>13}  before sessions were tracked")
    return [*out, "", "Costs are the engines' API prices. On a subscription this is not what you are billed."]


def write_report(cfg: Config, sd: StateDir, state: Any, *, now: datetime, out: Path | None = None) -> Path:
    if out is not None:
        atomic_write_text(out, render_report(cfg, sd, state, now=now, report_dir=out.parent), root=sd.repo)
        return out
    text = render_report(cfg, sd, state, now=now, report_dir=sd.reports)
    for n in count():
        suffix = f"-{n:04d}" if n else ""
        path = sd.reports / f"{now:%Y%m%d-%H%M%S}{suffix}.md"
        try:
            reserve(sd.repo, path)
        except FileExistsError:
            continue
        try:
            atomic_write_text(path, text, root=sd.repo)
        except OSError:
            unlink(sd.repo, path)
            raise
        break
    atomic_write_text(sd.report, render_report(cfg, sd, state, now=now, report_dir=sd.report.parent), root=sd.repo)
    return path


def render_report(cfg: Config, sd: StateDir, state: Any, *, now: datetime, report_dir: Path) -> str:
    repo = Repo(cfg.project.repo)
    link = Linker(repo, report_dir)
    contract_info = state.contract or {}
    changes = sd.plan_changes(state.blocked)
    found = owner.collect(cfg.project.decisions, [cfg.project.open_items], changes)
    first = state.first_launch
    lines = [f"# Owner-review report: {cfg.project.name}", "", f"Generated {now:%Y-%m-%d %H:%M} by agent-bridge from the repo, the ledger and `.bridge/`.", ""]

    lines += ["## 1. Summary", ""]
    complete = state.complete or {}
    lines.append(f"- State: {state.phase}" + (f" (PROJECT COMPLETE at exchange {complete.get('exchange')}, {complete.get('at')})" if complete else ""))
    if contract_info:
        lines.append(f"- Contract approved {contract_info.get('approved_at')} by {contract_info.get('by')}" + (" under --auto-approve" if contract_info.get("auto_approve") else ""))
    else:
        lines.append("- Contract: not approved")
    for done in state.phases_done:
        dec = f", {done['dec']}" if done.get("dec") else ""
        if done.get("by") == "owner":
            lines.append(f"- {done['phase']}: recorded as complete by the owner, finished before agent-bridge ({done['at']}{dec})")
        else:
            lines.append(f"- {done['phase']}: verified complete by the supervisor at exchange {done['exchange']} ({done['at']}{dec})")
    lines.append(f"- Exchanges: {state.exchange}")
    usage = getattr(state, "usage", None) or {}
    if usage.get("turns"):
        cost = f"${usage['cost_usd']:.2f} at API prices" if "cost_usd" in usage else "cost not reported by the engines"
        lines.append(f"- Usage: {usage['turns']} agent turns, {cost} (on a subscription this is not what is billed)")
    if first:
        started = datetime.fromisoformat(first)
        lines.append(f"- Wall time since the first launch: {format_duration(int((now - started).total_seconds()))} (from {first})")
    else:
        lines.append("- Wall time since the first launch: unknown (no saved first launch)")
    for role in ("planner", "supervisor", "builder"):
        r = cfg.role(role)
        enforced = "n/a (writes)" if role == "builder" else ("enforced: --tools Read,Grep,Glob" if r.engine == "claude-code" else "read-only by instruction only")
        lines.append(f"- {role}: {r.engine} {r.engine_model()}; read-only: {enforced}")
    since = contract_info.get("approved_at")
    rotations = sorted(
        (p for p in sd.review_log.parent.glob("review.log.*") if re.fullmatch(r"\.[1-9][0-9]*", p.suffix) and not p.is_symlink() and p.is_file()),
        key=lambda p: int(p.suffix[1:]),
        reverse=True,
    )
    review_logs = [*rotations, sd.review_log]
    warnings = [entry for path in review_logs for entry in review_warnings(path, since)]
    scope = "since approval" if since else "without an approval cutoff"
    lines += [f"- Warnings in review.log {scope}: {len(warnings)} (including retained rotations)", ""]

    lines += [f"## 2. Decisions to review ({len(found['decisions'])})", ""]
    for i in found["decisions"]:
        by = f" Decided by: {i.detail}." if i.detail else ""
        lines.append(f"- [ ] **{i.ident}** {i.title}.{by} {link.file(i.path, i.line)}, commit {link.line_commit(i.path, i.line)}")
    if not found["decisions"]:
        lines.append("None.")
    lines.append("")

    lines += [f"## 3. OWNER-BLOCKED items ({len(found['blocked'])})", ""]
    for i in found["blocked"]:
        lines.append(f"- [ ] **{i.ident}** {i.title}. {link.file(i.path, i.line)}, commit {link.line_commit(i.path, i.line)}")
    if not found["blocked"]:
        lines.append("None.")
    lines.append("")

    lines += [f"## 4. Plan changes ({len(changes)})", ""]
    for c in changes:
        if not isinstance(c, dict):
            continue
        affects = ", ".join(display_token(t) for t in c.get("affects", [])) or "?"
        ledger = link.file(cfg.project.decisions, c.get("dec_line"))
        if c.get("status") in ("applied", "autonomous", "owner", "approved") and c.get("edits"):
            edit = c["edits"][0]
            target = cfg.project.repo / edit["path"]
            carried = link.text_commit(target, "\n".join(ln for ln in edit["replace"].splitlines() if ln not in edit["find"].splitlines()) or edit["replace"])
        else:
            carried = "not applied"
        diff_path = cfg.project.repo / c.get("diff", "")
        lines.append(
            f"- **{c['id']}** {c.get('title')}: {c.get('status')}; affects {affects}; {c.get('dec')} {ledger}; "
            f"diff {link.file(diff_path, None)}; commit {carried}"
        )
    if not changes:
        lines.append("None.")
    lines.append("")

    rows, missing = parse_results(cfg.project.results)
    lines += ["## 5. Results: development vs real", ""]
    if missing:
        lines += [f"No results to report: {missing}.", ""]
    else:
        groups: dict[str, list[dict[str, str]]] = {"real": [], "development": [], "unlabelled": []}
        for row in rows:
            kind = row.get("kind", "").strip(" *_`").casefold()
            key = {"real": "real", "development": "development", "dev": "development"}.get(kind, "unlabelled")
            groups[key].append(row)
        for key, title in (("real", "Real results"), ("development", "Development results (never presented as real)"), ("unlabelled", "Rows with no valid kind (fix the register)")):
            lines += [f"### {title} ({len(groups[key])})", ""]
            for row in groups[key]:
                lines.append(
                    f"- {_col(row, 'id') or '?'}: {_col(row, 'what', 'measure', 'metric') or '?'} = {_col(row, 'value') or '?'}; "
                    f"run {_col(row, 'run', 'artifact') or '?'}; commit {_col(row, 'commit') or '?'}"
                )
            if not groups[key]:
                lines.append("None.")
            lines.append("")

    lines += ["## 6. Warnings since the contract was approved" if since else "## 6. Warnings", ""]
    lines.append(f"Approval cutoff (inclusive): `{since}`." if since else "No approval cutoff: no contract approval timestamp is recorded.")
    lines += ["Only retained logs are included; older entries may have been rotated out.", ""]
    grouped: dict[str, list[tuple[str, str]]] = {}
    for ts, title in warnings:
        name = next((n for n, rx in WARNING_GROUPS if rx.match(title)), "Other")
        grouped.setdefault(name, []).append((ts, title))
    for name, entries in grouped.items():
        lines += [f"### {name} ({len(entries)})", ""] + [f"- {ts} {title}" for ts, title in entries] + [""]
    if not grouped:
        lines += ["None.", ""]
    sources = [link.file(path, None) for path in review_logs if path.is_file()] + [link.file(sd.loop_log, None)]
    lines.append(f"Full detail: {', '.join(sources)}.")
    return "\n".join(lines) + "\n"
