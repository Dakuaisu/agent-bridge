"""The owner to-do (`review`) and the OWNER_REVIEW.md template (docs/DESIGN.md 6.10, section 11).

Reads every ledger and open-items format the three migrated projects use, plus agent-bridge's own.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_bridge.contract import headings
from agent_bridge.protocol import display_token

_ID = re.compile(r"\b([A-Z][A-Z0-9]{0,6}-\d+[a-z]?)\b")
_STATUS = re.compile(r"^[^\w\n]*Status\s*:[ \t]*(.*)$", re.MULTILINE | re.IGNORECASE)
_OWNER_REVIEW = re.compile(r"^[^\w\n]*Owner review\s*:[ \t]*(.*)$", re.MULTILINE | re.IGNORECASE)
_REVIEWED = re.compile(r"(?:APPROVED|REJECTED|OWNER DECISION|SUPERSEDED|RESOLVED)\b", re.IGNORECASE)
_REVIEW_OUTCOME = re.compile(r"(?:ACCEPTED|APPROVED|REJECTED|SUPERSEDED|RESOLVED|DONE|COMPLETE[D]?)\b", re.IGNORECASE)
_BLOCKED = re.compile(r"OWNER-BLOCKED\b", re.IGNORECASE)
_RESOLVED_HEADING = re.compile(r"(?:^|[:(—]\s*)RESOLVED\b", re.IGNORECASE)
_TABLE_TOKEN = re.compile(r"\\[\\|]|\|")
_TABLE_RULE = re.compile(r":?-{3,}:?")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


@dataclass
class TodoItem:
    kind: str  # decision | blocked | change
    ident: str
    title: str
    path: Path | None = None
    line: int | None = None
    detail: str = ""

    def where(self, repo: Path) -> str:
        if self.path is None:
            return ""
        try:
            rel = self.path.relative_to(repo)
        except ValueError:
            rel = self.path
        return f"{rel}:{self.line}" if self.line else str(rel)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def _sections(text: str) -> list[tuple[int, str, str]]:
    """(line number, heading title, the heading's own text up to the next heading of any level)."""
    lines = text.splitlines()
    heads = headings(text)
    out = []
    for i, h in enumerate(heads):
        end = heads[i + 1].line if i + 1 < len(heads) else len(lines)
        out.append((h.line + 1, h.title, "\n".join(lines[h.line + 1 : end])))
    return out


def _ident(title: str, line: int) -> str:
    m = _ID.search(title)
    return m.group(1) if m else f"line {line}"


def _clean_title(title: str) -> str:
    title = re.sub(r"\bAUTONOMOUS DECISION\s*-\s*owner to review:?\s*", "", title, flags=re.IGNORECASE)
    title = re.sub(r"^\s*(?:DEC-\d+|[A-Z][A-Z0-9]{0,6}-\d+[a-z]?)\s*", "", title)
    return title.strip(" -—:") or title


def _status_value(text: str) -> str:
    return text.strip().lstrip("*_` ")


def _table_cells(line: str) -> list[str]:
    text = line.strip()
    cells: list[str] = []
    cell: list[str] = []
    start = 0
    found_pipe = False
    for token in _TABLE_TOKEN.finditer(text):
        cell.append(text[start:token.start()])
        start = token.end()
        if token.group() == "|":
            found_pipe = True
            if token.start() > 0:
                cells.append("".join(cell).strip())
            cell.clear()
        else:
            cell.append(token.group()[1:])
    if not found_pipe:
        return []
    if cell or start < len(text):
        cells.append(("".join(cell) + text[start:]).strip())
    return cells


def table_rows(text: str) -> Iterator[tuple[int, list[str], list[str]]]:
    """Yield Markdown table body rows with their 1-based lines and headers."""
    header: list[str] = []
    previous: list[str] = []
    fence = ""
    for line, row in enumerate(text.splitlines(), 1):
        if match := _FENCE.match(row):
            ticks = match[1]
            if not fence:
                fence = ticks
            elif ticks[0] == fence[0] and len(ticks) >= len(fence) and not match[2].strip():
                fence = ""
            header = previous = []
            continue
        if fence:
            continue
        cells = _table_cells(row)
        if not cells:
            header = []
        elif len(previous) == len(cells) and all(_TABLE_RULE.fullmatch(cell) for cell in cells):
            header = previous
        elif header:
            yield line, header, cells
        previous = cells


def ledger_items(path: Path) -> list[TodoItem]:
    items = []
    for line, title, body in _sections(_read(path)):
        status_m = _STATUS.search(body)
        status = _status_value(status_m.group(1)) if status_m else ""
        autonomous = "AUTONOMOUS DECISION" in title.upper() or "AUTONOMOUS DECISION" in status.upper()
        awaiting = "AWAITING OWNER" in status.upper()
        if not (autonomous or awaiting):
            continue
        if _REVIEWED.match(status) or any(_REVIEW_OUTCOME.match(_status_value(m.group(1))) for m in _OWNER_REVIEW.finditer(body)):
            continue
        decided = re.search(r"(?im)^\W*Decided by:\s*(.+)$", body)
        items.append(
            TodoItem(
                kind="change" if awaiting else "decision",
                ident=_ident(title, line),
                title=_clean_title(title),
                path=path,
                line=line,
                detail=decided.group(1).strip() if decided else "",
            )
        )
    return items


def addressed_decisions(text: str) -> set[str]:
    """Ledger IDs explicitly named in answered D-items of a submitted owner document."""
    addressed = set()
    for _, title, body in _sections(text):
        if not re.match(r"^D\d+\b", title):
            continue
        answer = body.strip()
        if not answer or re.search(r"(?im)^\s*(?:Decision:\s*)?(?:<|accept as is\s*\||defer\b|pending\b|still blocked\b|TBD\b)", answer):
            continue
        # The template ends each heading with the item's own ID; the title before it may name other decisions.
        if m := re.search(r"\((DEC-\d+)\b[^()]*\)\s*$", title) or re.search(r"\b(DEC-\d+)\b", title):
            addressed.add(m[1])
    return addressed


def open_items(path: Path) -> list[TodoItem]:
    text = _read(path)
    items = []
    for line, title, body in _sections(text):
        status_m = _STATUS.search(body)
        status = _status_value(status_m.group(1)) if status_m else ""
        blocked = _BLOCKED.match(status) or _BLOCKED.search(title)
        resolved = _REVIEWED.match(status) or (not status and _RESOLVED_HEADING.search(title))
        if blocked and not resolved:
            items.append(TodoItem("blocked", _ident(title, line), re.sub(r"[:(]?\s*OWNER-BLOCKED.*$", "", title, flags=re.IGNORECASE).strip(" :-—") or title, path, line))
    for i, header, cells in table_rows(text):
        if len(cells) < 2:
            continue
        status = next((cell for column, cell in zip(header, cells) if column.casefold() == "status"), cells[1])
        if _BLOCKED.match(_status_value(status)):
            summary = re.sub(r"^OWNER-BLOCKED\b:?\s*", "", cells[1], flags=re.IGNORECASE) or status
            items.append(TodoItem("blocked", cells[0] or f"line {i}", summary[:160] + ("..." if len(summary) > 160 else ""), path, i))
    return items


def change_items(changes: list[dict[str, Any]]) -> list[TodoItem]:
    return [
        TodoItem(
            "change",
            c["id"],
            c.get("title", ""),
            detail=f"affects {', '.join(display_token(t) for t in c.get('affects', [])) or '?'}; diff {c.get('diff')}",
        )
        for c in changes
        if c.get("status") == "awaiting"
    ]


def collect(decisions: Path, open_docs: list[Path], changes: list[dict[str, Any]]) -> dict[str, list[TodoItem]]:
    ledger = ledger_items(decisions)
    return {
        "decisions": [i for i in ledger if i.kind == "decision"],
        "blocked": [item for doc in open_docs for item in open_items(doc)],
        "changes": change_items(changes),
    }


def render_todo(project: str, repo: Path, found: dict[str, list[TodoItem]], now: datetime) -> str:
    out = [f"# Owner to-do: {project} ({now:%Y-%m-%d %H:%M})", ""]
    out += [f"## Decisions to review ({len(found['decisions'])})", ""]
    for i in found["decisions"]:
        by = f"; decided by {i.detail}" if i.detail else ""
        out.append(f"- [ ] {i.ident} {i.title} ({i.where(repo)}{by})")
    out += ["", f"## OWNER-BLOCKED items ({len(found['blocked'])})", ""]
    out += [f"- [ ] {i.ident} {i.title} ({i.where(repo)})" for i in found["blocked"]]
    out += ["", f"## Plan changes waiting for you ({len(found['changes'])})", ""]
    out += [
        f"- [ ] {i.ident} {i.title} ({i.detail}): `agent-bridge approve {i.ident}`, or `agent-bridge approve --reject {i.ident} --reason \"...\"`"
        for i in found["changes"]
    ]
    out += ["", "Write your decisions in an OWNER_REVIEW.md (`agent-bridge review --template docs/OWNER_REVIEW.md`), then `agent-bridge decide docs/OWNER_REVIEW.md`.", ""]
    return "\n".join(out)


def review_template(repo: Path, found: dict[str, list[TodoItem]], now: datetime) -> str:
    out = [
        f"# Owner review — {now:%Y-%m-%d}",
        "",
        "The decisions below are OWNER DECISIONS. Where one conflicts with the PRD, the decision wins; the planner",
        "records each one in the ledger as an OWNER DECISION. The project's rules still apply.",
        "",
    ]
    for n, i in enumerate(found["decisions"], 1):
        out += [f"## D{n} — {i.title} ({i.ident}, {i.where(repo)})", "", "Decision: accept as is | change: ...", ""]
    if not found["decisions"]:
        out += ["## D1 — <your decision>", "", "<what to do>", ""]
    if found["blocked"]:
        out += ["## OWNER-BLOCKED items", ""]
        out += [f"- {i.ident} {i.title}: <done by the owner / still blocked / decision>" for i in found["blocked"]]
        out.append("")
    out += ["## Done when", ""]
    count = max(1, len(found["decisions"]))
    out += [f"- [ ] D{n} applied, committed, and recorded in the ledger" for n in range(1, count + 1)]
    out += ["- [ ] Tests pass; the open items and the ledger agree", ""]
    return "\n".join(out)
