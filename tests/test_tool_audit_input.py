from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge.backends.base import Reply, ToolCall
from agent_bridge.backends.claude_code import _StreamParser
from agent_bridge.backends.opencode import _EventParser
from agent_bridge.engine import Engine, _shell_write_targets
from agent_bridge.repo import Snapshot

from harness import make_engine, review_log


@pytest.mark.parametrize("adapter", ["opencode", "claude"])
@pytest.mark.parametrize("destination", ["inside", "outside"])
def test_long_tool_command_is_audited_complete_but_display_is_bounded(adapter: str, destination: str) -> None:
    home = Path.home().resolve()
    repo = home / ("project-" + "r" * 80)
    target = repo / "output" if destination == "inside" else home / "outside" / "output"
    command = "cp " + "x" * 450 + " " + str(target)
    events = []
    if adapter == "opencode":
        parser = _EventParser(events.append)
        event = {"type": "tool_use", "part": {"tool": "bash", "state": {"input": {"command": command}, "status": "completed"}}}
    else:
        parser = _StreamParser(events.append)
        event = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}
    parser.feed(json.dumps(event))
    stub = SimpleNamespace(cfg=SimpleNamespace(project=SimpleNamespace(repo=repo)), j=SimpleNamespace(review=lambda *args: None), st=SimpleNamespace(exchange=1))
    writes = Engine._outside_repo(stub, Reply(text="", session_id="s", tool_calls=parser.tools))
    assert bool(writes) is (destination == "outside")
    assert parser.tools[0].summary == command[:500]
    assert parser.tools[0].command == command
    assert events[0].text == command[:500]


@pytest.mark.parametrize("adapter", ["opencode", "claude"])
def test_outside_write_after_display_limit_is_detected(adapter: str) -> None:
    home = Path.home().resolve()
    repo = home / "project"
    command = "true " + "x" * 500 + "; touch " + str(home / "outside" / "output")
    if adapter == "opencode":
        parser = _EventParser(lambda event: None)
        event = {"type": "tool_use", "part": {"tool": "bash", "state": {"input": {"command": command}, "status": "completed"}}}
    else:
        parser = _StreamParser(lambda event: None)
        event = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}
    parser.feed(json.dumps(event))
    stub = SimpleNamespace(cfg=SimpleNamespace(project=SimpleNamespace(repo=repo)), j=SimpleNamespace(review=lambda *args: None), st=SimpleNamespace(exchange=1))
    writes = Engine._outside_repo(stub, Reply(text="", session_id="s", tool_calls=parser.tools))
    assert len(writes) == 1 and str(home / "outside" / "output") in writes[0] and len(writes[0]) < 300


@pytest.mark.parametrize("adapter", ["opencode", "claude"])
def test_redirection_cut_mid_repository_path_does_not_pause(adapter: str) -> None:
    home = Path.home().resolve()
    repo = home / "project"
    prefix = "true " + "x" * (500 - len(str(home / "pro")) - len("true ") - len("; true > ")) + "; true > "
    command = prefix + str(repo / "output")
    assert command[:500].endswith(str(home / "pro"))
    if adapter == "opencode":
        parser = _EventParser(lambda event: None)
        event = {"type": "tool_use", "part": {"tool": "bash", "state": {"input": {"command": command}, "status": "completed"}}}
    else:
        parser = _StreamParser(lambda event: None)
        event = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}
    parser.feed(json.dumps(event))
    stub = SimpleNamespace(cfg=SimpleNamespace(project=SimpleNamespace(repo=repo)), j=SimpleNamespace(review=lambda *args: None), st=SimpleNamespace(exchange=1))
    assert not Engine._outside_repo(stub, Reply(text="", session_id="s", tool_calls=parser.tools))


@pytest.mark.parametrize("adapter", ["opencode", "claude"])
def test_danger_audit_logs_a_bounded_excerpt_containing_the_hit(adapter: str) -> None:
    command = "true " + "x" * 500 + "; git reset --hard"
    if adapter == "opencode":
        parser = _EventParser(lambda event: None)
        event = {"type": "tool_use", "part": {"tool": "bash", "state": {"input": {"command": command}, "status": "completed"}}}
    else:
        parser = _StreamParser(lambda event: None)
        event = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}
    parser.feed(json.dumps(event))
    reviews = []
    stub = SimpleNamespace(
        cfg=SimpleNamespace(safety=SimpleNamespace(danger_commands=[]), git_push="never"),
        j=SimpleNamespace(review=lambda title, body: reviews.append((title, body))),
        st=SimpleNamespace(exchange=1),
        repo=SimpleNamespace(local_identity=lambda: (None, None), new_commits=lambda *args: []),
    )
    snapshot = SimpleNamespace(head="same", remotes={})
    Engine._audit_builder(stub, Reply(text="", session_id="s", tool_calls=parser.tools), snapshot, snapshot)
    assert len(reviews) == 1
    assert len(reviews[0][1]) <= 500 and "git reset --hard" in reviews[0][1]


