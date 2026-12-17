"""Who am I? Read off the host's own records, not configured.

Claude Code writes ~/.claude/sessions/<pid>.json for every live session
(name, sessionId, cwd, status). This MCP server is a descendant of that
pid, so walking up our parent chain finds it. Re-read on every use: the
name changes when the operator renames a session, and the handle follows.

Under Codex there is no such file and nothing in our environment names the
session, but the `codex` process that started us holds its session's lock
(~/.codex/thread-writer-locks/<id>.lock) open, and ~/.codex/state_5.sqlite
has the session's name and folder.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
from dataclasses import dataclass
from pathlib import Path

SESSIONS_DIR = Path(os.environ.get("ORCHESTRA_SESSIONS_DIR", Path.home() / ".claude" / "sessions"))
CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
_CODEX_LOCK = re.compile(r"/thread-writer-locks/([0-9a-f-]{36})\.lock$")
HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-._")
    return slug[:64] or "anon"


@dataclass(frozen=True)
class Identity:
    handle: str
    session_id: str | None
    name: str | None
    cwd: str
    status: str | None
    pid: int | None
    host: str
    source: str  # "env" | "session-registry" | "codex" | "fallback"
    bridge: str | None = None  # Remote Control session id, when the session has one
    app: str = "claude-code"  # the host running us: "claude-code" or "codex"
    codex_bin: str | None = None  # under Codex: the binary that started us (it delivers pushes with `codex queue`)


def _ppid(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # comm may contain spaces/parens; fields after the last ')' are fixed.
    rest = stat.rsplit(")", 1)[-1].split()
    try:
        return int(rest[1])
    except (IndexError, ValueError):
        return None


def find_session_file(start: int | None = None, max_hops: int = 12) -> Path | None:
    pid: int | None = start if start is not None else os.getppid()
    for _ in range(max_hops):
        if pid is None or pid <= 1:
            return None
        f = SESSIONS_DIR / f"{pid}.json"
        if f.exists():
            return f
        pid = _ppid(pid)
    return None


def find_codex(start: int | None = None, max_hops: int = 12) -> tuple[int, str] | None:
    """The nearest ancestor that is a `codex` binary: (pid, path to the binary)."""
    pid: int | None = start if start is not None else os.getppid()
    for _ in range(max_hops):
        if pid is None or pid <= 1:
            return None
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            exe = ""
        if Path(exe).name == "codex":
            return pid, exe
        pid = _ppid(pid)
    return None


def codex_session(pid: int) -> dict | None:
    """The Codex session a codex process is running: {id, name, cwd}, from the lock file it holds open."""
    sid = None
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                m = _CODEX_LOCK.search(os.readlink(f"/proc/{pid}/fd/{fd}"))
            except OSError:
                continue
            if m:
                sid = m.group(1)
                break
    except OSError:
        return None
    if sid is None:
        return None
    row = None
    try:
        db = sqlite3.connect(f"file:{CODEX_HOME / 'state_5.sqlite'}?mode=ro", uri=True, timeout=1)
        try:
            row = db.execute("select name, cwd from threads where id = ?", (sid,)).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        pass  # a newer Codex may have moved it: the id alone still delivers
    return {"id": sid, "name": (row[0] if row else None) or None, "cwd": row[1] if row else None}


def whoami() -> Identity:
    host = socket.gethostname()
    override = os.environ.get("ORCHESTRA_HANDLE")
    data: dict = {}
    f = find_session_file()
    if f is not None:
        try:
            data = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            data = {}
    codex = find_codex() if f is None else None
    cs = codex_session(codex[0]) if codex else None
    if cs:
        cwd = cs["cwd"] or os.getcwd()
        handle = slugify(override) if override else slugify(cs["name"]) if cs["name"] else f"codex-{slugify(Path(cwd).name)}-{cs['id'][-4:]}"
        return Identity(handle=handle, session_id=cs["id"], name=cs["name"], cwd=cwd, status=None, pid=codex[0],
                        host=host, source="env" if override else "codex", app="codex", codex_bin=codex[1])
    cwd = data.get("cwd") or os.getcwd()
    if override:
        handle, source = slugify(override), "env"
    elif data.get("name"):
        handle, source = slugify(data["name"]), "session-registry"
    else:
        handle, source = f"{slugify(Path(cwd).name)}-{os.getppid()}", "fallback"
    return Identity(
        handle=handle,
        session_id=data.get("sessionId"),
        name=data.get("name"),
        cwd=cwd,
        status=data.get("status"),
        pid=data.get("pid"),
        host=host,
        source=source,
        bridge=data.get("bridgeSessionId"),
    )
