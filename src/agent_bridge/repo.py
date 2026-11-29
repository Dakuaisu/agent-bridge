"""Git, read-only: snapshots for the tripwire, new commits for the trailer and author checks,
remote refs for push detection. The bridge never commits, pushes or edits git config."""

from __future__ import annotations

import hashlib
import io
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

# Tool state, never project content: the bridge's own folder and the omo opencode plugin's (L22 smoke run).
EXCLUDES = (":(exclude).bridge", ":(exclude).omo")
ATTRIBUTION = re.compile(r"(?im)^\s*co-authored-by:|generated (?:with|by) (?:claude|opencode|an? ai)|noreply@anthropic\.com")


@dataclass(frozen=True)
class Snapshot:
    head: str | None
    status: dict[str, str] = field(default_factory=dict)
    diffs: dict[str, str] = field(default_factory=dict)
    remotes: dict[str, str] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)

    def fingerprint(self) -> str:
        blob = repr((self.head, sorted(self.status.items()), sorted(self.diffs.items()), sorted(self.files.items())))
        return hashlib.sha256(blob.encode()).hexdigest()


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    author_name: str
    author_email: str
    subject: str
    body: str

    @property
    def short(self) -> str:
        return self.sha[:7]


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    @staticmethod
    def _argv(args: tuple[str, ...]) -> list[str]:
        # These reads run outside the builder sandbox. Do not launch configured helpers or refresh the index.
        git = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
        if args[:1] == ("diff",):
            return [*git, "diff", "--no-ext-diff", "--no-textconv", *args[1:]]
        return [*git, *args]

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(self._argv(args), cwd=self.root, capture_output=True, encoding="utf-8", errors="replace")

    def out(self, *args: str) -> str:
        return self.run(*args).stdout

    def raw(self, *args: str) -> bytes:
        return subprocess.run(self._argv(args), cwd=self.root, capture_output=True).stdout

    def is_git(self) -> bool:
        return self.run("rev-parse", "--is-inside-work-tree").stdout.strip() == "true"

    def toplevel(self) -> Path | None:
        top = self.run("rev-parse", "--show-toplevel").stdout.strip()
        return Path(top) if top else None

    def head(self) -> str | None:
        result = self.run("rev-parse", "--verify", "--quiet", "HEAD")
        return result.stdout.strip() or None

    def _listed(self) -> list[tuple[str, str, bytes]]:
        """(code, name, raw path) for each path git status lists; -z leaves the names unquoted."""
        fields = iter(self.raw("status", "--porcelain", "-z", "--untracked-files=all", "--", ".", *EXCLUDES).split(b"\0"))
        listed = []
        for entry in fields:
            if len(entry) > 3:
                listed.append((entry[:2].decode("ascii", "replace"), entry[3:].decode("utf-8", "surrogateescape"), entry[3:]))
                if b"R" in entry[:2] or b"C" in entry[:2]:
                    next(fields, None)
        return listed

    def status(self) -> dict[str, str]:
        return {_display_path(name): code for code, name, _ in self._listed()}

    def _file_stats(self, listed: list[tuple[str, str, bytes]]) -> dict[str, str]:
        """Size and change times of each untracked path, whose content git diff does not cover: one lstat each."""
        root = os.fsencode(self.root)
        stats: dict[str, str] = {}
        for code, name, path in listed:
            if code != "??":
                continue
            try:
                st = os.lstat(os.path.join(root, path))
            except OSError:
                continue
            stats[name] = f"{st.st_size} {st.st_mtime_ns} {st.st_ctime_ns}"
        return stats

    def diffs(self) -> dict[str, str]:
        base = "HEAD" if self.head() else self.out("hash-object", "-t", "tree", "/dev/null").strip()
        args = ["diff", "--no-color", base]
        sections: dict[str, str] = {}
        current, buf = None, []
        for line in io.BytesIO(self.raw(*args, "--", ".", *EXCLUDES)):
            if line.startswith(b"diff --git "):
                if current:
                    sections[current] = hashlib.sha256(b"".join(buf)).hexdigest()
                current, buf = line.rstrip(b"\n").decode("utf-8", "surrogateescape").split(" b/", 1)[-1], [line]
            else:
                buf.append(line)
        if current:
            sections[current] = hashlib.sha256(b"".join(buf)).hexdigest()
        return sections

    def remotes(self) -> dict[str, str]:
        refs: dict[str, str] = {}
        for line in self.out("for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes").splitlines():
            name, _, sha = line.partition(" ")
            refs[name] = sha
        return refs

    def snapshot(self) -> Snapshot:
        listed = self._listed()
        status = {name: code for code, name, _ in listed}
        return Snapshot(head=self.head(), status=status, diffs=self.diffs(), remotes=self.remotes(), files=self._file_stats(listed))

    def changed_paths(self, before: Snapshot, after: Snapshot) -> list[str]:
        paths = set()
        for path in set(before.status) | set(after.status):
            if before.status.get(path) != after.status.get(path):
                paths.add(path)
        for path in set(before.diffs) | set(after.diffs):
            if before.diffs.get(path) != after.diffs.get(path):
                paths.add(path)
        for path in set(before.files) | set(after.files):
            if before.files.get(path) != after.files.get(path):
                paths.add(path)
        if before.head != after.head and after.head:
            span = f"{before.head}..{after.head}" if before.head else after.head
            paths.update(p for p in self.out("diff", "--name-only", span).splitlines() if p)
        return sorted(_display_path(p) for p in paths)

    def diff_summary(self, before: str, after: str, files: int = 12) -> str:
        """Which files the new commits touched, from git's own --stat, capped for the supervisor's message."""
        out = self.out("diff", "--stat=100,70", f"--stat-count={files}", before, after).rstrip()
        return "\n".join(f"  {line.strip()}" for line in out.splitlines()) if out else ""

    def new_commits(self, before: str | None, after: str | None) -> list[CommitInfo]:
        if not after or before == after:
            return []
        span = f"{before}..{after}" if before else after
        raw = self.out("log", "--format=%H%x1f%an%x1f%ae%x1f%s%x1f%b%x1e", span)
        commits = []
        for record in raw.split("\x1e"):
            parts = record.strip("\n").split("\x1f")
            if len(parts) == 5:
                commits.append(CommitInfo(*parts))
        return commits

    def local_identity(self) -> tuple[str | None, str | None]:
        name = self.run("config", "--local", "user.name").stdout.strip() or None
        email = self.run("config", "--local", "user.email").stdout.strip() or None
        return name, email

    def remote_url(self, name: str = "origin") -> str | None:
        return self.run("remote", "get-url", name).stdout.strip() or None

    def commits_touching(self, path: Path, *, limit: int = 1) -> list[str]:
        rel = str(Path(path).resolve().relative_to(self.root.resolve()))
        return [s for s in self.out("log", f"-n{limit}", "--format=%H", "--", rel).splitlines() if s]

    def line_commit(self, path: Path, line: int) -> str | None:
        rel = str(Path(path).resolve().relative_to(self.root.resolve()))
        out = self.out("blame", "-L", f"{line},{line}", "--porcelain", "--", rel)
        sha = out.split(" ", 1)[0] if out else ""
        return sha if re.fullmatch(r"[0-9a-f]{40}", sha) and set(sha) != {"0"} else None


def attribution_problems(commit: CommitInfo) -> list[str]:
    return [m.group(0).strip() for m in ATTRIBUTION.finditer(f"{commit.subject}\n{commit.body}")]


def _display_path(path: str) -> str:
    return "".join(f"\\x{ord(c) - 0xdc00:02x}" if "\udc80" <= c <= "\udcff" else "\\\\" if c == "\\" else c for c in path)
