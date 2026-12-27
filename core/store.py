"""Persistence in PostgreSQL: chat sessions, spaces, inbox notifications and the activity log."""
from __future__ import annotations

import datetime as dt
import json
import threading

from . import db
from .config import new_id


def now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


# ------------------------------------------------------------ sessions (conversations)
def new_conversation(space_id: str | None = None, title: str = "New chat", task_id: str | None = None) -> dict:
    """An unsaved session; it is written to the database on the first save."""
    return {"id": new_id(), "title": title, "space_id": space_id, "task_id": task_id, "pinned": False,
            "archived": False, "created": now(), "updated": now(), "messages": [], "_saved": 0}


_deleted: set[str] = set()  # chats deleted in this app run (see save_conversation)
_save_locks: dict[str, threading.Lock] = {}
_save_locks_guard = threading.Lock()


def _save_lock(cid: str) -> threading.Lock:
    with _save_locks_guard:
        return _save_locks.setdefault(cid, threading.Lock())


def save_conversation(conv: dict) -> None:
    """Upsert the session and store new messages. Saves of one chat (its background run and the UI) take turns.
    The last stored message is rewritten too, because a run can update it in place (e.g. a click it marked
    consequential). Archive and star state are changed only by their own actions, never by a save."""
    if conv["id"] in _deleted:  # a run still finishing must not bring a deleted chat back
        return
    with _save_lock(conv["id"]), db.transaction() as c:
        c.execute("""INSERT INTO sessions (id,title,space_id,task_id,pinned,archived,created,updated)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,now())
                     ON CONFLICT (id) DO UPDATE SET title=EXCLUDED.title, space_id=EXCLUDED.space_id,
                       updated=now()""",
                  (conv["id"], conv.get("title") or "New chat", conv.get("space_id"), conv.get("task_id"),
                   conv.get("pinned", False), conv.get("archived", False), conv.get("created") or now()))
        stored = c.execute("SELECT count(*) AS n FROM messages WHERE session_id=%s", (conv["id"],)).fetchone()["n"]
        start = max(0, stored - 1)
        for i, m in enumerate(list(conv["messages"][start:]), start=start):
            c.execute("INSERT INTO messages (session_id,seq,data) VALUES (%s,%s,%s) "
                      "ON CONFLICT (session_id,seq) DO UPDATE SET data=EXCLUDED.data", (conv["id"], i, db.J(m)))
    conv["_saved"] = len(conv["messages"])
    conv["updated"] = now()


def load_conversation(cid: str) -> dict | None:
    s = db.one("SELECT * FROM sessions WHERE id=%s", (cid,))
    if not s:
        return None
    s["messages"] = [r["data"] for r in db.rows("SELECT data FROM messages WHERE session_id=%s ORDER BY seq", (cid,))]
    s["_saved"] = len(s["messages"])
    return s


def update_session(cid: str, **fields) -> None:
    allowed = {k: v for k, v in fields.items() if k in ("title", "space_id", "pinned", "archived")}
    if allowed:
        sets = ", ".join(f"{k}=%s" for k in allowed)
        db.run(f"UPDATE sessions SET {sets} WHERE id=%s", (*allowed.values(), cid))


def delete_sessions(ids: list[str]) -> int:
    """Delete chats with their messages and Inbox notes. Marked deleted first and waits for any save in flight,
    so a background run that is still finishing can't recreate them. Returns the number of chats deleted."""
    ids = list(ids)
    if not ids:
        return 0
    _deleted.update(ids)
    for cid in ids:
        with _save_lock(cid):
            pass
    with db.transaction() as c:
        c.execute("DELETE FROM inbox WHERE conv_id = ANY(%s)", (ids,))
        return c.execute("DELETE FROM sessions WHERE id = ANY(%s)", (ids,)).rowcount


def delete_conversation(cid: str) -> None:
    delete_sessions([cid])


def set_archived(ids: list[str], archived: bool) -> int:
    return db.run("UPDATE sessions SET archived=%s WHERE id = ANY(%s)", (archived, list(ids))) if ids else 0