@pytest.mark.parametrize("op,delimiter,indent", [("<<", "EOF", ""), ("<<", "'EOF'", ""), ("<<", '"EOF"', ""), ("<<-", "EOF", "\t")])
def test_heredoc_contents_are_data(op: str, delimiter: str, indent: str) -> None:
    command = f"cat > notes.md {op}{delimiter}\n{indent}mkdir -p ~/example\n{indent}'unbalanced quote\n{indent}EOF\ntouch ~/later"
    assert _shell_write_targets(command, "/example/repo", "/example") == ["/example/repo/notes.md", "/example/later"]


@pytest.mark.parametrize("command,paths", [
    ("printf a#b; touch ~/later", ["/example/later"]),
    ("printf a # touch ~/later", []),
    ("mv ~/note .", ["/example/note", "/example/repo"]),
    ("(cd ~/elsewhere && true); touch notes.md", ["/example/repo/notes.md"]),
])
def test_shell_locations(command: str, paths: list[str]) -> None:
    assert _shell_write_targets(command, "/example/repo", "/example") == paths


@pytest.mark.parametrize("command,labels", [
    ('git -C "a folder" push origin', ["git push while git.push = never"]),
    ("git -c color.ui=never push --force-with-lease origin", ["git push while git.push = never", "force push"]),
    ("git --no-pager push origin +main", ["git push while git.push = never", "force push"]),
    ("git --git-dir=metadata reset -q HEAD~1 --hard", ["git reset --hard"]),
    ("git -C repo clean -fdX", ["git clean removes ignored files"]),
    ("git clean -xdf", ["git clean removes ignored files"]),
    ("git log --grep push; git stash push; printf 'git push'", []),
])
def test_git_audit_recognizes_subcommands_and_arguments(command: str, labels: list[str]) -> None:
    reviewed = []
    stub = SimpleNamespace(cfg=SimpleNamespace(safety=SimpleNamespace(danger_commands=[]), git_push="never"),
                           j=SimpleNamespace(review=lambda title, body: reviewed.append(title)), st=SimpleNamespace(exchange=1),
                           repo=SimpleNamespace(local_identity=lambda: (None, None), new_commits=lambda *args: []))
    Engine._audit_builder(stub, Reply("", "s", tool_calls=[ToolCall("interactive_bash", command)]), Snapshot(None), Snapshot(None))
    assert reviewed == [f"DANGER COMMAND ({label}) at exchange 1" for label in labels]


@pytest.mark.parametrize("dry_run", [False, True])
def test_commit_audit_uses_full_arguments(dry_run: bool) -> None:
    command = "true " + "x" * 550 + "; git -C repo commit -m " + "x" * 550 + (" --dry-run" if dry_run else "")
    stub = SimpleNamespace(j=SimpleNamespace(review=lambda *args: None), st=SimpleNamespace(exchange=1))
    reply = Reply("", "s", tool_calls=[ToolCall("bash", command[:500], command=command)])
    assert bool(Engine._wrote_elsewhere(stub, reply, Snapshot(None), Snapshot(None))) is not dry_run


@pytest.mark.parametrize("name", ["patch", "apply_patch"])
def test_patch_tool_paths_are_independent_of_bounded_display(name: str) -> None:
    home = Path.home().resolve()
    repo = home / "sample-project"
    target = home / "sample folder" / "notes.md"
    patch = f"*** Begin Patch\n*** Add File: inside.md\n+{'x' * 400}\n*** Add File: {target}\n+example\n*** End Patch"
    parser = _EventParser(lambda event: None)
    parser.feed(json.dumps({"type": "tool_use", "part": {"tool": name, "state": {"input": {"patchText": patch}, "status": "completed"}}}))
    stub = SimpleNamespace(cfg=SimpleNamespace(project=SimpleNamespace(repo=repo)), j=SimpleNamespace(review=lambda *args: None), st=SimpleNamespace(exchange=1))
    assert target.as_posix() not in parser.tools[0].summary
    assert Engine._outside_repo(stub, Reply("", "s", tool_calls=parser.tools)) == [f"{name}: {target}"]


def test_opencode_audits_tools_without_known_read_only_behavior(repo, clock) -> None:
    eng = make_engine(repo, clock, builder=[], supervisor=[])
    eng.backends["supervisor"].engine = "opencode"
    names = ["interactive_bash", "lsp_rename", "plugin_task", "read"]
    eng._tripwire("supervisor", Reply("", "s", tool_calls=[ToolCall(n) for n in names]), Snapshot(None), Snapshot(None))
    log = review_log(repo)
    assert "SUPERVISOR USED WRITE TOOLS" in log
    assert all(f"{name}:" in log for name in names[:-1]) and "read:" not in log
