"""PostgreSQL access: connection pool, schema, and one-time import of the old JSON files.

The database URL comes from HARNESS_DATABASE_URL, else settings["database_url"],
else the local Docker database from docker-compose.yml.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .config import DATA_DIR, load_settings

DEFAULT_URL = "postgresql://harness:harness@127.0.0.1:5432/harness"
_pool: ConnectionPool | None = None
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL DEFAULT 'New chat',
    space_id   TEXT,
    task_id    TEXT,
    pinned     BOOLEAN NOT NULL DEFAULT FALSE,
    archived   BOOLEAN NOT NULL DEFAULT FALSE,
    created    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sessions_updated_idx ON sessions (updated DESC);

CREATE TABLE IF NOT EXISTS messages (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq        INT  NOT NULL,
    data       JSONB NOT NULL,
    created    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, seq)
);

CREATE TABLE IF NOT EXISTS spaces (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    emoji        TEXT NOT NULL DEFAULT '📁',
    instructions TEXT NOT NULL DEFAULT '',
    created      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS inbox (
    id      TEXT PRIMARY KEY,
    ts      TIMESTAMPTZ NOT NULL DEFAULT now(),
    title   TEXT NOT NULL,
    body    TEXT NOT NULL DEFAULT '',
    conv_id TEXT,
    kind    TEXT NOT NULL DEFAULT 'info',
    read    BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS activity (
    id      BIGSERIAL PRIMARY KEY,
    ts      TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind    TEXT NOT NULL,
    name    TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT '',
    status  TEXT NOT NULL DEFAULT 'done',
    conv_id TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id   TEXT PRIMARY KEY,
    data JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS trackers (
    slug        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    columns     JSONB NOT NULL DEFAULT '[]',
    rows        JSONB NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS documents (
    name    TEXT PRIMARY KEY,
    source  TEXT NOT NULL DEFAULT 'upload',
    chars   INT  NOT NULL DEFAULT 0,
    created TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS chunks (
    doc_name TEXT NOT NULL REFERENCES documents(name) ON DELETE CASCADE,
    idx      INT  NOT NULL,
    text     TEXT NOT NULL,
    tsv      TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    PRIMARY KEY (doc_name, idx)
);
CREATE INDEX IF NOT EXISTS chunks_tsv_idx ON chunks USING GIN (tsv);
"""


def database_url() -> str:
    return os.environ.get("HARNESS_DATABASE_URL") or load_settings().get("database_url") or DEFAULT_URL


def pool() -> ConnectionPool:
    global _pool
    with _lock:
        if _pool is None:
            p = ConnectionPool(database_url(), min_size=1, max_size=10, open=False,
                               kwargs={"row_factory": dict_row, "autocommit": True})
            p.open(wait=True, timeout=5)
            with p.connection() as c:
                c.execute(SCHEMA)
            _pool = p
            _import_json_files()
    return _pool


def reset() -> None:
    """Drop the pool (after the URL changes or the server restarts)."""
    global _pool
    with _lock:
        if _pool is not None:
            _pool.close()
        _pool = None


def ping() -> str:
    return rows("SELECT version() AS v")[0]["v"]


def _iso(v):
    if isinstance(v, dt.datetime):
        return (v.astimezone() if v.tzinfo else v).isoformat(timespec="seconds")
    return v.isoformat() if isinstance(v, dt.date) else v


def rows(sql: str, params=None) -> list[dict]:
    with pool().connection() as c:
        cur = c.execute(sql, params)
        if cur.description is None:
            return []
        return [{k: _iso(v) for k, v in r.items()} for r in cur.fetchall()]


def one(sql: str, params=None) -> dict | None:
    r = rows(sql, params)
    return r[0] if r else None


def run(sql: str, params=None) -> int:
    with pool().connection() as c:
        return c.execute(sql, params).rowcount


def transaction():
    """`with db.transaction() as c:` — several statements, committed together."""
    class _Tx:
        def __enter__(self):
            self.cm = pool().connection()
            self.c = self.cm.__enter__()
            self.tx = self.c.transaction()
            self.tx.__enter__()
            return self.c

        def __exit__(self, *exc):
            self.tx.__exit__(*exc)
            return self.cm.__exit__(*exc)

    return _Tx()