def list_conversations(space_id: str | None = "*", limit: int = 200, *, search: str = "",
                       archived: bool | None = False, pinned: bool | None = None,
                       scheduled: bool | None = None) -> list[dict]:
    """Session headers, newest first. space_id='*' = any space; archived=None = both."""
    where, params = ["EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id)"], []
    if space_id != "*":
        where.append("s.space_id IS NOT DISTINCT FROM %s")
        params.append(space_id)
    if archived is not None:
        where.append("s.archived = %s")
        params.append(archived)
    if pinned is not None:
        where.append("s.pinned = %s")
        params.append(pinned)
    if scheduled is not None:
        where.append("s.task_id IS NOT NULL" if scheduled else "s.task_id IS NULL")
    if search:
        where.append("""(s.title ILIKE %s OR EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id
                         AND m.data->>'role' IN ('user','assistant')
                         AND coalesce(m.data->>'display', m.data->>'content') ILIKE %s))""")
        params += [f"%{search}%", f"%{search}%"]
    params.append(limit)
    return db.rows(f"""SELECT s.id, s.title, s.space_id, s.task_id, s.pinned, s.archived, s.created, s.updated,
                              (SELECT count(*) FROM messages m WHERE m.session_id = s.id
                               AND m.data->>'role' = 'user') AS turns
                       FROM sessions s WHERE {' AND '.join(where)}
                       ORDER BY s.pinned DESC, s.updated DESC LIMIT %s""", params)


def export_markdown(cid: str) -> str:
    c = load_conversation(cid)
    if not c:
        return ""
    out = [f"# {c['title']}", f"_{c['created']}_", ""]
    for m in c["messages"]:
        if m.get("nudge"):
            continue
        if m["role"] == "user":
            out += ["**You:**", m.get("display", m["content"]), ""]
        elif m["role"] == "assistant" and m.get("content"):
            out += ["**Assistant:**", m["content"], ""]
        for call in m.get("tool_calls") or []:
            out += [f"> ⚙️ {call['function']['name']}({call['function'].get('arguments', '')})", ""]
    return "\n".join(out)


def export_json(cid: str) -> str:
    c = load_conversation(cid) or {}
    c.pop("_saved", None)
    return json.dumps(c, indent=2, ensure_ascii=False)


# ------------------------------------------------------------ spaces
def list_spaces() -> list[dict]:
    return db.rows("SELECT * FROM spaces ORDER BY created")


def get_space(sid: str | None) -> dict | None:
    return db.one("SELECT * FROM spaces WHERE id=%s", (sid,)) if sid else None


def save_space(space: dict) -> dict:
    space.setdefault("id", new_id())
    db.run("""INSERT INTO spaces (id,name,emoji,instructions) VALUES (%s,%s,%s,%s)
              ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, emoji=EXCLUDED.emoji,
                instructions=EXCLUDED.instructions""",
           (space["id"], space["name"], space.get("emoji") or "📁", space.get("instructions") or ""))
    return space


def delete_space(sid: str) -> None:
    with db.transaction() as c:
        c.execute("UPDATE sessions SET space_id=NULL WHERE space_id=%s", (sid,))
        c.execute("DELETE FROM spaces WHERE id=%s", (sid,))


# ------------------------------------------------------------ inbox
def notify(title: str, body: str = "", conv_id: str | None = None, kind: str = "info") -> None:
    db.run("INSERT INTO inbox (id,title,body,conv_id,kind) VALUES (%s,%s,%s,%s,%s)",
           (new_id(), title, body[:2000], conv_id, kind))


def inbox(limit: int = 200) -> list[dict]:
    return db.rows("SELECT * FROM inbox ORDER BY ts DESC LIMIT %s", (limit,))


def mark_read(nid: str | None = None) -> None:
    if nid:
        db.run("UPDATE inbox SET read=TRUE WHERE id=%s", (nid,))
    else:
        db.run("UPDATE inbox SET read=TRUE")


def unread_count() -> int:
    return db.one("SELECT count(*) AS n FROM inbox WHERE NOT read")["n"]


# ------------------------------------------------------------ activity log
def log(kind: str, name: str, detail: str = "", status: str = "done", conv_id: str | None = None) -> None:
    db.run("INSERT INTO activity (kind,name,detail,status,conv_id) VALUES (%s,%s,%s,%s,%s)",
           (kind, name, detail[:500], status, conv_id))


def activity(limit: int = 500) -> list[dict]:
    return db.rows("SELECT ts,kind,name,detail,status,conv_id FROM activity ORDER BY id DESC LIMIT %s", (limit,))
