"""Chat lifecycle: archive, restore and delete — one place for every button that does it.

Delete removes the chat everywhere: its background run is stopped, the chat, its messages and Inbox notes are
deleted, the browser screenshots it took are removed, and its OpenClaw session is deleted too.
Archive hides the chat in the harness and archives its OpenClaw session; restore (or sending a message to an
archived chat) brings both back. A chat that is still working in the background keeps its OpenClaw session
active until it finishes (OpenClaw refuses turns in an archived session).

OpenClaw calls run in a background thread and are best effort: if the gateway isn't running, the harness side
still happens and the outcome is written to the Activity log.
"""
from __future__ import annotations

import threading
from pathlib import Path

from . import openclaw, runner, store, web
from .config import load_settings


def _openclaw(action: str, ids: list[str], fn) -> None:
    settings = load_settings()
    if settings["backend"] != "openclaw" or not ids:
        return

    def work():
        for cid in ids:
            try:
                outcome = fn(settings, cid)
                store.log("chat", f"OpenClaw session {action}", outcome, "done", None if action == "delete" else cid)
            except Exception as e:  # gateway down or refused: the harness side is already done
                store.log("chat", f"OpenClaw session {action}", f"{cid}: {e}"[:300], "error")

    threading.Thread(target=work, name=f"openclaw-session-{action}", daemon=True).start()


def _screenshots(ids: list[str]) -> list[Path]:
    """Browser screenshots referenced by these chats (only files inside the harness screenshot folder)."""
    shots = []
    for cid in ids:
        conv = store.load_conversation(cid) or {}
        for m in conv.get("messages", []):
            p = Path(m["screenshot"]) if m.get("screenshot") else None
            if p and p.parent.resolve() == web.SHOT_DIR.resolve():
                shots.append(p)
    return shots


def delete(ids: list[str]) -> int:
    ids = list(ids)
    if not ids:
        return 0
    for cid in ids:
        runner.stop(cid)
    shots = _screenshots(ids)
    n = store.delete_sessions(ids)
    for p in shots:
        p.unlink(missing_ok=True)
    for cid in ids:
        web.WINDOW_STATE.pop(cid, None)
    _openclaw("delete", ids, openclaw.delete_session)
    return n


def set_archived(ids: list[str], archived: bool) -> int:
    ids = list(ids)
    n = store.set_archived(ids, archived)
    if archived:  # a chat still working keeps its OpenClaw session active until it finishes
        ids = [cid for cid in ids if not (runner.get(cid) and runner.get(cid).active)]
    _openclaw("archive" if archived else "restore", ids,
              lambda s, cid: openclaw.set_session_archived(s, cid, archived))
    return n
