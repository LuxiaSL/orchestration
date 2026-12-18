"""The link to the bus: HTTP posts, the SSE stream, and offline survival.

Invariant 1 (nothing hard-blocks on the human operator) must hold even when the bus is
unreachable, so this side keeps its own copy of every open ask and takes
the default locally if the deadline passes while the server is dark.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .identity import Identity, whoami
from .usage import UsageTracker

CONFIG_PATH = Path(os.environ.get("ORCHESTRA_CONFIG", Path.home() / ".config" / "orchestra" / "config.json"))
STATE_ROOT = Path(os.environ.get("ORCHESTRA_STATE", Path.home() / ".cache" / "orchestra"))

# Peer broadcasts that are worth interrupting a session for. `status`,
# `hello`, `goodbye` to @all stay on the bus and are read on demand.
PEER_BROADCAST_PUSH = frozenset({"info", "request"})
LOCAL_DEFAULT_GRACE = timedelta(seconds=90)
# More missed messages than this on catch-up become one summary push, not a flood of turns.
CATCHUP_PUSH_LIMIT = 5
# Pushes that arrive this close together become one turn (one wrapper, one interruption).
PUSH_BATCH_S = 1.5
PUSH_BATCH_MAX_S = 6.0


class ConfigError(ToolError):
    """ToolError subclasses reach the model with their message; anything else is masked."""


@dataclass(frozen=True)
class Config:
    url: str
    token: str
    operator: str = "operator"

    @staticmethod
    def saved() -> dict:
        if not CONFIG_PATH.exists():
            return {}
        try:
            return json.loads(CONFIG_PATH.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"could not read {CONFIG_PATH}: {exc}") from exc

    @classmethod
    def load(cls) -> Config:
        saved = cls.saved()
        url = os.environ.get("ORCHESTRA_URL") or saved.get("url")
        token = os.environ.get("ORCHESTRA_TOKEN") or saved.get("token")
        operator = os.environ.get("ORCHESTRA_OPERATOR") or saved.get("operator") or "operator"
        if not (url and token):
            raise ConfigError(
                f"no orchestra config: set ORCHESTRA_URL and ORCHESTRA_TOKEN or write {CONFIG_PATH} "
                '({"url": "https://orchestra.example.com", "token": "<agent token>", "operator": "<your handle>"})'
            )
        return cls(url=url.rstrip("/"), token=token, operator=operator.lower())


def is_for_me(ev: dict, me: str, operator: str = "operator") -> bool:
    """Should this event interrupt my session?"""
    if ev.get("from") == me:
        return False
    to = ev.get("to") or ""
    if f"@{me}" in to.split(","):  # named, alone or among several: a direct message
        return True
    if to == "@all":
        return ev.get("from") == operator or ev.get("kind") in PEER_BROADCAST_PUSH
    return False


def _client_build() -> str:
    """Hash of this package's source as loaded: tells a stale client (needs /mcp reconnect) from a current one."""
    h = hashlib.sha256()
    for f in sorted(Path(__file__).parent.glob("*.py")):
        try:
            h.update(f.name.encode() + f.read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:8]


CLIENT_BUILD = _client_build()

HANDOFF_WATCH_S = 5.0
MAILBOX_KEEP = 200  # held for wait(), newest kept
SEEN_KEEP = 50  # quiet 'seen' marks held for the next wake
CHANNEL_KEEP_BYTES = 2 * 1024 * 1024
CONTINUITY_DIR = Path(os.environ.get("ORCHESTRA_CONTINUITY_DIR")
                      or Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "continuity")
# the "why" may hold commas ("on request, from the transcript text"): the timestamp is what ends it
_HANDOFF_HEADER = re.compile(r"^<!-- continuity handoff, (?P<why>.*?), (?P<at>\d{4}-[0-9TZ:.\-]+); transcript: [^\n]*-->\s*")


