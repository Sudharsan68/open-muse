"""Background runs: the agent works in its own thread, so it keeps going when you leave the page.

Like Muse, you hand over a goal and get on with your day. Progress is saved to the session as it
happens, and the Inbox gets a note when the job is done, fails, or needs your approval.
"""
from __future__ import annotations

import datetime as dt
import threading
import time

from . import agent, db, openclaw, store, web
from .config import load_settings


class Run:
    def __init__(self, conv: dict, decisions: dict | None):
        self.conv = conv                    # the live session dict; the agent appends to conv["messages"]
        self.decisions = decisions or {}
        self.status = "running"             # running | waiting | approval | done | error | stopped
        self.note = ""                      # short status line, e.g. "Rate limited — retrying in 20s…"
        self.until: float | None = None     # waiting: when the model's limit resets
        self.limit_text = ""
        self._wake = threading.Event()
        self.buf = ""                       # reply text streaming in right now
        self.error = ""
        self.final = ""
        self.started = time.time()
        self.finished: float | None = None
        self.steps = 0
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._work, name=f"run-{conv['id']}", daemon=True)

    @property
    def active(self) -> bool:
        return self.status in ("running", "waiting")

    def stop(self):
        self._stop.set()
        self._wake.set()

    def resume_now(self):
        """Skip the wait for a rate-limit reset (e.g. after adding a model or credits)."""
        self._wake.set()

    def _wait_for_reset(self, title: str) -> bool:
        """Sleep until the limit resets (or the user says resume / stop). True = keep going."""
        self.status, self._wake = "waiting", threading.Event()
        at = dt.datetime.fromtimestamp(self.until or time.time() + 60)
        store.notify(f"{title} — paused until {at:%H:%M}",
                     f"The model hit its limit. I'll continue automatically at {at:%H:%M}"
                     f"{'' if at.date() == dt.date.today() else f' on {at:%a %d %b}'}. To continue sooner, add "
                     "another model in Settings → Models and press Resume now.", self.conv["id"], "info")
        while not self._stop.is_set() and time.time() < (self.until or 0) + 5:
            if self._wake.wait(timeout=1.0):
                break
        if self._stop.is_set():
            self.status = "stopped"
            return False
        self.status, self.until, self.note = "running", None, ""
        return True

    def _save(self):
        try:
            store.save_conversation(self.conv)
        except Exception as e:  # keep working; the next save catches up
            store.log("run", "save failed", str(e), "error", self.conv["id"])

    def _work(self):
        web.set_tab(self.conv["id"])  # this chat's own browser tab
        settings = load_settings()
        space = store.get_space(self.conv.get("space_id"))
        title = self.conv.get("title") or "Task"
        try:
            while self._attempt(settings, space, title):
                settings = load_settings()  # pick up a model added while we waited
        except Exception as e:  # never die silently: surface it in the chat and the Inbox
            self.error, self.status = f"{type(e).__name__}: {e}", "error"
        self._finish(settings, title)

    def _attempt(self, settings, space, title) -> bool:
        """One pass of the agent. True = paused by a rate limit and resumed: run again."""
        gen = agent.run(settings, self.conv["messages"], space=space, conv_id=self.conv["id"],
                        decisions=self.decisions)
        self.decisions = {}
        limited = False
        for ev in gen:
            if self._stop.is_set():
                gen.close()
                self.status = "stopped"
                break
            t = ev["type"]
            if t == "delta":
                self.buf += ev["text"]
            elif t == "status":
                self.note = ev["text"]
            elif t == "rate_limit":
                self.until, self.limit_text, self.note = ev["until"], ev["text"], ""
                limited = True
            elif t == "tool_call":
                self.buf, self.note = "", ""
                self.steps += 1
                self._save()
            elif t == "tool_result":
                self._save()
            elif t == "approval":
                self.status = "approval"
                store.notify(f"{title} — needs your approval",
                             f"{ev['name'].replace('_', ' ')} is waiting for you. Open the chat to see "
                             "exactly what will happen and allow or decline.", self.conv["id"], "approval")
            elif t == "final":
                self.final, self.status = ev["text"], "done"
            elif t == "error":
                self.error, self.status = ev["text"], "error"
        self._save()
        return limited and self.status == "running" and self._wait_for_reset(title)

    def _archive_if_archived(self, settings):
        """The chat was archived while this run worked: archive its OpenClaw session now that the run is over."""
        if settings["backend"] != "openclaw":
            return
        try:
            row = db.one("SELECT archived FROM sessions WHERE id=%s", (self.conv["id"],))
            if row and row["archived"]:
                openclaw.set_session_archived(settings, self.conv["id"], True)
        except Exception as e:
            store.log("chat", "OpenClaw session archive", str(e)[:300], "error", self.conv["id"])

    def _finish(self, settings, title):
        if self.status == "running":
            self.status = "done"
        self.buf = ""
        self._save()
        self.finished = time.time()
        self._archive_if_archived(settings)
        long_job = self.finished - self.started > 45 or self.steps >= 4
        if self.status == "done" and long_job:
            store.notify(f"✓ {title}", self.final[:600], self.conv["id"], "update")
        elif self.status == "error":
            store.notify(f"{title} stopped", self.error[:600], self.conv["id"], "error")
        # On OpenClaw, memory is OpenClaw's own job (it writes MEMORY.md in the shared workspace)
        if self.status == "done" and self.final and settings["agent"].get("auto_memory") \
                and settings["backend"] != "openclaw":
            user_text = next((m.get("display", m["content"]) for m in reversed(self.conv["messages"])
                              if m["role"] == "user"), "")
            try:
                agent.learn_memories(settings, user_text, self.final, self.conv["id"])
            except Exception as e:
                store.log("memory", "learn failed", str(e), "error", self.conv["id"])


_runs: dict[str, Run] = {}
_lock = threading.Lock()


def start(conv: dict, decisions: dict | None = None) -> Run:
    with _lock:
        old = _runs.get(conv["id"])
        if old and old.active:
            return old
        r = _runs[conv["id"]] = Run(conv, decisions)
        r.thread.start()
        return r


def get(cid: str) -> Run | None:
    return _runs.get(cid)


def active() -> list[Run]:
    return [r for r in _runs.values() if r.active]


def stop(cid: str) -> None:
    r = _runs.get(cid)
    if r:
        r.stop()
