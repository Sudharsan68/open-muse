"""Trackers: small tables the agent (or you) keep — expenses, calories, job applications, prices…"""
from __future__ import annotations

import datetime as dt
import re

from . import db


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or "tracker"


def list_trackers() -> list[dict]:
    return db.rows("SELECT name, slug, jsonb_array_length(rows) AS rows, columns FROM trackers ORDER BY name")


def get(name: str) -> dict | None:
    return db.one("SELECT name, description, columns, rows FROM trackers WHERE slug=%s", (_slug(name),))


def save(t: dict) -> None:
    db.run("""INSERT INTO trackers (slug,name,description,columns,rows) VALUES (%s,%s,%s,%s,%s)
              ON CONFLICT (slug) DO UPDATE SET name=EXCLUDED.name, description=EXCLUDED.description,
                columns=EXCLUDED.columns, rows=EXCLUDED.rows""",
           (_slug(t["name"]), t["name"], t.get("description", ""), db.J(t["columns"]), db.J(t["rows"])))


def create(name: str, columns: list[str], description: str = "") -> dict:
    t = get(name) or {"name": name, "description": description,
                      "columns": ["date"] + [c for c in columns if c != "date"], "rows": []}
    save(t)
    return t


def delete(name: str) -> None:
    db.run("DELETE FROM trackers WHERE slug=%s", (_slug(name),))


def add_row(name: str, entry: dict) -> str:
    entry = {"date": dt.date.today().isoformat(), **entry}
    with db.transaction() as c:
        t = c.execute("SELECT name, columns FROM trackers WHERE slug=%s FOR UPDATE", (_slug(name),)).fetchone()
        if not t:
            cols = ["date"] + [k for k in entry if k != "date"]
            c.execute("INSERT INTO trackers (slug,name,columns,rows) VALUES (%s,%s,%s,'[]')",
                      (_slug(name), name, db.J(cols)))
            t = {"name": name, "columns": cols}
        cols = t["columns"] + [k for k in entry if k not in t["columns"]]
        row = c.execute("UPDATE trackers SET columns=%s, rows = rows || %s WHERE slug=%s "
                        "RETURNING jsonb_array_length(rows) AS n",
                        (db.J(cols), db.J([entry]), _slug(name))).fetchone()
    return f"Added to tracker '{t['name']}' (now {row['n']} rows)."


def read(name: str, last_n: int = 30) -> str:
    t = get(name)
    if not t:
        return f"No tracker named {name!r}. Existing: {[x['name'] for x in list_trackers()]}"
    rows = t["rows"][-last_n:]
    head = " | ".join(t["columns"])
    lines = [" | ".join(str(r.get(c, "")) for c in t["columns"]) for r in rows]
    return f"{t['name']} ({len(t['rows'])} rows)\n{head}\n" + "\n".join(lines)
