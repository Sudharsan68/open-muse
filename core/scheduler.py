"""Background tasks: prompts that run on a schedule while the app is running.

Like Muse, a task works in the background and only contacts the user (Inbox) when
something changed or an action needs approval.
"""
from __future__ import annotations

import datetime as dt
import threading
import time

from . import agent, db, store, web
from .config import load_settings, new_id

NO_CHANGE = "NO_CHANGE"
_running: set[str] = set()


def list_tasks() -> list[dict]:
    return [r["data"] for r in db.rows("SELECT data FROM tasks ORDER BY data->>'created'")]


def save_task(task: dict) -> dict:
    task.setdefault("id", new_id())
    task.setdefault("created", store.now())
    task.setdefault("last_run", None)
    task.setdefault("last_result", "")
    db.run("INSERT INTO tasks (id,data) VALUES (%s,%s) ON CONFLICT (id) DO UPDATE SET data=EXCLUDED.data",
           (task["id"], db.J(task)))
    return task


def delete_task(tid: str) -> None:
    db.run("DELETE FROM tasks WHERE id=%s", (tid,))


def next_run(task: dict) -> dt.datetime:
    if not task.get("last_run"):
        return dt.datetime.now().astimezone()
    last = dt.datetime.fromisoformat(task["last_run"])
    if last.tzinfo is None:
        last = last.astimezone()
    return last + dt.timedelta(minutes=int(task["every_minutes"]))


def run_task(task: dict) -> str:
    if task["id"] in _running:
        return "already running"
    _running.add(task["id"])
    try:
        settings = load_settings()
        conv = store.new_conversation(title=f"⏰ {task['name']}", task_id=task["id"])
        web.set_tab(conv["id"])
        prompt = (f"{task['prompt']}\n\n(This is a scheduled background run of the task '{task['name']}'. "
                  f"Previous result:\n{task.get('last_result') or '(first run)'}\n\n"
                  f"If nothing new or noteworthy happened since the previous result, reply with exactly {NO_CHANGE}.)")
        conv["messages"].append({"role": "user", "content": prompt, "display": f"⏰ Scheduled run: {task['name']}"})
        final, outcome = "", "done"
        for ev in agent.run(settings, conv["messages"], conv_id=conv["id"], stream=False):
            if ev["type"] == "approval":
                outcome = "approval"
                break
            if ev["type"] in ("final", "error", "rate_limit"):
                final, outcome = ev["text"], "error" if ev["type"] == "rate_limit" else ev["type"]

        task = next((t for t in list_tasks() if t["id"] == task["id"]), task)
        task["last_run"] = store.now()
        if outcome == "approval":
            store.save_conversation(conv)
            store.notify(f"{task['name']} needs your approval", "Open the conversation to approve or decline.",
                         conv["id"], "approval")
        elif outcome == "error":
            store.save_conversation(conv)
            store.notify(f"{task['name']} failed", final, conv["id"], "error")
        elif NO_CHANGE in final.strip()[:40]:
            outcome = "no change"
        else:
            task["last_result"] = final[:3000]
            store.save_conversation(conv)
            store.notify(task["name"], final, conv["id"], "update")
        save_task(task)
        store.log("task", task["name"], final[:300], outcome, conv["id"])
        return outcome
    finally:
        _running.discard(task["id"])


def run_task_async(task: dict) -> None:
    threading.Thread(target=run_task, args=(task,), daemon=True).start()


def _loop() -> None:
    while True:
        try:
            due = list_tasks()
        except Exception:  # database not reachable yet — try again shortly
            due = []
        for t in due:
            if t.get("enabled") and next_run(t) <= dt.datetime.now().astimezone() and t["id"] not in _running:
                try:
                    run_task(t)
                except Exception as e:  # keep the scheduler alive; retry at the next interval
                    store.log("task", t["name"], str(e), "error")
                    save_task({**t, "last_run": store.now()})
        time.sleep(30)


def start() -> threading.Thread:
    th = threading.Thread(target=_loop, name="harness-scheduler", daemon=True)
    th.start()
    return th
