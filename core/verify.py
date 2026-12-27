"""Verification layer: the harness, not the model, decides what counts as done.

Like Muse: sent ≠ delivered, applied ≠ confirmed, and a worker's claim isn't proof. The model asks to record
something; this checks the chat's own tool history (pages actually opened, Submit clicks the user actually
approved, emails actually sent) before the job-applications tracker accepts it, and keeps one row per job.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from urllib.parse import urlparse

from . import db, trackers

STATUSES = ["shortlisted", "verified – open", "applied – confirmed", "submitted – unconfirmed",
            "waiting for user – <what>", "skipped – <reason>", "emailed", "bounced", "replied"]
_PREFIXED = ("waiting for user", "skipped")
# Lead sources only: a job seen here must be checked on the employer's own careers page / ATS
AGGREGATORS = ("linkedin.", "wellfound.", "angel.co", "naukri.", "indeed.", "instahyre.", "glassdoor.",
               "foundit.", "monster.", "ziprecruiter.", "simplyhired.", "cutshort.", "hirist.", "iimjobs.",
               "jooble.", "talent.com")
# Once a job reaches one of these, weaker statuses don't overwrite it
_FINAL = {"applied – confirmed", "emailed", "bounced", "replied"}
_NOT_DONE = ("The user declined", "This action needs the user's approval", "Tool error", "Unknown tool")
_EMPTY = {"", "pending", "none", "n/a", "na", "-", "tbd", "unknown"}


def is_job_tracker(name: str) -> bool:
    s = trackers._slug(name or "")
    return "job" in s or "application" in s


def _host(url: str) -> str:
    try:
        return (urlparse(url if "//" in url else "https://" + url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def is_aggregator(url: str) -> bool:
    h = _host(url)
    return any(a in h for a in AGGREGATORS)


def normalize_status(s: str) -> str | None:
    s = re.sub(r"\s+[-—–:]+\s*|\s*[-—–:]+\s+", " – ", str(s or "").strip().lower())
    for full in ("shortlisted", "verified – open", "applied – confirmed", "submitted – unconfirmed",
                 "emailed", "bounced", "replied"):
        if s == full:
            return full
    for p in _PREFIXED:
        if s.startswith(p + " – ") and len(s) > len(p) + 3:
            return s
    return None


# ------------------------------------------------------------ evidence from the chat's own tool history
def _executed(messages: list[dict]):
    """(name, args, result message) for every tool call that actually ran in this chat."""
    results = {m.get("tool_call_id"): m for m in messages if m.get("role") == "tool"}
    for m in messages:
        for c in m.get("tool_calls") or []:
            r = results.get(c.get("id"))
            if not r or str(r.get("content", "")).startswith(_NOT_DONE):
                continue
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError):
                args = {}
            yield c["function"]["name"], args if isinstance(args, dict) else {}, r


def evidence(messages: list[dict]) -> dict:
    pages, submits, emails = [], [], []
    for name, args, r in _executed(messages):
        url = r.get("url") or (args.get("url") if name in ("browser_open", "web_fetch") else "")
        if url:
            pages.append(url)
        if name in ("browser_click", "browser_type") and args.get("consequential"):
            submits.append({"url": r.get("url", ""), "page_after": str(r.get("content", ""))[:400]})
        if name == "email_send":
            emails.append({"to": args.get("to", ""), "subject": args.get("subject", ""),
                           "result": str(r.get("content", ""))[:200]})
    return {"pages": pages, "submits": submits, "emails": emails}


def _opened(ev: dict, url: str) -> bool:
    h = _host(url)
    return bool(h) and any(_host(p) == h for p in ev["pages"])


# ------------------------------------------------------------ tracker guard
def _key(entry: dict) -> tuple[str, str]:
    norm = lambda v: re.sub(r"[^a-z0-9]+", " ", str(v or "").lower()).strip()
    return norm(entry.get("company")), norm(entry.get("role"))


def track_job(messages: list[dict], tracker: str, entry) -> str:
    """tracker_add for the job-applications tracker, with the checks above. Returns the tool result text."""
    if isinstance(entry, str):
        try:
            entry = json.loads(entry)
        except json.JSONDecodeError:
            return "Rejected: entry must be an object with company, role, jd_link, status…"
    entry = {k: v for k, v in dict(entry).items() if v not in (None, "")}
    if not (entry.get("company") and entry.get("role")):
        return "Rejected: company and role are required."
    status = normalize_status(entry.get("status", "shortlisted"))
    if not status:
        return (f"Rejected: status {entry.get('status')!r} isn't one of: {', '.join(STATUSES)}. Pick the one that "
                "matches what actually happened.")
    entry["status"] = status
    link = str(entry.get("jd_link", ""))
    ev = evidence(messages)
    problems = []
    if status in ("verified – open", "applied – confirmed", "submitted – unconfirmed"):
        if not link or is_aggregator(link):
            problems.append(f"jd_link {link or '(empty)'} isn't the employer's official careers page or ATS. "
                            "LinkedIn, Wellfound, Naukri, Indeed… are lead sources only: find the job on the "
                            "company's own site and use that link")
        elif not _opened(ev, link):
            problems.append(f"{_host(link)} wasn't opened in this chat. Open it with browser_open and check the "
                            "job is still open before recording it")
    if status in ("applied – confirmed", "submitted – unconfirmed") and not ev["submits"]:
        problems.append("no Submit click was approved and made in this chat (browser_click with "
                        "consequential=true). Without one this job wasn't submitted — use 'verified – open' or "
                        "'waiting for user – <what>'. (If a background job did the submitting, it records "
                        "the result in its own chat.)")
    if status == "applied – confirmed" and str(entry.get("confirmation", "")).strip().lower() in _EMPTY:
        problems.append("'applied – confirmed' needs the confirmation you saw (application ID or the confirmation "
                        "page's message) in `confirmation`. Didn't see one → 'submitted – unconfirmed'")
    if status == "emailed" and not ev["emails"]:
        problems.append("no email_send ran in this chat, so nothing was emailed")
    if problems:
        return "Rejected — not recorded:\n- " + "\n- ".join(problems)

    entry.setdefault("date", dt.date.today().isoformat())
    if status in ("applied – confirmed", "submitted – unconfirmed", "emailed"):
        entry.setdefault("applied_on", dt.date.today().isoformat())
    return _upsert(tracker, entry)


def _upsert(tracker: str, entry: dict) -> str:
    """One row per company + role: update the existing row instead of adding a duplicate."""
    slug = trackers._slug(tracker)
    with db.transaction() as c:
        t = c.execute("SELECT name, columns, rows FROM trackers WHERE slug=%s FOR UPDATE", (slug,)).fetchone()
        if not t:
            return trackers.add_row(tracker, entry)
        rows, key = list(t["rows"]), _key(entry)
        hit = next((i for i in range(len(rows) - 1, -1, -1) if _key(rows[i]) == key), None)
        cols = t["columns"] + [k for k in entry if k not in t["columns"]]
        if hit is None:
            rows.append(entry)
            msg = f"Added {entry['company']} – {entry['role']} ({entry['status']}) to '{t['name']}'."
        else:
            old = rows[hit]
            old_status = normalize_status(old.get("status", "")) or str(old.get("status", ""))
            if old_status in _FINAL and entry["status"] not in _FINAL:
                return (f"Not changed: {entry['company']} – {entry['role']} is already '{old.get('status')}' "
                        f"(since {old.get('applied_on') or old.get('date')}). Don't apply again.")
            rows[hit] = {**old, **entry, "date": old.get("date", entry["date"])}
            msg = (f"Updated {entry['company']} – {entry['role']}: {old.get('status', '?')} → {entry['status']} "
                   f"in '{t['name']}' (no duplicate row).")
        c.execute("UPDATE trackers SET columns=%s, rows=%s WHERE slug=%s", (db.J(cols), db.J(rows), slug))
    return msg
