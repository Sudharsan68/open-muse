"""Background runs: the agent works in its own thread, so it keeps going when you leave the page.

Like Muse, you hand over a goal and get on with your day. Progress is saved to the session as it
happens, and the Inbox gets a note when the job is done, fails, or needs your approval.
"""
from __future__ import annotations

import threading
import time

from . import agent, store, web
from .config import load_settings


class Run:
    def __init__(self, conv: dict, decisions: dict | None):
        self.conv = conv                    # the live session dict; the agent appends to conv["messages"]
        self.decisions = decisions or {}
        self.status = "running"             # running | approval | done | error | stopped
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
        return self.status == "running"

    def stop(self):
        self._stop.set()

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
        gen = agent.run(settings, self.conv["messages"], space=space, conv_id=self.conv["id"],
                        decisions=self.decisions)
        try:
            for ev in gen:
                if self._stop.is_set():
                    gen.close()
                    self.status = "stopped"
                    break
                t = ev["type"]
                if t == "delta":
                    self.buf += ev["text"]
                elif t == "tool_call":
                    self.buf = ""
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
        except Exception as e:  # never die silently: surface it in the chat and the Inbox
            self.error, self.status = f"{type(e).__name__}: {e}", "error"
        if self.status == "running":
            self.status = "done"
        self.buf = ""
        self._save()
        self.finished = time.time()
        long_job = self.finished - self.started > 45 or self.steps >= 4
        if self.status == "done" and long_job:
            store.notify(f"✓ {title}", self.final[:600], self.conv["id"], "update")
        elif self.status == "error":
            store.notify(f"{title} stopped", self.error[:600], self.conv["id"], "error")
        if self.status == "done" and self.final and settings["agent"].get("auto_memory"):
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