def read_handoff(session_id: str | None, after_mtime: float) -> dict | None:
    """The claude-continuity plugin's newest note for this session, if newer than `after_mtime`."""
    if not session_id:
        return None
    f = CONTINUITY_DIR / session_id / "latest.md"
    try:
        mtime = f.stat().st_mtime
        if mtime <= after_mtime:
            return None
        raw = f.read_text(errors="replace")
    except OSError:
        return None
    m = _HANDOFF_HEADER.match(raw)
    why = m.group("why").strip() if m else None
    at = m.group("at") if m else datetime.fromtimestamp(mtime, UTC).isoformat()
    text = raw[m.end():] if m else raw  # the header names a local transcript path: not needed upstream
    return {"mtime": mtime, "why": why, "written_at": at, "text": text.strip()[:64_000]}


def read_costs(session_id: str | None, limit: int = 200) -> list[dict]:
    """continuity's own model requests for this session (costs.jsonl, newest last): never in the transcript, so sent apart."""
    if not session_id:
        return []
    rows = []
    try:
        lines = (CONTINUITY_DIR / session_id / "costs.jsonl").read_text(errors="replace").splitlines()
    except OSError:
        return []
    for line in lines[-limit:]:
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(r, dict) and isinstance(r.get("usage"), dict) and r.get("what") in ("note", "note-transcript", "compaction"):
            rows.append({k: r[k] for k in ("ts", "what", "why", "model", "usage") if r.get(k) is not None})
    return rows


_ID_RE = re.compile(r"\b[amnr][0-9a-f]{6}\b")


def mention_hint(ev: dict) -> str:
    """Point at bus ids a message mentions, so 'read n3a2e52' becomes one get() away."""
    own = {ev.get("id"), ev.get("ref")}
    ids = [i for i in dict.fromkeys(_ID_RE.findall(ev.get("body") or "")) if i not in own][:6]
    return f"\n(mentions {', '.join(ids)}: get(id) reads one in full)" if ids else ""