J = Jsonb  # wrap dicts/lists for JSONB parameters


# ---------------------------------------------------------------- one-time import
def _import_json_files() -> None:
    """Move data written by the file-based version into Postgres (once)."""
    def ts(v):  # old files stored local time without a zone
        if not v:
            return None
        d = dt.datetime.fromisoformat(v)
        return d if d.tzinfo else d.astimezone()

    def load(p):
        try:
            return json.loads(p.read_text("utf-8"))
        except Exception:
            return None

    with _pool.connection() as c:
        conv_dir = DATA_DIR / "conversations"
        if conv_dir.is_dir():
            for p in conv_dir.glob("*.json"):
                conv = load(p)
                if not conv or not conv.get("messages"):
                    continue
                c.execute("INSERT INTO sessions (id,title,space_id,task_id,created,updated) VALUES (%s,%s,%s,%s,%s,%s) "
                          "ON CONFLICT (id) DO NOTHING",
                          (conv["id"], conv.get("title") or "New chat", conv.get("space_id"), conv.get("task_id"),
                           ts(conv.get("created")) or dt.datetime.now().astimezone(),
                           ts(conv.get("updated")) or dt.datetime.now().astimezone()))
                for i, m in enumerate(conv["messages"]):
                    c.execute("INSERT INTO messages (session_id,seq,data) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                              (conv["id"], i, Jsonb(m)))
            conv_dir.rename(conv_dir.with_name("conversations.imported"))
        for name, sql, fields in [
            ("spaces.json", "INSERT INTO spaces (id,name,emoji,instructions) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
             lambda s: (s["id"], s["name"], s.get("emoji", "📁"), s.get("instructions", ""))),
            ("inbox.json", "INSERT INTO inbox (id,ts,title,body,conv_id,kind,read) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                           "ON CONFLICT DO NOTHING",
             lambda i: (i["id"], ts(i["ts"]), i["title"], i.get("body", ""), i.get("conv_id"), i.get("kind", "info"),
                        i.get("read", False))),
            ("tasks.json", "INSERT INTO tasks (id,data) VALUES (%s,%s) ON CONFLICT DO NOTHING",
             lambda t: (t["id"], Jsonb(t))),
        ]:
            p = DATA_DIR / name
            if p.exists():
                for item in load(p) or []:
                    c.execute(sql, fields(item))
                p.rename(p.with_suffix(".json.imported"))
        act = DATA_DIR / "activity.jsonl"
        if act.exists():
            for line in act.read_text("utf-8").splitlines():
                if line.strip():
                    a = json.loads(line)
                    c.execute("INSERT INTO activity (ts,kind,name,detail,status,conv_id) VALUES (%s,%s,%s,%s,%s,%s)",
                              (ts(a["ts"]), a["kind"], a["name"], a.get("detail", ""), a.get("status", "done"),
                               a.get("conv_id")))
            act.rename(act.with_suffix(".jsonl.imported"))
        tdir = DATA_DIR / "trackers"
        if tdir.is_dir():
            for p in tdir.glob("*.json"):
                t = load(p)
                if t:
                    c.execute("INSERT INTO trackers (slug,name,description,columns,rows) VALUES (%s,%s,%s,%s,%s) "
                              "ON CONFLICT DO NOTHING", (p.stem, t["name"], t.get("description", ""),
                                                         Jsonb(t["columns"]), Jsonb(t["rows"])))
            tdir.rename(tdir.with_name("trackers.imported"))
        kidx = DATA_DIR / "knowledge" / "index.json"
        if kidx.exists():
            for name, d in (load(kidx) or {}).get("docs", {}).items():
                c.execute("INSERT INTO documents (name,source,chars) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                          (name, d["source"], d["chars"]))
                for i, ch in enumerate(d["chunks"]):
                    c.execute("INSERT INTO chunks (doc_name,idx,text) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                              (name, i, ch))
            kidx.rename(kidx.with_suffix(".json.imported"))
