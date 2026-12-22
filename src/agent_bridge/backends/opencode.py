"""opencode (any version with `run --attach --dir`) via `opencode run --attach` to a per-project `opencode serve` (docs/DESIGN.md 4.2).

The server routes and the `retry` status shape come from the 1.18.30 binary; anything unexpected in
a response is treated as "unknown", never as success.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agent_bridge.safe_write import open_append, unlink
from agent_bridge.statedir import atomic_write_json

from agent_bridge.backends.base import (
    READ_ONLY_BY_INSTRUCTION,
    AuthFailed,
    BackendError,
    BillingFailed,
    Backend,
    CancelToken,
    Cancelled,
    Capabilities,
    Event,
    Health,
    MessageTooLarge,
    QuestionAsked,
    RateLimited,
    Reply,
    SessionLimit,
    SessionMissing,
    Timeout,
    ToolCall,
    TransientError,
    Unsupported,
    session_missing,
)
from agent_bridge.backends.claude_code import child_env
from agent_bridge.backends.proc import MonitorStop, end_child, run_streaming
from agent_bridge.config import RoleConfig
from agent_bridge.limits import classify, parse_reset

DB_PATH = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
CONFIG_PATH = Path.home() / ".config" / "opencode" / "opencode.jsonc"
SESSION_ID = re.compile(r"^ses_[A-Za-z0-9]+$")
LONG_RETRY = 300
MESSAGE_ARG_MAX = 128 * 1024 - 1
_UNRECOGNIZED = re.compile(r"unrecognized flag|unknown argument|unknown option", re.IGNORECASE)
ANY_VERSION = ("", "*", "any")
V2_HELP = (
    "opencode {version} does not match [opencode] accept = {accept!r} in bridge.toml. Install a matching version, "
    "or set accept = \"*\" to allow any version."
)


def installed_version(binary: str = "opencode") -> str | None:
    exe = shutil.which(binary) if os.sep not in binary else binary
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None


def version_ok(version: str, accept: str) -> bool:
    accept = accept.strip()
    return accept.lower() in ANY_VERSION or version == accept or version.startswith(accept + ".")


def autoupdate_disabled(path: Path = CONFIG_PATH) -> bool | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return bool(re.search(r'"autoupdate"\s*:\s*false', text))


def version_warning(binary: str, accept: str) -> str | None:
    """For init/run/check when no role uses opencode: warn early, never fail."""
    version = installed_version(binary)
    if version and not version_ok(version, accept):
        return f"opencode {version} is installed; [opencode] accept = {accept!r}, so a role switched to opencode would be refused"
    return None


class OpencodeDB:
    """~/.local/share/opencode/opencode.db, opened read-only. Never written."""

    def __init__(self, path: Path = DB_PATH) -> None:
        self.path = path

    def _connect(self) -> sqlite3.Connection | None:
        if not self.path.exists():
            return None
        try:
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=5)
            conn.execute("PRAGMA query_only = 1")
            return conn
        except sqlite3.Error:
            return None

    def session(self, session_id: str) -> dict[str, Any] | None:
        if not SESSION_ID.match(session_id):
            return None
        conn = self._connect()
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT id, title, directory FROM session WHERE id = ?", (session_id,)).fetchone()
        except sqlite3.Error:
            return None
        finally:
            conn.close()
        return {"id": row[0], "title": row[1], "directory": row[2]} if row else None

    def titled_session(self, title: str, directory: Path) -> str | None:
        conn = self._connect()
        if conn is None:
            return None
        try:
            rows = conn.execute("SELECT id FROM session WHERE title = ? AND directory = ? LIMIT 2", (title, str(directory))).fetchall()
        except sqlite3.Error:
            return None
        finally:
            conn.close()
        return rows[0][0] if len(rows) == 1 and SESSION_ID.fullmatch(rows[0][0]) else None

    def descendants(self, session_id: str) -> set[str]:
        """Sessions started from this one (task subagents), at any depth."""
        if not SESSION_ID.match(session_id):
            return set()
        conn = self._connect()
        if conn is None:
            return set()
        found: set[str] = set()
        frontier = [session_id]
        try:
            while frontier and len(found) < 500:
                rows = conn.execute(
                    f"SELECT id FROM session WHERE parent_id IN ({','.join('?' * len(frontier))})", frontier
                ).fetchall()
                frontier = [r[0] for r in rows if r[0] and r[0] != session_id and r[0] not in found][:500 - len(found)]
                found.update(frontier)
        except sqlite3.Error:
            return found
        finally:
            conn.close()
        return found

    def child_tool_parts(self, session_id: str, since_ms: int) -> list[tuple[str, dict[str, Any]]]:
        children = self.descendants(session_id)
        if not children or (conn := self._connect()) is None:
            return []
        try:
            rows = conn.execute(
                "SELECT session_id, id, data FROM part WHERE time_created >= ? "
                f"AND session_id IN ({','.join('?' * len(children))}) "
                "AND json_extract(data, '$.type') = 'tool' ORDER BY time_created, id",
                (since_ms, *children),
            ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            conn.close()
        parts = []
        for sid, ident, raw in rows:
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict):
                parts.append((sid, {**data, "id": ident}))
        return parts

    def served_models(self, session_id: str, since_ms: int) -> set[str]:
        if not SESSION_ID.match(session_id):
            return set()
        conn = self._connect()
        if conn is None:
            return set()
        try:
            rows = conn.execute(
                "SELECT DISTINCT json_extract(data, '$.modelID') FROM message "
                "WHERE session_id = ? AND json_extract(data, '$.role') = 'assistant' AND time_created >= ?",
                (session_id, since_ms),
            ).fetchall()
        except sqlite3.Error:
            return set()
        finally:
            conn.close()
        return {r[0] for r in rows if r[0]}


class OpencodeServer:
    def __init__(self, *, binary: str, port: int, repo: Path, serve_log: Path, env: dict[str, str], accept: str, extra: dict[str, str] | None = None) -> None:
        self.extra = dict(extra or {})
        self.binary = binary
        self.port = port
        self.repo = repo
        self.serve_log = serve_log
        self.env = env
        self.accept = accept
        self.url = f"http://127.0.0.1:{port}"

    def is_up(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                return True
        except OSError:
            return False

    def api(self, method: str, path: str, *, timeout: float = 10) -> Any:
        query = urllib.parse.urlencode({"directory": str(self.repo)})
        request = urllib.request.Request(f"{self.url}{path}?{query}", data=b"" if method == "POST" else None, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
        return json.loads(body) if body else None

    def health(self) -> dict[str, Any] | None:
        try:
            data = self.api("GET", "/global/health", timeout=5)
        except (OSError, ValueError, urllib.error.URLError):
            return None
        return data if isinstance(data, dict) else None

    def check_identity(self) -> str:
        data = self.health()
        if data is None or not data.get("healthy", data.get("ok", False)):
            raise Unsupported(f"port {self.port} is in use, but not by a healthy opencode server; choose another [opencode] port")
        version = str(data.get("version") or "")
        if version and not version_ok(version, self.accept):
            raise Unsupported(V2_HELP.format(version=f"server {version}", accept=self.accept))
        return version or "unknown version"

    @property
    def env_record(self) -> Path:
        return self.serve_log.parent / "serve-env.json"

    def env_digest(self) -> str:
        effective = [(key, self.env[key]) for key in sorted(self.extra) if key in self.env]
        return hashlib.sha256(json.dumps(effective).encode()).hexdigest()

    def ensure(self) -> int | None:
        """Start `opencode serve` if nothing is listening; returns the pid it started, if any."""
        if self.is_up():
            self.check_identity()
            return None
        with open_append(self.repo, self.serve_log) as log:
            log.write(f"\n=== agent-bridge started opencode serve on port {self.port} at {datetime.now().astimezone().isoformat(timespec='seconds')} ===\n")
            log.flush()
            try:
                unlink(self.repo, self.env_record)
                proc = subprocess.Popen(
                    [self.binary, "serve", "--hostname", "127.0.0.1", "--port", str(self.port)],
                    cwd=self.repo,
                    env=self.env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    text=True,
                )
            except OSError as exc:
                raise TransientError(f"could not start opencode serve: {exc}; see {self.serve_log}") from exc
        try:
            for _ in range(60):
                if (code := proc.poll()) is not None:
                    raise TransientError(f"opencode serve exited {code} during startup; see {self.serve_log}")
                if self.is_up() and self.health() is not None:
                    self.check_identity()
                    if proc.poll() is None:
                        record = {"port": self.port, "env": self.env_digest(), "keys": sorted(self.extra.keys() & self.env.keys())}
                        try:
                            atomic_write_json(self.env_record, record, root=self.repo)
                        except OSError:
                            pass  # The record is advisory; the server is already healthy.
                        return proc.pid
                    continue
                time.sleep(0.5)
            raise TransientError(f"opencode serve did not come up on port {self.port}; see {self.serve_log}")
        except BaseException as error:
            end_child(proc, error=error)
            raise


class OpencodeBackend(Backend):
    engine = "opencode"

    def __init__(
        self,
        role_cfg: RoleConfig,
        *,
        repo: Path,
        project: str,
        port: int,
        accept: str = "*",
        serve_log: Path,
        billing_mode: str = "subscription",
        binary: str = "opencode",
        env_extra: dict[str, str] | None = None,
        db: OpencodeDB | None = None,
        monitor_every: float = 15.0,
    ) -> None:
        super().__init__(role_cfg, repo=repo, project=project)
        self.binary = binary
        self.accept = accept
        self.db = db or OpencodeDB()
        self.monitor_every = monitor_every
        exe = shutil.which(binary) if os.sep not in binary else binary
        self._exe = exe or binary
        self.server = OpencodeServer(
            binary=self._exe,
            port=port,
            repo=repo,
            serve_log=serve_log,
            env=child_env(billing_mode, env_extra, engine="opencode"),
            accept=accept,
            extra=env_extra,
        )
        self.started_server_pid: int | None = None
        self._pending_title: str | None = None

    def start_session(self, title: str) -> None:
        super().start_session(title)
        self._pending_title = None

    def version_check(self) -> str:
        if not Path(self._exe).exists():
            raise Unsupported(f"`{self.binary}` not found; install opencode (`npm install -g opencode-ai`)")
        version = installed_version(self._exe)
        if not version:
            raise Unsupported("`opencode --version` printed nothing")
        if not version_ok(version, self.accept):
            raise Unsupported(V2_HELP.format(version=version, accept=self.accept))
        return version

    def health_check(self) -> Health:
        warnings = []
        if autoupdate_disabled() is False:
            warnings.append('~/.config/opencode/opencode.jsonc does not set "autoupdate": false; opencode may upgrade itself to 2.x')
        if self.server.is_up():
            version = self.server.check_identity()
            try:
                record = json.loads(self.server.env_record.read_text())
            except (OSError, ValueError):
                record = None
            if not isinstance(record, dict) or record.get("port") != self.server.port:
                record = None
            if record is None and self.server.extra.keys() & self.server.env.keys():
                warnings.append(
                    f"the opencode server on port {self.server.port} was not started by agent-bridge, so it may lack the "
                    "env_file's variables; stop it and let `run` start it"
                )
            elif record is not None and record.get("env") != self.server.env_digest():
                warnings.append(
                    f"the env_file changed after agent-bridge started the opencode server on port {self.server.port}; "
                    "the server still has the old variables. Stop it so the next run starts it with the new ones"
                )
            return Health(True, f"opencode server on {self.server.url} ({version})", tuple(warnings))
        return Health(True, f"no opencode server on {self.server.url} yet; `run` starts one", tuple(warnings))

    def capabilities(self) -> Capabilities:
        attach = f"opencode attach {self.server.url} --dir {self.repo}" + (f" --session {self._session_id}" if self._session_id else "")
        read_only = READ_ONLY_BY_INSTRUCTION if self.cfg.read_only else "n/a (the builder writes)"
        guard = "" if self.cfg.read_only else "not sandboxed (opencode): writes outside the repo are found after the turn"
        return Capabilities(read_only=read_only, question_guard="polls the server; rejects and aborts any question", live_attach=attach, write_guard=guard)

    def session_directory(self, session_id: str) -> str | None:
        info = self.db.session(session_id)
        return info["directory"] if info else None

    # -- server calls that must never raise during a turn

    def _safe(self, method: str, path: str) -> Any:
        try:
            return self.server.api(method, path)
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
            return None

    def abort(self) -> None:
        self._abort_turn()

    def _abort_turn(self) -> bool:
        return bool(self._session_id and self._safe("POST", f"/session/{self._session_id}/abort"))

    def _find_started_session(self, on_session: Callable[[str], None]) -> None:
        # An exact per-session title and directory correlate a silent client's session without
        # querying, aborting or adopting some other session just because it is busy.
        if not self._session_id and self._pending_title:
            if sid := self.db.titled_session(self._pending_title, self.repo):
                self._session_id = sid
                on_session(sid)

    def _status(self) -> dict[str, Any] | None:
        data = self._safe("GET", "/session/status")
        if isinstance(data, dict) and self._session_id:
            status = data.get(self._session_id)
            return status if isinstance(status, dict) else None
        return None

    def _questions(self) -> list[dict[str, Any]]:
        """Pending questions from this turn's session or the subagent sessions it started.

        Before the session id is known nothing is rejected: a question then could be the owner's own, from an
        attached opencode window in the same folder."""
        if not self._session_id:
            return []
        data = self._safe("GET", "/question")
        if not isinstance(data, list) or not data:
            return []
        ours = {self._session_id} | self.db.descendants(self._session_id)
        return [q for q in data if isinstance(q, dict) and q.get("sessionID") in ours]

    def command(self, message: str) -> list[str]:
        cmd = [self._exe, "run", "--attach", self.server.url, "--dir", str(self.repo), "--format", "json", "--auto", "-m", self.cfg.engine_model()]
        if self.cfg.variant:
            cmd += ["--variant", self.cfg.variant]
        if self._session_id:
            cmd += ["--session", self._session_id]
        else:
            self._pending_title = self._pending_title or f"{self._title} [{uuid.uuid4().hex[:12]}]"
            cmd += ["--title", self._pending_title]
        cmd.append(message)
        return cmd

    def send(
        self,
        message: str,
        *,
        timeout: float,
        on_event: Callable[[Event], None],
        cancel: CancelToken,
        on_session: Callable[[str], None],
        raw_path: Path | None = None,
    ) -> Reply:
        if message.lstrip().startswith("-"):
            raise TransientError("refusing a message that starts with '-': opencode would read it as a flag")
        size = len(message.encode("utf-8"))
        if size > MESSAGE_ARG_MAX:
            raise MessageTooLarge(f"opencode message is {size:,} UTF-8 bytes; its argument limit is {MESSAGE_ARG_MAX:,}. Shorten the input before retrying.")
        pid = self.server.ensure()
        if pid:
            self.started_server_pid = pid
            on_event(Event("status", f"started opencode serve (pid {pid}) on {self.server.url}"))
        self._find_started_session(on_session)
        resuming = bool(self._session_id)
        if resuming:
            status = self._status()
            if status and status.get("type") in ("busy", "retry"):
                if not self._abort_turn() or (self._status() or {}).get("type") in ("busy", "retry"):
                    raise TransientError(f"session {self._session_id} is still active; did not start another turn")
                on_event(Event("status", f"session {self._session_id} was still {status.get('type')}; aborted it before sending"))
        parser = _EventParser(on_event, session_id=self._session_id)
        started_ms = int(time.time() * 1000)
        serve_offset = self.server.serve_log.stat().st_size if self.server.serve_log.exists() else 0
        raw = open_append(self.repo, raw_path) if raw_path else None

        def on_line(line: str) -> None:
            if raw:
                raw.write(line + "\n")
            if not parser.session_id:
                self._find_started_session(on_session)
                parser.session_id = self._session_id
            parser.feed(line)
            if not self._session_id and parser.session_id:
                self._session_id = parser.session_id
                on_session(parser.session_id)

        def monitor() -> None:
            self._find_started_session(on_session)
            if self._session_id:
                parser.session_id = self._session_id
            questions = self._questions()
            if questions:
                for q in questions:
                    if q.get("id"):
                        self._safe("POST", f"/question/{q['id']}/reject")
                self.abort()
                raise MonitorStop(QuestionAsked(_question_texts(questions)))
            status = self._status()
            if status and status.get("type") == "retry":
                limit = self._limit_from_retry(status, serve_offset)
                if limit is not None:
                    self.abort()
                    raise MonitorStop(limit)

        def on_stall(seconds: float) -> bool:
            since = int((time.time() - seconds) * 1000)
            if self._session_id and self.db.child_tool_parts(self._session_id, since):
                on_event(Event("status", f"no output for {int(seconds // 60)} minutes; a subagent is working"))
                return True
            self._quiet(on_event, seconds)
            return False

        try:
            try:
                result = run_streaming(
                    self.command(message),
                    cwd=str(self.repo),
                    env=self.server.env,
                    stdin_text=None,
                    timeout=timeout,
                    cancel=cancel,
                    on_line=on_line,
                    monitor=monitor,
                    monitor_every=self.monitor_every,
                    stall_after=self.quiet_after,
                    on_stall=on_stall,
                    on_start=self.on_process,
                )
            except MonitorStop as stop:
                raise stop.error from None
            except OSError as e:
                if e.errno == errno.E2BIG:
                    raise MessageTooLarge(f"opencode cannot start with a {size:,}-byte message and the current environment; shorten the input") from e
                raise TransientError(f"could not run opencode: {e}") from e
            if result.cancelled or result.timed_out:
                self._find_started_session(on_session)
                detail = "the turn was aborted on the server" if self._abort_turn() else "the client ended; server abort could not be confirmed"
                if result.cancelled:
                    raise Cancelled(f"stop --now: {detail}")
                raise Timeout(f"no reply within {int(timeout)}s; {detail}", partial=parser.all_text())
            if parser.errors or result.returncode not in (0, None):
                stderr = result.stderr.strip()
                reason = parser.errors[0] if parser.errors else stderr
                if resuming and (session_missing(reason) or session_missing(stderr)):
                    raise SessionMissing((reason or stderr)[:400])
                if _UNRECOGNIZED.search(stderr):
                    raise Unsupported(f"opencode rejected a flag that agent-bridge needs (run --attach --dir --format json --auto): {stderr[:400]}")
                raise _classified(reason or f"opencode exited {result.returncode} with no result and no stderr", datetime.now().astimezone())
            text = parser.all_text()
            if not text.strip():
                raise TransientError("opencode returned no text")
        except BackendError as e:
            e.cost_usd, e.usage = parser.cost_usd, parser.usage
            for sid, part in self.db.child_tool_parts(self._session_id or "", started_ms):
                parser.tool(part, sid, child=True, from_db=True)
            e.tool_calls = parser.tools
            raise
        finally:
            if self.on_process:
                self.on_process(None)
            if raw:
                raw.close()
        served = self.db.served_models(self._session_id or "", started_ms) or parser.models
        for sid, part in self.db.child_tool_parts(self._session_id or "", started_ms):
            parser.tool(part, sid, child=True, from_db=True)
        return Reply(
            text=text,
            session_id=self._session_id or "",
            served_models=served,
            tool_calls=parser.tools,
            context_tokens=parser.context_tokens,
            duration_s=(int(time.time() * 1000) - started_ms) / 1000,
            raw_path=raw_path,
            steps=parser.steps(),
            cost_usd=parser.cost_usd,
            usage=parser.usage,
        )

    def _limit_from_retry(self, status: dict[str, Any], serve_offset: int) -> BackendError | None:
        message = str(status.get("message") or "")
        reset = None
        nxt = status.get("next")
        if isinstance(nxt, (int, float)) and nxt > 0:
            reset = datetime.fromtimestamp(nxt / 1000 if nxt > 10**11 else nxt, tz=timezone.utc).astimezone()
        new_log = ""
        try:
            with self.server.serve_log.open(encoding="utf-8", errors="replace") as f:
                f.seek(serve_offset)
                new_log = f.read()[-20000:]
        except OSError:
            pass
        now = datetime.now().astimezone()
        if reset is None:
            reset = parse_reset(message, now) or parse_reset(new_log, now)
        far = reset is not None and (reset - now).total_seconds() > LONG_RETRY
        kind = classify(message) if message else classify(new_log)
        if kind == "auth":
            return AuthFailed(f"{message or new_log[-300:]}. Run `claude login` (or re-enroll the pool account).")
        if kind == "session_limit" or (far and "exhausted" in new_log.lower()):
            return SessionLimit(message or "usage limit (from serve.log)", reset_at=reset)
        if far:
            return RateLimited(message or "long provider retry", reset_at=reset)
        return None


def _question_texts(found: list[dict[str, Any]]) -> list[str]:
    out = []
    for q in found:
        for item in q.get("questions") or []:
            options = ", ".join(str(o.get("label", "")) for o in item.get("options") or [] if isinstance(o, dict))
            text = str(item.get("question", ""))
            out.append(f"{text} [{options}]" if options else text)
    return out or ["(question text unavailable)"]


def _classified(text: str, now: datetime) -> BackendError:
    kind = classify(text)
    if kind == "auth":
        return AuthFailed(f"{text[:300]}. Run `claude login` (or re-enroll the pool account).")
    if kind == "billing":
        return BillingFailed(text[:300])
    if kind == "session_limit":
        return SessionLimit(text[:300], reset_at=parse_reset(text, now))
    if kind == "rate_limited":
        return RateLimited(text[:300], reset_at=parse_reset(text, now))
    if "rejected permission" in text.lower():
        return TransientError(f"{text[:300]} (a permission prompt was rejected; the bridge always passes --auto)")
    return TransientError(text[:500])


class _EventParser:
    def __init__(self, on_event: Callable[[Event], None], session_id: str | None = None) -> None:
        self.on_event = on_event
        self.session_id = session_id
        self._steps: list[list[str]] = [[]]
        self.tools: list[ToolCall] = []
        self._tool_ids: set[tuple[str, str]] = set()
        self.errors: list[str] = []
        self.models: set[str] = set()
        self.context_tokens: int | None = None
        self.cost_usd: float | None = None
        self.usage: dict[str, int] = {}

    def steps(self) -> list[str]:
        return [t for t in ("".join(s).strip() for s in self._steps) if t]

    def all_text(self) -> str:
        return "\n".join(self.steps())

    def tool(self, part: dict[str, Any], sid: str, *, child: bool, from_db: bool = False) -> None:
        state = part.get("state") or {}
        if not isinstance(state, dict):
            return
        data_in = state.get("input") or {}
        if not isinstance(data_in, dict):
            return
        summary = next((str(data_in[k]) for k in ("command", "tmux_command", "filePath", "path", "pattern", "url") if k in data_in), json.dumps(data_in)[:300])
        call = ToolCall.from_input(str(part.get("tool", "?")), summary[:500], data_in, ok=state.get("status") == "completed")
        ids = {(sid, part[k]) for k in ("id", "callID") if isinstance(part.get(k), str)}
        if ids & self._tool_ids or (from_db and not part.get("callID") and call in self.tools):
            return
        self._tool_ids.update(ids)
        self.tools.append(call)
        self.on_event(Event("tool", call.summary, tool=("subagent " if child else "") + call.name))

    def feed(self, line: str) -> None:
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return
        sid = data.get("sessionID")
        if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
            sid = None
        if sid and not self.session_id:
            self.session_id = sid
        kind = data.get("type")
        part = data.get("part") or {}
        if not isinstance(part, dict):
            return
        child = bool(sid and self.session_id and sid != self.session_id)
        if kind == "tool_use":
            self.tool(part, sid or self.session_id or "", child=child)
            return
        if child:
            return
        if kind == "step_start":
            self._steps.append([])
        elif kind == "text":
            text = part.get("text", "")
            self._steps[-1].append(text)
            if text.strip():
                self.on_event(Event("text", text))
        elif kind == "step_finish":
            tokens = part.get("tokens") or {}
            cache = tokens.get("cache") or {}
            if tokens:
                self.context_tokens = int(tokens.get("input") or 0) + int(cache.get("read") or 0) + int(cache.get("write") or 0)
                for key, value in (
                    ("input_tokens", tokens.get("input")),
                    ("output_tokens", tokens.get("output")),
                    ("cache_read_input_tokens", cache.get("read")),
                    ("cache_creation_input_tokens", cache.get("write")),
                ):
                    if value:
                        self.usage[key] = self.usage.get(key, 0) + int(value)
            if isinstance(part.get("cost"), (int, float)):
                self.cost_usd = (self.cost_usd or 0.0) + float(part["cost"])
        elif kind == "error":
            err = data.get("error") or {}
            message = (err.get("data") or {}).get("message") if isinstance(err, dict) else None
            self.errors.append(str(message or (err.get("name") if isinstance(err, dict) else err) or data))
            self.on_event(Event("error", self.errors[-1]))
