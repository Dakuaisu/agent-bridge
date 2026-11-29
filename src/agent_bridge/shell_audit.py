"""Static, best-effort shell audit. Nothing here expands or executes a command."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass

_OPERATORS = re.compile(r"<<<|<<-|<<|<>|<&|&>>|&>|>>|>&|[<>]|\|\||&&|[();|&\n]")
_WORD = re.compile(r"(?:[^ \t\r\n();<>|&\\'\"]+|\\[\s\S]|'[^']*'|\"(?:\\[\s\S]|[^\"\\])*\")+")
_SEPARATORS = {";", "\n", "&&", "||", "|", "&", "(", ")"}
_PREFIXES = {"sudo", "nohup", "time", "command", "exec", "env"}
_GIT_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
GIT_WRITES = {"commit", "add", "reset", "checkout", "switch", "push", "rm", "mv", "merge", "rebase", "stash", "clean", "restore", "tag", "cherry-pick", "revert", "am", "apply"}


@dataclass(frozen=True)
class Token:
    value: str
    start: int
    end: int
    operator: bool = False


def tokenize(command: str) -> list[Token] | None:
    tokens: list[Token] = []
    heredocs: list[tuple[str, bool]] = []
    i = 0
    while i < len(command):
        if command[i] in " \t\r":
            i += 1
            continue
        if command.startswith("\\\n", i):
            i += 2
            continue
        if command[i] == "#":  # At the start of a word only; _WORD retains embedded #.
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        if m := _OPERATORS.match(command, i):
            tokens.append(Token(m[0], i, m.end(), True))
            i = m.end()
            if m[0] == "\n":
                for marker, dedent in heredocs:
                    while i < len(command):
                        end = command.find("\n", i)
                        line = command[i:] if end < 0 else command[i:end]
                        i = len(command) if end < 0 else end + 1
                        if (line.lstrip("\t") if dedent else line) == marker:
                            break
                heredocs.clear()
            continue
        if not (m := _WORD.match(command, i)):
            return None
        raw = m[0]
        try:
            word = shlex.split(raw)[0] if any(c in raw for c in "\\'\"") else raw
        except (ValueError, IndexError):
            return None
        if tokens and tokens[-1].operator and tokens[-1].value in ("<<", "<<-"):
            heredocs.append((word, tokens[-1].value == "<<-"))
        # A valid prefix followed by an unterminated quote is not a complete word.
        if m.end() < len(command) and command[m.end()] in "\\'\"":
            return None
        tokens.append(Token(word, i, m.end()))
        i = m.end()
    return tokens


def groups(tokens: list[Token]) -> Iterator[tuple[list[Token], str]]:
    group: list[Token] = []
    for token in tokens:
        if token.operator and token.value in _SEPARATORS:
            yield group, token.value
            group = []
        else:
            group.append(token)
    if group:
        yield group, ""


def words_and_redirects(group: list[Token]) -> tuple[list[Token], list[str]]:
    words, redirects = [], []
    i = 0
    while i < len(group):
        token = group[i]
        i += 1
        if not token.operator:
            words.append(token)
            continue
        if words and words[-1].end == token.start and words[-1].value.isdigit():
            words.pop()  # file descriptor immediately before a redirect
        if i >= len(group) or group[i].operator:
            continue
        target = group[i].value
        i += 1
        fd_copy = token.value.endswith("&") and (target.isdigit() or target == "-")
        if ">" in token.value and target and not fd_copy and not target.startswith("/dev/"):
            redirects.append(target)
    i = 0
    while i < len(words) and (re.match(r"^\w+=", words[i].value) or words[i].value in _PREFIXES):
        i += 1
    return words[i:], redirects


def git_command(words: list[Token]) -> tuple[Token, list[Token], list[str]] | None:
    if not words or os.path.basename(words[0].value) != "git":
        return None
    i = 1
    directories = []
    while i < len(words) and words[i].value.startswith("-"):
        option = words[i].value
        if option in _GIT_VALUES:
            if i + 1 >= len(words):
                return None
            if option == "-C":
                directories.append(words[i + 1].value)
            i += 1
        i += 1
    return (words[i], words[i + 1 :], directories) if i < len(words) else None


def commands(tokens: list[Token]) -> Iterator[tuple[Token, list[Token]]]:
    for group, _ in groups(tokens):
        words, _ = words_and_redirects(group)
        if git := git_command(words):
            subcommand, args, _ = git
            yield subcommand, args


def option_args(args: list[Token]) -> Iterator[Token]:
    for token in args:
        if token.value == "--":
            break
        yield token


def danger(tokens: list[Token], *, no_push: bool) -> Iterator[tuple[str, int]]:
    for subcommand, args in commands(tokens):
        options = list(option_args(args))
        if subcommand.value == "push":
            if no_push:
                yield "git push while git.push = never", subcommand.start
            force = next((t for t in options if t.value in {"-f", "--force", "--force-with-lease"} or t.value.startswith("--force-with-lease=")), None)
            force = force or next((t for t in args if t.value.startswith("+") and len(t.value) > 1), None)
            if force:
                yield "force push", force.start
        elif subcommand.value == "reset":
            if hard := next((t for t in options if t.value == "--hard"), None):
                yield "git reset --hard", hard.start
        elif subcommand.value == "clean":
            if ignored := next((t for t in options if re.fullmatch(r"-[a-zA-Z]*[xX][a-zA-Z]*", t.value)), None):
                yield "git clean removes ignored files", ignored.start


def resolve_path(path: str, base: str | None, home: str) -> str | None:
    path = home + path[1:] if path == "~" or path.startswith("~/") else path
    path = re.sub(r"\$\{HOME\}|\$HOME\b", lambda m: home, path)
    if "$" in path or "`" in path:
        return None
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(base, path)) if base else None


def locations(tokens: list[Token], repo: str, home: str) -> tuple[list[str], list[str]]:
    """Write targets and working directories from the recognizable simple commands."""
    cwd: str | None = repo
    stack: list[str | None] = []
    targets: list[str] = []
    directories: list[str] = []

    def add(path: str) -> None:
        if (resolved := resolve_path(path, cwd, home)) is not None:
            targets.append(resolved)

    for group, separator in groups(tokens):
        words, redirects = words_and_redirects(group)
        for path in redirects:
            add(path)
        if words:
            cmd = os.path.basename(words[0].value)
            args = [t.value for t in words[1:]]
            paths = [a for a in args if a and not a.startswith("-")]
            if cmd in ("cd", "pushd"):
                cwd = resolve_path(paths[0], cwd, home) if paths else home
                if cwd is not None:
                    directories.append(cwd)
            elif git := git_command(words):
                subcommand, _, cd = git
                where = cwd
                for path in cd:
                    where = resolve_path(path, where, home)
                    if where is not None:
                        directories.append(where)
                if subcommand.value in GIT_WRITES and where is not None:
                    targets.append(where)
            elif cmd in {"rm", "rmdir", "touch", "mkdir", "truncate", "tee"} or (cmd == "mv" and len(paths) >= 2):
                for path in paths:
                    add(path)
            elif cmd in {"cp", "ln", "install"} and len(paths) >= 2:
                add(paths[-1])
            elif cmd == "sed" and any(a.startswith(("-i", "--in-place")) for a in args):
                files, skip, script_given = [], False, False
                for arg in args:
                    if skip:
                        skip = False
                    elif arg in ("-e", "-f", "--expression", "--file"):
                        skip = script_given = True
                    elif arg and not arg.startswith("-"):
                        files.append(arg)
                for path in files if script_given else files[1:]:
                    add(path)
            elif cmd == "dd":
                for arg in args:
                    if arg.startswith("of="):
                        add(arg[3:])
        if separator == "(":
            stack.append(cwd)
        elif separator == ")" and stack:
            cwd = stack.pop()
    return targets, directories
