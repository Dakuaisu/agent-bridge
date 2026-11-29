from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_bridge.backends.base import ToolCall
from agent_bridge.backends.fake import FakeStep
from agent_bridge.clock import FakeClock
from agent_bridge.engine import State
from agent_bridge.repo import Repo

from conftest import git
from harness import DONE, make_engine, ok, review_log


def test_a_modified_file_in_another_encoding_is_snapshotted(repo: Path) -> None:
    (repo / "data.csv").write_bytes(b"name\ncaf\xe9\n")
    git(repo, "add", "data.csv")
    git(repo, "commit", "-q", "-m", "latin-1 fixture")
    (repo / "data.csv").write_bytes(b"name\ncaf\xe9\nna\xefve\n")
    r = Repo(repo)
    first = r.snapshot()
    assert first.fingerprint() == r.snapshot().fingerprint()
    diffs = r.diffs()
    (repo / "data.csv").write_bytes(b"name\ncaf\xe8\nna\xefve\n")
    assert r.diffs() != diffs
    assert r.snapshot().fingerprint() != first.fingerprint()


def test_an_exchange_completes_with_a_non_utf8_file_modified(repo: Path, clock: FakeClock) -> None:
    (repo / "data.csv").write_bytes(b"caf\xe9\n")
    git(repo, "add", "data.csv")
    git(repo, "commit", "-q", "-m", "latin-1 fixture")
    (repo / "data.csv").write_bytes(b"caf\xe9 au lait\n")
    eng = make_engine(repo, clock, builder=["did it"], supervisor=[DONE])
    eng.kickoff("go")
    assert eng.run() == 0
    assert State.load(eng.sd.state).phase == "COMPLETE"


def test_a_commit_message_in_another_encoding_is_read(repo: Path) -> None:
    r = Repo(repo)
    before = r.head()
    git(repo, "config", "i18n.commitEncoding", "ISO-8859-1")
    (repo / "f.txt").write_text("x\n")
    git(repo, "add", "f.txt")
    subprocess.run(["git", "commit", "-q", "-F", "-"], cwd=repo, input=b"caf\xe9\n", check=True)
    assert [c.subject for c in r.new_commits(before, r.head())] == ["caf\ufffd"]


def test_rewriting_an_untracked_file_is_a_change(repo: Path) -> None:
    (repo / "new_module.py").write_text("x = 1\n")
    (repo / "caf\u00e9.txt").write_text("one\n")
    r = Repo(repo)
    before = r.snapshot()
    (repo / "new_module.py").write_text("x = 2\n")
    after = r.snapshot()
    assert after.fingerprint() != before.fingerprint()
    assert r.changed_paths(before, after) == ["new_module.py"]
    (repo / "caf\u00e9.txt").write_text("two\n")
    assert r.changed_paths(after, r.snapshot()) == ["caf\u00e9.txt"]


def test_a_second_change_to_a_modified_binary_file_is_a_change(repo: Path) -> None:
    (repo / "model.bin").write_bytes(b"\0\1\2\3")
    git(repo, "add", "model.bin")
    git(repo, "commit", "-q", "-m", "binary")
    (repo / "model.bin").write_bytes(b"\0\1\2\4")
    r = Repo(repo)
    before = r.snapshot()
    (repo / "model.bin").write_bytes(b"\0\1\2\5")
    after = r.snapshot()
    assert after.fingerprint() != before.fingerprint()
    assert r.changed_paths(before, after) == ["model.bin"]


def test_a_second_edit_of_a_staged_file_before_the_first_commit_is_a_change(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    git(fresh, "init", "-q", "-b", "main")
    (fresh / "a.txt").write_text("one\n")
    git(fresh, "add", "a.txt")
    (fresh / "a.txt").write_text("two\n")
    r = Repo(fresh)
    before = r.snapshot()
    (fresh / "a.txt").write_text("three\n")
    after = r.snapshot()
    assert after.status == before.status == {"a.txt": "AM"}
    assert after.fingerprint() != before.fingerprint()
    assert r.changed_paths(before, after) == ["a.txt"]


def test_status_reads_names_unquoted_and_in_any_encoding(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git(repo, "mv", "README.md", "READ ME.md")
    assert Repo(repo).status() == {"READ ME.md": "R "}
    r = Repo(repo)
    monkeypatch.setattr(r, "raw", lambda *args: b"?? caf\xe9.txt\0R  new.txt\0old.txt\0")
    assert r.status() == {r"caf\xe9.txt": "??", "new.txt": "R "}


def test_ignored_files_and_tool_folders_are_not_changes(repo: Path) -> None:
    (repo / ".gitignore").write_text("build/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-q", "-m", "ignore build")
    for folder in ("build", ".bridge", ".omo"):
        (repo / folder).mkdir(exist_ok=True)
        (repo / folder / "out.txt").write_text("one\n")
    r = Repo(repo)
    before = r.snapshot()
    for folder in ("build", ".bridge", ".omo"):
        (repo / folder / "out.txt").write_text("two, longer\n")
    assert r.snapshot().fingerprint() == before.fingerprint()


def test_builder_turns_on_an_untracked_file_are_not_idle(repo: Path, clock: FakeClock) -> None:
    def turn(n: int) -> FakeStep:
        return FakeStep(text=f"draft {n}", files={"new_module.py": f"x = {n}\n"}, tool_calls=[ToolCall("Write", "new_module.py")])

    eng = make_engine(repo, clock, builder=[turn(n) for n in range(4)], supervisor=[ok("go")] * 3 + [DONE])
    eng.kickoff("go")
    assert eng.run() == 0
    assert State.load(eng.sd.state).counters["unchanged"] == 0
    assert "BUILDER WROTE BUT THE REPO DID NOT CHANGE" not in review_log(repo)
    assert not any("changed nothing in the repo" in m for m in eng.backends["supervisor"].sent)