def _one_line(text: str | None, n: int) -> str:
    """Collapse whitespace so a multi-line body can't break a list it's quoted in."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= n else flat[: n - 1] + "…"


def render(ev: dict, operator: str = "operator") -> str:
    """One event as the line the model sees."""
    kind, frm, body = ev.get("kind"), ev.get("from"), ev.get("body", "")
    ref = f" re {ev['ref']}" if ev.get("ref") else ""
    # Name the thread being closed/answered, so the push makes sense after a compaction.
    about = f" (your '{ev['ref_excerpt']}')" if ev.get("ref_excerpt") else ""
    topic = f" [{ev['topic']}]" if ev.get("topic") else ""
    if kind == "answer":
        if ev.get("choice") is not None:
            picked = ", ".join(repr(c) for c in ev["choice"]) or "(none of the options)"
            note = f"\nTheir comment: {body}" if body else ""
            return (f"{frm} answered {ev.get('ref')}{about} → chose {picked}.{note}\n"
                    "(Act on this choice; it supersedes the default.)")
        return f"{frm} answered {ev.get('ref')}{about}: {body}\n(Act on this answer; it supersedes the default.)"
    if kind == "reply" and frm == operator and ev.get("ref"):
        return (f"{frm} replied re {ev['ref']}{about}: {body}\n"
                f"(If {ev['ref']} is your open question, they want more before deciding: answer with "
                f"post(kind='reply', ref='{ev['ref']}', to='@{frm}'). It stays open, and any deadline still applies.)")
    if kind == "defaulted":
        return (f"ask {ev.get('ref')}{about} reached its deadline unanswered → take the DEFAULT: {body}\n"
                "(Proceed with the default and say so in your next status.)")
    if kind == "ack":
        return f"{frm} acknowledged {ev.get('ref')}{about}" + (f": {body}" if body else "")
    if kind == "halt":
        return (f"HALT from {frm}{topic}: {body or 'pause'}\n"
                "Finish only the current atomic step, post a `status` saying where you stopped, "
                "start nothing new, and end your turn. A `resume` message will wake you.")
    if kind == "resume":
        return f"RESUME from {frm}{topic}: {body or 'carry on'}"
    if kind == "notice":
        return f"notice from {frm}{topic} → {ev.get('to')}: {body}"
    if ev.get("to") == "@all" and frm != operator and kind in ("info", "request"):
        # A peer's broadcast is usually not for you: one line, full text on demand.
        first = (body.strip().splitlines() or [""])[0]
        first = first if len(first) <= 140 else first[:139] + "…"
        more = f" get('{ev.get('id')}') for the full text." if len(body) > len(first) else ""
        ask = f" Answer with post(kind='answer', ref='{ev.get('id')}') if it's yours to answer." if kind == "request" else ""
        return f"{kind} {ev.get('id')} from {frm}{topic} → @all: {first}{more}{ask}"
    if kind == "request":
        return (f"request {ev.get('id')} from {frm}{topic}: {body}\n"
                f"(Answer when it suits you with post(kind='answer', ref='{ev.get('id')}').)")
    return f"{kind} from {frm}{ref}{topic} → {ev.get('to')}: {body}"


@dataclass
class OpenAsk:
    client_id: str
    id: str | None
    question: str
    default: str
    deadline: str
    resolved: str | None = None


@dataclass
class LocalState:
    root: Path
    cursor: int | None = None
    read_cursor: int = 0
    handles: list[str] = field(default_factory=list)  # every handle this session has gone by
    peer_broadcasts: bool = True  # push peers' @all info/request (off: read() them instead)
    handoff_mtime: float = 0.0  # newest continuity note already sent to the operator
    seen_pending: list[dict] = field(default_factory=list)  # the operator's quiet 'seen' marks on our threads, told at the next wake
    asks: dict[str, OpenAsk] = field(default_factory=dict)  # by client_id

    @classmethod
    def load(cls, session_key: str) -> LocalState:
        root = STATE_ROOT / session_key
        root.mkdir(parents=True, exist_ok=True)
        st = cls(root=root)
        f = root / "state.json"
        if f.exists():
            try:
                d = json.loads(f.read_text())
                st.cursor = d.get("cursor")
                st.read_cursor = d.get("read_cursor", 0)
                st.handles = list(d.get("handles", []))
                st.peer_broadcasts = bool(d.get("peer_broadcasts", True))
                st.handoff_mtime = float(d.get("handoff_mtime", 0.0))
                st.seen_pending = [x for x in d.get("seen_pending", []) if isinstance(x, dict) and x.get("ref")]
                st.asks = {k: OpenAsk(**v) for k, v in d.get("asks", {}).items()}
            except (OSError, json.JSONDecodeError, TypeError) as exc:
                print(f"orchestra-mcp: local state unreadable ({exc}); starting fresh", file=sys.stderr)
        return st

    def save(self) -> None:
        tmp = self.root / "state.json.tmp"
        tmp.write_text(json.dumps({
            "cursor": self.cursor, "read_cursor": self.read_cursor, "handles": self.handles[-10:],
            "peer_broadcasts": self.peer_broadcasts, "handoff_mtime": self.handoff_mtime, "seen_pending": self.seen_pending[-SEEN_KEEP:],
            "asks": {k: vars(v) for k, v in self.asks.items()},
        }, indent=1))
        tmp.replace(self.root / "state.json")

    # spool: posts that could not be delivered, replayed in order on reconnect
    @property
    def spool_path(self) -> Path:
        return self.root / "spool.jsonl"

    def spool(self, body: dict) -> None:
        with self.spool_path.open("a") as f:
            f.write(json.dumps(body) + "\n")

    def drain_spool(self) -> list[dict]:
        if not self.spool_path.exists():
            return []
        lines = [json.loads(l) for l in self.spool_path.read_text().splitlines() if l.strip()]
        return lines


Notify = Callable[[str, dict[str, str]], Awaitable[None]]


class Link:
    def __init__(self, config: Config | None, notify: Notify | None = None) -> None:
        self.config = config
        self.notify = notify
        # The server is the authority on the operator's handle; config is the boot-time guess.
        self.operator = config.operator if config else "operator"
        ident = whoami()
        # under Codex the session may not be known until the first tool call: hold nothing shared until then
        self.state = LocalState.load(ident.session_id or (f"pending-{os.getpid()}" if ident.app == "codex" else ident.handle))
        self.connected = False
        self.last_error: str | None = None
        self.halted: dict | None = None
        self.pushed = 0
        self.surfaced: set[str] = set()  # message ids the session saw through its own tools (read, get, owed)
        # messages for this session not yet handed over by wait(): with no push lane (Codex), this is how they arrive
        self.mailbox: list[dict] = []
        self._mail = asyncio.Event()
        self.usage = UsageTracker()
        self._outbox: list[tuple[str, dict[str, str]]] = []
        self._flusher: asyncio.Task | None = None
        self._beat_lock = asyncio.Lock()  # the usage tracker's file offset must not be read twice at once
        self._http: httpx.AsyncClient | None = None
        self._tasks: list[asyncio.Task] = []

    @property
    def me(self) -> Identity:
        return whoami()

    async def wait_for_mail(self, timeout_s: float) -> list[dict]:
        """Messages for this session that wait() hasn't handed over yet; blocks up to timeout_s for the first one."""
        fresh = lambda: [e for e in self.mailbox if e.get("id") not in self.surfaced]
        self._mail.clear()  # before looking, so a message landing in between still wakes us
        if not fresh():
            try:
                await asyncio.wait_for(self._mail.wait(), timeout_s)
            except TimeoutError:
                pass
            await asyncio.sleep(PUSH_BATCH_S)  # let a burst land together
        got = fresh()
        self.surfaced.update(e["id"] for e in got if e.get("id"))
        self.mailbox = [e for e in self.mailbox if e.get("id") not in self.surfaced]
        return got

    def rekey(self) -> None:
        """The session became known (Codex names it in tool calls): use that session's own local state."""
        ident = whoami()
        if ident.session_id and self.state.root.name != ident.session_id:
            old = self.state.root
            self.state = LocalState.load(ident.session_id)
            if old.name.startswith("pending-"):
                try:
                    import shutil
                    shutil.rmtree(old)
                except OSError:
                    pass

    def http(self) -> httpx.AsyncClient:
        if self.config is None:
            raise ConfigError("orchestra is not configured")
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.config.url,
                headers={"Authorization": f"Bearer {self.config.token}"},
                timeout=httpx.Timeout(15.0, read=60.0),
            )
        return self._http

    # -- posting -------------------------------------------------------------

    async def post(self, body: dict) -> dict:
        """Post now, or spool for later. Returns the event or a 'queued' marker."""
        ident = self.me
        body = {"from": ident.handle, "session_id": ident.session_id,
                "client_id": secrets.token_hex(8), **body}
        try:
            r = await self.http().post("/api/events", json=body)
            if r.status_code in (502, 503, 504):  # mid-deploy: one patient retry before spooling
                await asyncio.sleep(3.0)
                r = await self.http().post("/api/events", json=body)  # client_id makes this idempotent
        except httpx.TransportError as exc:
            self.connected = False
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.state.spool(body)
            return {"queued": True, "client_id": body["client_id"],
                    "note": "bus unreachable; spooled and will be sent on reconnect"}
        if r.status_code >= 500:
            self.state.spool(body)
            return {"queued": True, "client_id": body["client_id"], "note": f"server error {r.status_code}; spooled"}
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except Exception:
                detail = r.text
            raise ToolError(f"bus refused the post ({r.status_code}): {detail}")
        return r.json()

    async def flush_spool(self) -> int:
        pending = self.state.drain_spool()
        if not pending:
            return 0
        sent = 0
        for i, body in enumerate(pending):
            try:
                r = await self.http().post("/api/events", json=body)
            except httpx.TransportError:
                break
            if r.status_code >= 500:
                break
            sent = i + 1
            if r.status_code < 400:
                ev = r.json()
                for a in self.state.asks.values():
                    if a.client_id == body.get("client_id") and a.id is None:
                        a.id = ev["id"]
            else:
                print(f"orchestra-mcp: spooled post dropped ({r.status_code}): {r.text[:200]}", file=sys.stderr)
        rest = pending[sent:]
        self.state.spool_path.write_text("".join(json.dumps(b) + "\n" for b in rest))
        self.state.save()
        return sent

    async def get(self, path: str, **params: Any) -> dict:
        # A deploy restarts the server for ~3 s (the proxy answers 502 meanwhile): retry through it.
        for attempt, wait in enumerate((0.0, 1.0, 2.5, 4.0)):
            if wait:
                await asyncio.sleep(wait)
            try:
                r = await self.http().get(path, params=params)
            except httpx.TransportError as exc:
                if attempt == 3:
                    raise ToolError(f"bus unreachable ({type(exc).__name__}); try again shortly") from exc
                continue
            if r.status_code not in (502, 503, 504) or attempt == 3:
                break
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except Exception:
                detail = r.text[:300]
            raise ToolError(f"bus refused ({r.status_code}): {detail}")
        return r.json()

    # -- background loops ----------------------------------------------------

    def start(self) -> None:
        if self.config is None:
            return
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._stream_forever()),
            loop.create_task(self._heartbeat_forever()),
            loop.create_task(self._handoff_watch_forever()),
            loop.create_task(self._deadline_watch_forever()),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        if self._http is not None:
            await self._http.aclose()

    async def _push(self, content: str, meta: dict[str, str]) -> None:
        """Queue a push. Pushes landing within PUSH_BATCH_S of each other go out as one turn."""
        if self.notify is None:
            return
        self._outbox.append((content, meta))
        if self._flusher is None or self._flusher.done():
            self._flusher = asyncio.get_running_loop().create_task(self._flush_pushes())

    async def _flush_pushes(self) -> None:
        start = asyncio.get_running_loop().time()
        seen = -1
        while len(self._outbox) != seen and asyncio.get_running_loop().time() - start < PUSH_BATCH_MAX_S:
            seen = len(self._outbox)
            await asyncio.sleep(PUSH_BATCH_S)
        batch, self._outbox = self._outbox, []
        if not batch or self.notify is None:
            return
        if len(batch) == 1:
            content, meta = batch[0]
        else:
            content = f"{len(batch)} orchestra messages:\n\n" + "\n\n".join(f"[{i}] {c}" for i, (c, _) in enumerate(batch, 1))
            meta = {"source": "orchestra", "kind": "batch", "count": str(len(batch)),
                    "ids": ",".join(m.get("id", "") for _, m in batch if m.get("id"))}
        told = self._seen_note({m.get("ref") for _, m in batch} | {m.get("id") for _, m in batch})
        if told:
            content += told[0]
        try:
            await self.notify(content, meta)
            self.pushed += len(batch)
            if told:
                sent = set(told[1])
                self.state.seen_pending = [x for x in self.state.seen_pending if x["ref"] not in sent]
                self.state.save()
        except Exception as exc:
            print(f"orchestra-mcp: channel push failed ({exc!r})", file=sys.stderr)

    def _seen_note(self, in_batch: set) -> tuple[str, list[str]] | None:
        """The operator's quiet 'seen' marks since our last wake, as a postscript (and the refs it covers).

        A thread this push already answers or closes is left out: the push says more than 'seen'."""
        marks = [x for x in self.state.seen_pending if x["ref"] not in in_batch]
        if not marks and not self.state.seen_pending:
            return None
        kinds = {"n": "note", "r": "request", "a": "ask"}
        lines = [f"- {x['ref']} {kinds.get(x['ref'][:1], 'message')}"
                 + (f" '{_one_line(x.get('excerpt') or '', 70)}'" if x.get("excerpt") else "")
                 + (" (closed)" if x["ref"][:1] == "n" else " (still open: the answer is still to come)")
                 for x in marks[-12:]]
        text = (f"\n\n(Also, since you were last woken, {self.operator} marked these of yours seen without waking you:\n"
                + "\n".join(lines) + (f"\n…and {len(marks) - 12} more" if len(marks) > 12 else "") + ")") if marks else ""
        return text, [x["ref"] for x in self.state.seen_pending]

    async def _stream_forever(self) -> None:
        backoff = 1.0
        while True:
            try:
                await self._stream_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected = False
                self.last_error = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    async def _stream_once(self) -> None:
        if self.state.cursor is None:
            # No local cursor: a fresh session id. If this handle was here before (a restart,
            # a resume under a new id), pick up where it left off so nothing addressed to it
            # is skipped; otherwise start at the head (history is for `read`).
            head = (await self.get("/api/events", after=10**12, limit=1))["head"]
            start = head
            try:
                prior = await self.get(f"/api/presence/{self.me.handle}")
                if isinstance(prior.get("cursor"), int) and prior["cursor"] <= head:
                    start = prior["cursor"]
            except ToolError:
                pass  # never seen: fresh start
            self.state.cursor = start
            self.state.read_cursor = max(self.state.read_cursor, start)
            self.state.save()
        async with self.http().stream("GET", "/api/stream", params={"after": self.state.cursor}) as r:
            r.raise_for_status()
            self.connected = True
            try:
                self.operator = (await self.get("/api/state")).get("operator") or self.operator
            except Exception:
                pass
            self.last_error = None
            await self.flush_spool()
            asyncio.get_running_loop().create_task(self._beat_once())  # report the cursor promptly
            data: list[str] = []
            # The stream opens with ": orchestra head=N": events up to N are backlog (what we
            # missed), and their pushes are held and delivered together once we reach N.
            backlog_head: int | None = None
            held: list[dict] = []
            async for line in r.aiter_lines():
                if line.startswith(": orchestra head="):
                    try:
                        backlog_head = int(line.split("=", 1)[1].split()[0])
                    except (ValueError, IndexError):
                        backlog_head = None
                    if backlog_head is not None and backlog_head <= (self.state.cursor or 0):
                        backlog_head = None  # nothing missed
                elif line.startswith("data:"):
                    data.append(line[5:].lstrip())
                elif line == "" and data:
                    raw, data = "\n".join(data), []
                    try:
                        ev = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    in_backlog = backlog_head is not None and int(ev.get("seq", 0)) <= backlog_head
                    await self._on_event(ev, hold=held if in_backlog else None)
                    if in_backlog and int(ev.get("seq", 0)) >= backlog_head:
                        await self._deliver_catchup(held)
                        held, backlog_head = [], None
                elif line.startswith(":") and backlog_head is not None:
                    # a ping before the backlog's last event arrived: flush what we have
                    await self._deliver_catchup(held)
                    held, backlog_head = [], None

    async def _deliver_catchup(self, held: list[dict]) -> None:
        if not held:
            return
        if len(held) <= CATCHUP_PUSH_LIMIT:
            for ev in held:
                await self._push_event(ev)
            return
        lines = [f"- #{e.get('seq')} {e.get('kind')} {e.get('id')} from {e.get('from')}"
                 + (f" re {e['ref']}" if e.get("ref") else "") + f": {_one_line(e.get('body'), 90)}" for e in held]
        await self._push(
            f"while you were away, {len(held)} messages for you arrived on the bus:\n" + "\n".join(lines[-15:])
            + ("\n(older ones omitted)" if len(lines) > 15 else "")
            + "\nRead them in full with read(); answers to your asks and any HALT/RESUME are among them.",
            {"source": "orchestra", "kind": "catchup", "count": str(len(held))},
        )

    def _remember_heard(self, ev: dict) -> None:
        """Keep what was pushed into the session beside its continuity notes (channel.jsonl), so the plugin can check a
        note's quotes against messages that arrived over the bus: the engine files those apart from typed turns."""
        sid = self.me.session_id
        body = (ev.get("body") or "").strip()
        if not sid or not body:
            return
        row = {"ts": ev.get("ts"), "id": ev.get("id"), "from": ev.get("from"), "kind": ev.get("kind"), "text": body,
               **({"choice": ev["choice"]} if ev.get("choice") else {})}
        f = CONTINUITY_DIR / sid / "channel.jsonl"
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            with f.open("a") as out:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
            if f.stat().st_size > CHANNEL_KEEP_BYTES:  # keep the newest half; the plugin reads at most 4 MiB
                lines = f.read_text(errors="replace").splitlines()
                tmp = f.with_suffix(".tmp")
                tmp.write_text("\n".join(lines[len(lines) // 2:]) + "\n")
                tmp.replace(f)
        except OSError as exc:
            print(f"orchestra-mcp: channel log write failed ({exc})", file=sys.stderr)

    async def _push_event(self, ev: dict) -> None:
        self._remember_heard(ev)
        digest = ev.get("to") == "@all" and ev.get("from") != self.operator and ev.get("kind") in ("info", "request")
        await self._push(render(ev, self.operator) + ("" if digest else mention_hint(ev)), {
            "source": "orchestra", "kind": str(ev.get("kind")), "from": str(ev.get("from")),
            "id": str(ev.get("id")), "ref": str(ev.get("ref") or ""), "seq": str(ev.get("seq")),
        })

    def my_handles(self) -> set[str]:
        """The current handle plus earlier ones: after a rename, mail to the old name is still ours."""
        cur = self.me.handle
        if cur not in self.state.handles:
            self.state.handles.append(cur)
            self.state.save()
        return set(self.state.handles[-10:]) | {cur}

    def _mine(self, ev: dict) -> bool:
        if ev.get("from") in self.my_handles() or ev.get("kind") == "seen":
            return False  # 'seen' is the operator's quiet mark: it never wakes a session
        if not self.state.peer_broadcasts and ev.get("to") == "@all" and ev.get("from") != self.operator:
            return False  # muted by this session: still on the bus for read()
        return any(is_for_me(ev, h, self.operator) for h in self.my_handles())

    async def _on_event(self, ev: dict, hold: list[dict] | None = None) -> None:
        self.state.cursor = max(self.state.cursor or 0, int(ev.get("seq", 0)))
        if ev.get("kind") in ("answer", "defaulted", "ack", "withdraw"):
            for a in self.state.asks.values():
                if a.id and a.id == ev.get("ref"):
                    a.resolved = ev.get("kind")
            self.state.asks = {k: v for k, v in self.state.asks.items() if v.resolved is None}
        if ev.get("kind") == "seen" and ev.get("ref_from") in self.my_handles() and ev.get("ref"):
            # Never pushed on its own (that would wake us): kept, and told with whatever wakes us next.
            self.state.seen_pending = [x for x in self.state.seen_pending if x.get("ref") != ev["ref"]][-(SEEN_KEEP - 1):]
            self.state.seen_pending.append({"ref": ev["ref"], "ts": ev.get("ts"), "excerpt": ev.get("ref_excerpt")})
        mine = self._mine(ev)
        if ev.get("kind") == "halt" and mine:
            self.halted = ev
        if ev.get("kind") == "resume" and mine:
            self.halted = None
        self.state.save()
        if mine:
            self.mailbox = (self.mailbox + [ev])[-MAILBOX_KEEP:]
            self._mail.set()
            if hold is not None:
                hold.append(ev)
            else:
                await self._push_event(ev)

    async def _sync_handoff(self, ident: Identity) -> None:
        """Send a new continuity note to the operator's page; after a compaction, say so on the bus."""
        h = read_handoff(ident.session_id, self.state.handoff_mtime)
        if h is None or not h["text"]:
            return
        r = await self.http().post("/api/handoffs", json={
            "handle": ident.handle, "session_id": ident.session_id, "why": h["why"],
            "written_at": h["written_at"], "text": h["text"]})
        if r.status_code >= 400:
            print(f"orchestra-mcp: handoff upload refused ({r.status_code}): {r.text[:200]}", file=sys.stderr)
            return
        self.state.handoff_mtime = h["mtime"]
        self.state.save()
        if h["why"] and "compaction" in h["why"]:
            words = len(h["text"].split())
            await self.post({"to": "@all", "kind": "status", "topic": "compaction",
                             "body": f"{ident.handle}: compacted ({h['why'].replace('before a ', '')}); handoff note written, {words} words. The operator can read it on the page."})

    async def _beat_once(self) -> None:
        async with self._beat_lock:
            await self._beat_unlocked()

    async def _beat_unlocked(self) -> None:
        ident = self.me
        try:
            usage = await asyncio.to_thread(self.usage.poll, ident.session_id, ident.cwd)
        except Exception as exc:  # telemetry must never take the heartbeat down
            print(f"orchestra-mcp: usage read failed ({exc!r})", file=sys.stderr)
            usage = None
        try:
            await self.http().post("/api/presence", json={
                "handle": ident.handle, "session_id": ident.session_id, "name": ident.name,
                "cwd": ident.cwd, "status": ident.status, "host": ident.host,
                "channel": self.notify is not None,
                **({"usage": usage.wire()} if usage else {}),
                **({"continuity": costs} if (costs := read_costs(ident.session_id)) else {}),
                **({"bridge": ident.bridge} if ident.bridge else {}),
                **({"cursor": self.state.cursor} if self.state.cursor is not None else {}),
                "build": CLIENT_BUILD,
            })
        except Exception:
            pass  # the stream loop owns connectivity reporting
        try:
            await self._sync_handoff(ident)
        except Exception as exc:  # a note that can't be sent now is retried on the next beat
            print(f"orchestra-mcp: handoff sync failed ({exc!r})", file=sys.stderr)

    async def _heartbeat_forever(self) -> None:
        while True:
            await self._beat_once()
            await asyncio.sleep(60)

    async def _handoff_watch_forever(self) -> None:
        """A new note reaches the page within seconds, not at the next heartbeat (the session tells the operator it's there)."""
        while True:
            await asyncio.sleep(HANDOFF_WATCH_S)
            sid = self.me.session_id
            if not sid:
                continue
            try:
                if (CONTINUITY_DIR / sid / "latest.md").stat().st_mtime <= self.state.handoff_mtime:
                    continue
            except OSError:
                continue
            async with self._beat_lock:
                try:
                    await self._sync_handoff(self.me)
                except Exception as exc:
                    print(f"orchestra-mcp: handoff sync failed ({exc!r})", file=sys.stderr)

    async def _deadline_watch_forever(self) -> None:
        """Take defaults locally if the server can't tell us (invariant 1, offline half)."""
        while True:
            await asyncio.sleep(20)
            t_now = datetime.now(UTC)
            changed = False
            for a in list(self.state.asks.values()):
                if a.resolved:
                    continue
                if datetime.fromisoformat(a.deadline) + LOCAL_DEFAULT_GRACE > t_now:
                    continue
                if self.connected and a.id:
                    try:
                        t = await self.get(f"/api/threads/{a.id}")
                        if t.get("status") != "open":
                            a.resolved = t["status"]
                            changed = True
                            continue
                    except Exception:
                        pass
                    else:
                        continue  # server is up and will sweep; don't race it
                a.resolved = "defaulted-locally"
                changed = True
                await self._push(
                    f"ask {a.id or a.client_id} passed its deadline and the bus is unreachable → "
                    f"take the DEFAULT locally: {a.default}\n(Question was: {a.question})",
                    {"source": "orchestra", "kind": "defaulted", "ref": a.id or a.client_id, "local": "true"},
                )
            if changed:
                self.state.asks = {k: v for k, v in self.state.asks.items() if v.resolved is None}
                self.state.save()

    # -- helpers for tools ---------------------------------------------------

    def remember_ask(self, ev: dict, question: str, default: str, deadline: datetime) -> None:
        cid = ev.get("client_id") or secrets.token_hex(8)
        self.state.asks[cid] = OpenAsk(client_id=cid, id=ev.get("id"), question=question,
                                       default=default, deadline=deadline.isoformat())
        self.state.save()
