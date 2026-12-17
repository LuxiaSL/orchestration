"""Who am I? Read off the host's own records, not configured.

Claude Code writes ~/.claude/sessions/<pid>.json for every live session
(name, sessionId, cwd, status). This MCP server is a descendant of that
pid, so walking up our parent chain finds it. Re-read on every use: the
name changes when the operator renames a session, and the handle follows.

Under Codex there is no such file and nothing in our environment names the
session. Every tool call Codex sends carries it (_meta.threadId), so that is
the authority: the server learns it with learn_codex_thread(). Before the
first tool call, the `codex` process that started us is a hint only when it
holds a single session's lock (~/.codex/thread-writer-locks/<id>.lock): one
Codex process (the app-server behind the IDE or the TUI) can host several
sessions and their subagents, each with its own copy of this server. Guessing
there would make several copies act as one session and deliver every push twice.
~/.codex/state_5.sqlite has each session's name, folder and subagent nickname.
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


_codex_thread: str | None = None  # learned from a tool call's _meta.threadId: the authority under Codex


def learn_codex_thread(thread_id: str) -> bool:
    """Record the session a tool call came from. True when that changed what we knew."""
    global _codex_thread
    if not re.fullmatch(r"[0-9a-f-]{36}", thread_id or "") or thread_id == _codex_thread:
        return False
    _codex_thread = thread_id
    return True


def codex_locks(pid: int) -> list[str]:
    """Ids of the sessions whose writer locks a codex process holds open."""
    ids: list[str] = []
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                m = _CODEX_LOCK.search(os.readlink(f"/proc/{pid}/fd/{fd}"))
            except OSError:
                continue
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
    except OSError:
        pass
    return ids


def codex_thread_info(sid: str) -> dict:
    """{id, name, cwd, nickname, parent_name} from Codex's state database (fields None when it can't say)."""
    info: dict = {"id": sid, "name": None, "cwd": None, "nickname": None, "parent_name": None}
    try:
        db = sqlite3.connect(f"file:{CODEX_HOME / 'state_5.sqlite'}?mode=ro", uri=True, timeout=1)
        try:
            row = db.execute("select name, cwd, agent_nickname from threads where id = ?", (sid,)).fetchone()
            if row:
                info.update(name=row[0] or None, cwd=row[1], nickname=row[2] or None)
            par = db.execute("select t.name from thread_spawn_edges e join threads t on t.id = e.parent_thread_id "
                             "where e.child_thread_id = ?", (sid,)).fetchone()
            if par:
                info["parent_name"] = par[0] or None
        finally:
            db.close()
    except sqlite3.Error:
        pass  # a newer Codex may have moved it: the id alone still delivers
    return info


def codex_session(pid: int) -> dict | None:
    """Our Codex session: the one a tool call named, else the only one this codex process holds; None if unsure."""
    if _codex_thread:
        return codex_thread_info(_codex_thread)
    locks = codex_locks(pid)
    return codex_thread_info(locks[0]) if len(locks) == 1 else None


def codex_handle(info: dict, cwd: str) -> str:
    if info["name"]:
        return slugify(info["name"])
    if info["nickname"]:  # a subagent: never its parent's handle
        return slugify(f"{info['parent_name'] or 'codex'}-{info['nickname']}")
    return f"codex-{slugify(Path(cwd).name)}-{info['id'][-4:]}"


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
    if codex:
        cs = codex_session(codex[0])
        if cs is None:  # not known until our first tool call: no session id, so nothing is delivered or reported
            cwd = os.getcwd()
            return Identity(handle=slugify(override) if override else f"codex-{slugify(Path(cwd).name)}-pending", session_id=None,
                            name=None, cwd=cwd, status=None, pid=codex[0], host=host, source="codex-pending",
                            app="codex", codex_bin=codex[1])
        cwd = cs["cwd"] or os.getcwd()
        return Identity(handle=slugify(override) if override else codex_handle(cs, cwd), session_id=cs["id"], name=cs["name"],
                        cwd=cwd, status=None, pid=codex[0], host=host, source="env" if override else "codex",
                        app="codex", codex_bin=codex[1])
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
