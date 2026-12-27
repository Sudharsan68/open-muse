"""OpenClaw Harness — a Muse-style personal agent with a Claude-style UI.

Run:  streamlit run app.py
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import threading
import time

import pandas as pd
import requests
import streamlit as st

import subprocess
from pathlib import Path

from core import agent, chats, db, knowledge, openclaw, runner, scheduler, store, trackers, web, workspace
from core.config import (DEFAULT_JOB_RULES, PROFILE_FIELDS, PROVIDER_HINTS, PROVIDER_PRESETS, active_model, load_settings, new_id,
                         save_settings)
from core.connectors import REGISTRY

st.set_page_config(page_title="Harness", page_icon="✨", layout="wide", initial_sidebar_state="expanded")


@st.cache_resource
def _start_scheduler():
    return scheduler.start()


HERE = Path(__file__).resolve().parent


def start_local_db() -> str:
    r = subprocess.run(["docker", "compose", "up", "-d"], cwd=HERE, capture_output=True, text=True, timeout=180)
    db.reset()
    return (r.stdout + r.stderr).strip()


try:
    db.pool()
except Exception as e:  # no database yet → explain and offer to start the local one
    st.markdown("## The database isn't running")
    st.write("Chats, spaces, trackers and documents are stored in PostgreSQL. "
             "Start the local database (Docker Desktop must be running), or set another URL in "
             "`data/settings.json` → `database_url`.")
    st.code(str(e)[:400])
    if st.button("Start local database", type="primary", icon=":material/database:"):
        with st.spinner("docker compose up -d …"):
            st.code(start_local_db() or "started")
        st.rerun()
    st.stop()

_start_scheduler()


@st.cache_resource
def _start_openclaw() -> str:
    """Once per app start: write the settings into OpenClaw's config and start its gateway if it isn't running."""
    s = load_settings()
    if s["backend"] != "openclaw":
        return ""
    try:
        openclaw.apply(s)
        save_settings(s)  # keeps a newly generated gateway token
        ok, _ = openclaw.status(s)
        if not ok and s["openclaw"].get("auto_start", True) and openclaw.cli():
            return openclaw.start(s)
    except Exception as e:
        return f"error: {e}"
    return ""


_start_openclaw()

ss = st.session_state
ss.setdefault("settings", load_settings())
ss.setdefault("page", "chat")
if "conv" not in ss:  # restore the session named in the URL (?s=<id>) after a reload
    ss.conv = (store.load_conversation(st.query_params["s"]) if "s" in st.query_params else None) \
        or store.new_conversation()
S = ss.settings


def persist():
    if S["backend"] == "openclaw":  # models, keys and the fast model reach OpenClaw on every save
        try:
            openclaw.apply(S)
        except Exception as e:
            st.toast(f"OpenClaw config not updated: {e}", icon=":material/warning:")
    save_settings(S)


# ============================================================================ theme
from streamlit import config as _stconfig

PALETTES = {
    "light": dict(bg="#FAF9F5", side="#F4F2EC", line="#E8E5DA", ink="#1F1E1D", muted="#73726C", clay="#D97757",
                  bubble="#F0EEE6", card="#FFFFFF", hover="#EAE7DE", active="#E4E0D5", primary="#C96442",
                  second="#F0EEE6", shadow="rgba(30,25,10,.06)"),
    "dark": dict(bg="#262624", side="#1F1E1D", line="#3A3935", ink="#F2F0E8", muted="#A19F97", clay="#D97757",
                 bubble="#141413", card="#30302E", hover="#2C2B28", active="#34332F", primary="#D97757",
                 second="#30302E", shadow="rgba(0,0,0,.35)"),
}
THEME = S.get("theme", "light") if S.get("theme") in PALETTES else "light"
P = PALETTES[THEME]


def _apply_streamlit_theme() -> bool:
    """Set Streamlit's own theme so widgets match. Returns True if it changed."""
    wanted = {"theme.base": THEME, "theme.primaryColor": P["primary"], "theme.backgroundColor": P["bg"],
              "theme.secondaryBackgroundColor": P["second"], "theme.textColor": P["ink"]}
    changed = False
    for k, v in wanted.items():
        if _stconfig.get_option(k) != v:
            _stconfig.set_option(k, v)
            changed = True
    return changed


if _apply_streamlit_theme():
    st.rerun()  # the new theme is sent to the browser at the start of the next run


def toggle_theme():
    S["theme"] = "dark" if THEME == "light" else "light"
    save_settings(S)


st.markdown(f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Source+Serif+4:opsz,wght@8..60,300;8..60,400;8..60,500&display=swap');
.stApp {{ background: {P['bg']}; color: {P['ink']}; }}
header[data-testid="stHeader"] {{ background: transparent; }}
[data-testid="stMainMenu"], [data-testid="stAppDeployButton"], [data-testid="stStatusWidget"], footer {{ display: none !important; }}
/* keep the page steady while a reply is being generated (no fading of the previous screen) */
[data-stale="true"] {{ opacity: 1 !important; transition: none !important; }}
.block-container {{ max-width: 50rem; padding-top: 2.2rem; padding-bottom: 7rem; }}
h1, h2, h3, .serif {{ font-family: 'Source Serif 4', Georgia, serif !important; font-weight: 400 !important; color: {P['ink']}; letter-spacing: -.01em; }}
[data-testid="stSidebar"] {{ background: {P['side']}; border-right: 1px solid {P['line']}; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"] {{ justify-content: flex-start !important; text-align: left; padding: .32rem .6rem; border-radius: 8px; color: {P['ink']}; min-height: 0; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"] > div {{ justify-content: flex-start !important; width: 100%; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"]:hover {{ background: {P['hover']}; color: {P['ink']}; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"] p {{ text-align: left; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-size: .92rem; }}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {{ gap: .1rem; }}
[data-testid="stExpandSidebarButton"], [data-testid="stSidebarCollapseButton"] {{ visibility: visible !important; opacity: 1 !important; }}
.brand {{ font-family: 'Source Serif 4', Georgia, serif; font-size: 1.35rem; padding: .2rem .6rem 1rem; color: {P['ink']}; }}
.side-label {{ font-size: .75rem; color: {P['muted']}; padding: 1.1rem .6rem .1rem; line-height: 1.2; margin-bottom: .9rem; }}
.greeting {{ font-family: 'Source Serif 4', Georgia, serif; font-weight: 300; font-size: 2.6rem; text-align: center; margin: 16vh 0 1.6rem; color: {P['ink']}; }}
.greeting .spark, .thinking .spark {{ color: {P['clay']}; }}
.sub {{ text-align:center; color: {P['muted']}; margin-top: -1rem; margin-bottom: 1.4rem; }}
.user-row {{ display: flex; justify-content: flex-end; margin: 1.2rem 0 .6rem; }}
.user-bubble {{ background: {P['bubble']}; color: {P['ink']}; border-radius: 16px; padding: .65rem 1rem; max-width: 85%; white-space: pre-wrap; line-height: 1.55; }}
.chip {{ display: inline-block; background: {P['card']}; border: 1px solid {P['line']}; border-radius: 8px; padding: .2rem .55rem; margin: 0 .3rem .3rem 0; font-size: .8rem; color: {P['muted']}; }}
.tool-line {{ color: {P['muted']}; font-size: .85rem; border-left: 2px solid {P['line']}; padding: .1rem .7rem; margin: .35rem 0; }}
.thinking {{ color: {P['muted']}; font-size: .95rem; padding: .3rem 0; }}
[class*="st-key-watchpanel"] {{ position: fixed; right: 22px; bottom: 96px; width: 440px; z-index: 999990;
  background: {P['card']}; border: 1px solid {P['line']}; border-radius: 14px; padding: 10px 12px 6px;
  box-shadow: 0 12px 40px rgba(0,0,0,.28); gap: .45rem; }}
.st-key-watchpanel_big {{ width: min(62vw, 980px) !important; }}
[class*="st-key-watchpanel"] img {{ border-radius: 8px; border: 1px solid {P['line']}; }}
[class*="st-key-watchpanel"] [data-testid="stImage"], [class*="st-key-watchpanel"] [data-testid="stImageContainer"] {{ margin-top: 8px; }}
.wp-head {{ font-size: .85rem; line-height: 1.5; padding: 2px 2px 4px; color: {P['muted']}; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
[class*="st-key-watchpanel"] [data-testid="stMarkdownContainer"] p {{ margin: 0; }}
.livedot {{ display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #e5484d; margin-right: 6px;
  animation: pulse 1.4s ease-in-out infinite; }}
@keyframes pulse {{ 0%, 100% {{ opacity: 1; }} 50% {{ opacity: .3; }} }}
.plan {{ border: 1px solid {P['line']}; border-radius: 12px; padding: .7rem .9rem; margin: .4rem 0 .8rem; }}
.plan .phead {{ font-weight: 600; font-size: .9rem; margin-bottom: .35rem; }}
.plan .pstep {{ font-size: .92rem; padding: .12rem 0; color: {P['muted']}; }}
.plan .pstep span {{ display: inline-block; width: 1.3rem; }}
.plan .pstep.done {{ color: {P['ink']}; }} .plan .pstep.done span {{ color: #3f9d5b; }}
.plan .pstep.doing {{ color: {P['ink']}; font-weight: 600; }} .plan .pstep.doing span {{ color: {P['clay']}; }}
.plan .pstep.skipped {{ text-decoration: line-through; }} .plan .pstep.blocked span {{ color: #c0392b; }}
.thinking .spark {{ display: inline-block; animation: spin 2.4s linear infinite; margin-right: .4rem; }}
@keyframes spin {{ from {{ transform: rotate(0deg); }} to {{ transform: rotate(360deg); }} }}
.conv-title {{ font-family: 'Source Serif 4', Georgia, serif; font-size: 1.15rem; color: {P['ink']}; padding-top: .35rem; }}
[data-testid="stChatInput"] {{ border-radius: 20px !important; border: 1px solid {P['line']} !important; background: {P['card']} !important; box-shadow: 0 2px 10px {P['shadow']}; }}
[data-testid="stChatInput"] textarea {{ color: {P['ink']} !important; }}
[data-testid="stBottom"] > div, [data-testid="stBottomBlockContainer"] {{ background: {P['bg']}; }}
[data-testid="stBottomBlockContainer"] {{ max-width: 50rem; }}
.st-key-approval {{ background: {P['card']}; border: 1px solid {P['clay']}66; border-radius: 14px; padding: 1rem 1.1rem; }}
.st-key-hero_box {{ max-width: 42rem; margin: 0 auto; }}
.st-key-chips button {{ border-radius: 10px; border: 1px solid {P['line']}; background: {P['card']}; color: {P['muted']}; font-size: .85rem; }}
[data-testid="stExpander"] details {{ border: 1px solid {P['line']}; border-radius: 10px; background: {P['card']}; }}
.card-muted {{ color: {P['muted']}; font-size: .85rem; }}
[class*="st-key-bcard"] {{ background: {P['card']}; border: 1px solid {P['line']}; border-radius: 20px; padding: 1rem 1.1rem .9rem; margin: .5rem 0 .8rem; }}
[class*="st-key-bcard"] img {{ border-radius: 12px; border: 1px solid {P['line']}; }}
.bhead {{ display: flex; align-items: center; gap: .8rem; }}
.bicon {{ width: 2.6rem; height: 2.6rem; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 1.15rem; flex: none; }}
.bicon.done {{ background: #1f3d2a; color: #5fd38a; }} .bicon.live {{ background: {P['clay']}33; color: {P['clay']}; }}
.bicon.wait {{ background: #4a3a1a; color: #f0b54a; }}
.bicon.live span {{ display: inline-block; animation: spin 2.4s linear infinite; }}
.btitle {{ font-weight: 600; color: {P['ink']}; line-height: 1.2; }}
.bsub {{ color: {P['muted']}; font-size: .88rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 36rem; }}
.bstep {{ color: {P['muted']}; font-size: .85rem; padding: .15rem 0; }}
</style>
""", unsafe_allow_html=True)


# ============================================================================ nav helpers
def go(page: str):
    ss.page = page


def new_chat(space_id: str | None = None):
    ss.conv = store.new_conversation(space_id=space_id)
    ss.page = "chat"
    st.query_params.clear()


def open_conv(cid: str):
    c = store.load_conversation(cid)
    if c:
        ss.conv = c
        ss.page = "chat"
        st.query_params["s"] = cid


def set_flag(cid: str, **fields):
    store.update_session(cid, **fields)
    if ss.conv["id"] == cid:
        ss.conv.update(fields)


def identity_name() -> str:
    for line in workspace.read_file("IDENTITY.md").splitlines():
        if line.lower().startswith("- name:"):
            return line.split(":", 1)[1].strip()
    return "Assistant"


NAV = [
    ("chats", "Chats", ":material/forum:"),
    ("spaces", "Spaces", ":material/folder_open:"),
    ("knowledge", "Knowledge", ":material/description:"),
    ("trackers", "Trackers", ":material/monitoring:"),
    ("tasks", "Tasks", ":material/schedule:"),
    ("inbox", "Inbox", ":material/notifications:"),
    ("activity", "Activity", ":material/history:"),
    ("customize", "Memory & skills", ":material/psychology:"),
    ("connectors", "Connectors", ":material/hub:"),
    ("settings", "Settings", ":material/settings:"),
]

with st.sidebar:
    st.markdown(f'<div class="brand">✻ {html.escape(identity_name())}</div>', unsafe_allow_html=True)
    st.button("New chat", icon=":material/add_circle:", on_click=new_chat, type="tertiary", width="stretch")
    unread = store.unread_count()
    for key, label, icon in NAV:
        if key == "inbox" and unread:
            label = f"Inbox · {unread}"
        st.button(label, icon=icon, key=f"nav_{key}", on_click=go, args=(key,), type="tertiary", width="stretch")
    recent = store.list_conversations(limit=40)
    busy = {r.conv["id"]: r.status for r in [runner.get(c["id"]) for c in recent] if r}
    mark = lambda c: {"running": "✻ ", "waiting": "⏸ ", "approval": "✋ "}.get(busy.get(c["id"]), "") + (c["title"] or "Untitled")  # noqa: E731
    live = runner.active()
    if live:
        st.markdown(f'<div class="side-label">Working now · {len(live)}</div>', unsafe_allow_html=True)
        for r in live:
            st.button(("⏸ " if r.status == "waiting" else "✻ ") + (r.conv.get("title") or "Task"), key=f"run_{r.conv['id']}", on_click=open_conv,
                      args=(r.conv["id"],), type="tertiary", width="stretch")
    starred = [c for c in recent if c.get("pinned")]
    if starred:
        st.markdown('<div class="side-label">Starred</div>', unsafe_allow_html=True)
        for c in starred:
            st.button(mark(c), key=f"c_{c['id']}", on_click=open_conv, args=(c["id"],),
                      type="tertiary", width="stretch")
    st.markdown('<div class="side-label">Recents</div>', unsafe_allow_html=True)
    for c in [c for c in recent if not c.get("pinned")][:30]:
        st.button(mark(c), key=f"c_{c['id']}", on_click=open_conv, args=(c["id"],),
                  type="tertiary", width="stretch")
    # highlight current page / conversation
    active_key = f"c_{ss.conv['id']}" if ss.page == "chat" else f"nav_{ss.page}"
    st.markdown(f"<style>.st-key-{active_key} button {{ background:{P['active']} !important; }}</style>",
                unsafe_allow_html=True)
    st.markdown('<div class="side-label">&nbsp;</div>', unsafe_allow_html=True)
    st.button("Dark mode" if THEME == "light" else "Light mode", key="theme_toggle", on_click=toggle_theme,
              icon=":material/dark_mode:" if THEME == "light" else ":material/light_mode:", type="tertiary",
              width="stretch")
    if S["backend"] == "openclaw":
        st.caption(f"🦞 OpenClaw · {S['openclaw']['gateway_url']}")
    else:
        m = active_model(S)
        st.caption(f"Model · {m['model']}" if m else "No model yet — add one in Settings")


# ============================================================================ chat
SUGGESTIONS = [
    ("Tailor my resume", "Help me tailor my resume for a job. Ask me for the posting."),
    ("Track an expense", "I want to track my expenses. Ask me what I spent and log it in an 'expenses' tracker."),
    ("Plan my week", "Look at my calendar and tasks and help me plan this week."),
    ("Watch a price", "Help me set up a background task that watches a product's price and alerts me when it drops."),
]


def greeting() -> str:
    h = dt.datetime.now().hour
    return "Good morning" if h < 12 else "Good afternoon" if h < 18 else "Good evening"


BROWSER_TOOLS = {"browser_open", "browser_click", "browser_type", "browser_scroll", "browser_back", "browser_read",
                 "browser_fill", "browser_select", "browser_upload", "browser_handoff"}


def _short_url(u: str) -> str:
    u = re.sub(r"^https?://(www\.)?", "", u or "")
    return u[:48] + ("…" if len(u) > 48 else "")


def step_label(name: str, args: dict, prev_text: str = "") -> str:
    """Human words for one browser step, e.g. 'Click “Easy Apply”'."""
    if name == "job_search":
        return f"Search {args.get('query', 'jobs')}" + (f" in {args['location']}" if args.get("location") else "")
    if name == "browser_open":
        return f"Open {_short_url(args.get('url', ''))}"
    if name in ("browser_click", "browser_type"):
        m = re.search(rf"^\[{args.get('ref')}\] \S+ ?(.*?)(?: → .*)?$", prev_text or "", re.M)
        target = f"“{m.group(1)[:40]}”" if m and m.group(1) else f"#{args.get('ref')}"
        if name == "browser_click":
            return f"Click {target}"
        return f"Type “{str(args.get('text', ''))[:30]}” into {target}"
    return {"browser_scroll": f"Scroll {args.get('direction', 'down')}", "browser_back": "Go back",
            "browser_read": "Read page",
            "browser_fill": f"Fill {len(args.get('fields') or [])} form field(s)",
            "browser_select": f"Choose “{str(args.get('option', ''))[:30]}”",
            "browser_upload": f"Attach {args.get('document') or 'resume'}",
            "browser_handoff": f"Your turn: {args.get('reason') or 'log in'}"}.get(name, name)


def last_page(msgs: list) -> str:
    """The newest browser snapshot in the chat (to name the element a pending click points at)."""
    return next((m["content"] for m in reversed(msgs) if m["role"] == "tool" and "## Interactive elements" in m["content"]), "")


def is_browser_step(name: str, res: dict | None) -> bool:
    return name in BROWSER_TOOLS or bool(res and res.get("screenshot"))


CONTROL = web.WINDOW_STATE  # chat id → opening | open | error: … (survives reruns; written by a helper thread)


def take_control(cid: str, url: str = ""):
    """Open the agent's browser as a real window on this computer (log in, solve a captcha, take over)."""
    S["agent"]["browser_visible"] = True
    persist()
    CONTROL[cid] = "opening"

    def work():
        try:
            web.show_window(cid, url)
            CONTROL[cid] = "open"
        except Exception as e:
            CONTROL[cid] = f"error: {e}"

    threading.Thread(target=work, daemon=True).start()


def last_shot(msgs: list) -> tuple[str, str]:
    for m in reversed(msgs):
        if m.get("role") == "tool" and m.get("screenshot") and Path(m["screenshot"]).exists():
            return m["screenshot"], m.get("url", "")
    return "", ""


@st.fragment(run_every=1.0)
def watch_panel(cid: str):
    """Picture-in-picture live view of the agent's browser tab, refreshed every second."""
    if ss.get("watch") != cid:
        return
    big = ss.get("watch_big", False)
    with st.container(key="watchpanel_big" if big else "watchpanel"):
        frame = web.peek(cid)
        if frame:
            ss[f"frame_{cid}"] = frame
        frame = frame or ss.get(f"frame_{cid}")
        run = runner.get(cid)
        live = bool(run and run.active)
        if frame:
            dot = '<span class="livedot"></span>Live' if live else "Agent's browser · idle"
            st.markdown(f'<div class="wp-head">{dot} · {html.escape(_short_url(frame["url"]))}</div>',
                        unsafe_allow_html=True)
            st.image(frame["jpeg"], width="stretch")
        else:
            shot, url = last_shot((run.conv if run else ss.conv)["messages"])
            st.markdown('<div class="wp-head">Last snapshot · the browser isn\'t open right now</div>',
                        unsafe_allow_html=True)
            if shot:
                st.image(shot, width="stretch")
            else:
                st.caption("Nothing to show yet — the view appears once the agent opens a page.")
        state = CONTROL.get(cid, "")
        if state == "opening":
            st.caption("✻ Opening the browser window on your screen…")
        elif state == "open":
            st.caption("The browser window is open on your screen (check the taskbar). Log in or take over there, "
                       "then tell the agent “done”.")
        elif state.startswith("error"):
            st.caption(f"Couldn't open the window — {state[7:][:200]}")
        c1, c2, c3 = st.columns([1.5, 1, 1])
        if c1.button("Take control", icon=":material/open_in_new:", key=f"wp_ctl_{cid}", width="stretch",
                     help="Open this page in a real window on your screen — to log in or click yourself"):
            take_control(cid, (frame or {}).get("url", ""))
        if c2.button("Smaller" if big else "Bigger", key=f"wp_size_{cid}", width="stretch",
                     icon=":material/close_fullscreen:" if big else ":material/open_in_full:"):
            ss.watch_big = not big
        if c3.button("Close", key=f"wp_close_{cid}", icon=":material/close:", width="stretch"):
            ss.watch = None
            st.rerun()


def browser_card(steps: list, state: str, key: str):
    """steps: [(name, args, res|None, label)]; state: live | done | wait."""
    last_label = steps[-1][3]
    shot = next((r["screenshot"] for _, _, r, _ in reversed(steps) if r and r.get("screenshot")), None)
    url = next((r["url"] for _, _, r, _ in reversed(steps) if r and r.get("url")), "")
    icon = {"live": "<span>✻</span>", "done": "✓", "wait": "✋"}[state]
    status = {"live": "Working", "done": "Completed", "wait": "Needs approval"}[state]
    with st.container(key=f"bcard_{key}"):
        st.markdown(f'<div class="bhead"><div class="bicon {state}">{icon}</div><div>'
                    f'<div class="btitle">Browser</div><div class="bsub">{status} · {html.escape(last_label)}</div>'
                    f'</div></div>', unsafe_allow_html=True)
        if shot and Path(shot).exists():
            st.image(shot, width="stretch")
        if state == "live":
            if st.button("Watch live", icon=":material/visibility:", key=f"tk_{key}",
                         help="Watch the agent's browser right here, live"):
                ss.watch = ss.conv["id"]
                st.rerun()
            return
        c1, c2 = st.columns(2)
        if url:
            c1.link_button("Open page", url, icon=":material/open_in_new:", width="stretch")
        if c2.button("Watch live", icon=":material/visibility:", key=f"tk_{key}", width="stretch",
                     help="Watch the agent's browser right here, live"):
            ss.watch = ss.conv["id"]
            st.rerun()
        if len(steps) > 1:
            with st.expander(f"{len(steps)} steps"):
                for i, (_, _, r, label) in enumerate(steps, 1):
                    st.markdown(f'<div class="bstep">{i}. {html.escape(label)}'
                                f'{" — " + html.escape(_short_url(r.get("url", ""))) if r and r.get("url") else ""}'
                                f'</div>', unsafe_allow_html=True)


PLAN_ICON = {"done": "✓", "doing": "●", "todo": "○", "skipped": "–", "blocked": "!"}


def plan_card(steps: list, live: bool):
    done = sum(1 for x in steps if x.get("status") == "done")
    rows = "".join(f'<div class="pstep {html.escape(x.get("status", "todo"))}"><span>{PLAN_ICON.get(x.get("status"), "○")}'
                   f'</span>{html.escape(str(x.get("text", "")))}</div>' for x in steps)
    st.markdown(f'<div class="plan"><div class="phead">{"✻ " if live else ""}Plan · {done}/{len(steps)} done</div>'
                f'{rows}</div>', unsafe_allow_html=True)


def render_messages(conv: dict, msgs: list | None = None, running: bool = False):
    msgs = conv["messages"] if msgs is None else msgs
    results = {m.get("tool_call_id"): m for m in msgs if m["role"] == "tool"}
    steps, prev_text, n = [], "", 0
    # one checklist per turn: drawn where the first plan appears, showing the latest version of it
    latest_plan, turn, first_plan = {}, 0, {}
    msgs = [m for m in msgs if not m.get("nudge")]  # the harness's own "call the tool" nudges
    for m in msgs:
        if m["role"] == "user":
            turn += 1
        for call in m.get("tool_calls") or []:
            if call["function"]["name"] == "update_plan":
                latest_plan[turn] = agent._args(call).get("steps") or []
                first_plan.setdefault(turn, call["id"])
    turn = 0

    def flush(last=False):
        nonlocal steps, n
        if steps:
            waiting = steps[-1][2] is None
            state = ("live" if running and last else "wait") if waiting else "done"
            browser_card(steps, state, f"{conv['id']}_{n}")
            n += 1
            steps = []

    for m in msgs:
        if m["role"] == "user":
            flush()
            turn += 1
            chips = "".join(f'<span class="chip">📎 {html.escape(a)}</span>' for a in m.get("attachments", []))
            text = html.escape(m.get("display", m["content"]))
            st.markdown(f'<div class="user-row"><div class="user-bubble">{chips}{"<br>" if chips and text else ""}'
                        f'{text}</div></div>', unsafe_allow_html=True)
        elif m["role"] == "assistant":
            if m.get("content"):
                flush()
                st.markdown(m["content"])
            for call in m.get("tool_calls") or []:
                name, args = call["function"]["name"], agent._args(call)
                res = results.get(call["id"])
                if name == "update_plan":
                    if first_plan.get(turn) == call["id"]:
                        flush()
                        plan_card(latest_plan.get(turn, []), running and turn == max(latest_plan, default=0))
                    continue
                if is_browser_step(name, res):
                    steps.append((name, args, res, step_label(name, args, prev_text)))
                    if res and "## Interactive elements" in res["content"]:
                        prev_text = res["content"]
                    continue
                flush()
                status = "" if res else " · waiting"
                if res and res["content"].startswith(("The user declined", "This action needs")):
                    status = " · declined"
                if not res and running:
                    status = " · running"
                with st.expander(f"⚙️ {name}{status}"):
                    st.code(call["function"].get("arguments") or "{}", language="json")
                    if res:
                        st.text(res["content"][:4000])
    flush(last=True)


def approval_card(conv: dict, pending: dict):
    with st.container(key="approval"):
        st.markdown(f"**Allow {pending['name'].replace('_', ' ')}?**  \n"
                    f"<span class='card-muted'>{html.escape(identity_name())} wants to take this action. "
                    f"Nothing happens until you approve.</span>", unsafe_allow_html=True)
        if pending["name"] in BROWSER_TOOLS and "ref" in pending["args"]:
            key = f"preview_{pending['id']}"
            if key not in ss:
                try:
                    ss[key] = web.preview(S["agent"].get("browser_visible", False), pending["args"]["ref"],
                                          tab=conv["id"])
                except Exception:
                    ss[key] = None
            prev = last_page(conv["messages"])
            st.markdown(f"**{html.escape(step_label(pending['name'], pending['args'], prev))}** — outlined below")
            if ss[key]:
                st.image(ss[key], width="stretch")
        else:
            st.code(json.dumps(pending["args"], indent=2), language="json")
        c1, c2, c3, _ = st.columns([1.1, 1.4, 1, 2])
        if c1.button("Allow once", type="primary", key="ap_yes"):
            ss.decision = (pending["id"], pending["name"], True, False)
            st.rerun()
        if c2.button(f"Always allow", key="ap_always"):
            ss.decision = (pending["id"], pending["name"], True, True)
            st.rerun()
        if c3.button("Decline", key="ap_no"):
            ss.decision = (pending["id"], pending["name"], False, False)
            st.rerun()


def _elapsed(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}m {sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def paused_card(r):
    """A run waiting for the model's rate limit to reset — it resumes by itself."""
    at = dt.datetime.fromtimestamp(r.until or time.time())
    left = max(0, int((r.until or 0) - time.time()))
    day = "" if at.date() == dt.date.today() else f" {at:%a %d %b}"
    with st.container(key="paused", border=True):
        st.markdown(f"**⏸ Paused — model limit reached**  \n"
                    f"<span class='card-muted'>I'll continue automatically at **{at:%H:%M}{day}** "
                    f"(in {_elapsed(left) if left < 3600 else f'{left // 3600}h {left % 3600 // 60:02d}m'}). "
                    "Your progress is saved — you can close this page.</span>", unsafe_allow_html=True)
        with st.expander("Details"):
            st.caption(r.limit_text[:1200])
        c1, c2, c3, _ = st.columns([1.3, 1.3, 1, 1.4])
        if c1.button("Resume now", icon=":material/play_arrow:", key=f"rs_{r.conv['id']}", width="stretch",
                     help="Try again now — e.g. after adding another model or credits"):
            r.resume_now()
        if c2.button("Add a model", icon=":material/add:", key=f"am_{r.conv['id']}", width="stretch"):
            go("settings")
            st.rerun()
        if c3.button("Stop", icon=":material/stop_circle:", key=f"sp_{r.conv['id']}", width="stretch"):
            r.stop()


@st.fragment(run_every=1.0)
def live_view(cid: str):
    """Watch a background run: redraws every second from the run's own copy of the chat."""
    r = runner.get(cid)
    if not r or not r.active:
        st.rerun()  # finished (or stopped) → redraw the whole page once
    render_messages(r.conv, list(r.conv["messages"]), running=True)
    if r.status == "waiting":
        paused_card(r)
        return
    if r.buf:
        st.markdown(r.buf + " ▌")
    else:
        note = html.escape(r.note) if r.note else "Working…"
        st.markdown(f'<div class="thinking"><span class="spark">✻</span>{note}</div>', unsafe_allow_html=True)
    c1, c2 = st.columns([6, 1], vertical_alignment="center")
    c1.caption(f"Running in the background · {r.steps} steps · {_elapsed(time.time() - r.started)} — you can "
               "leave this page; the Inbox tells you when it's done or needs you.")
    if c2.button("Stop", icon=":material/stop_circle:", key=f"stop_{cid}", width="stretch"):
        runner.stop(cid)


def submit(conv: dict, value) -> None:
    if isinstance(value, str):
        text, files, audio = value, [], None
    else:
        text, files, audio = value.text or "", value.get("files", []) or [], value.get("audio")
    if audio is not None:
        try:
            text = (text + " " + agent.transcribe(S, audio.getvalue(), audio.name or "voice.wav")).strip()
        except Exception as e:
            st.error(f"Voice: {e}")
            return
    content, names = text, []
    for f in files:
        data = f.getvalue()
        try:
            knowledge.add_document(f.name, data, source="chat attachment")
            extracted = knowledge.extract_text(f.name, data)
        except Exception as e:
            st.error(f"{f.name}: {e}")
            continue
        names.append(f.name)
        body = extracted[:20000] + ("\n…[truncated — use read_document for the rest]" if len(extracted) > 20000 else "")
        content += f"\n\n<attachment name=\"{f.name}\">\n{body}\n</attachment>"
    if not content.strip():
        return
    conv["messages"].append({"role": "user", "content": content, "display": text, "attachments": names})
    if conv["title"] == "New chat":
        conv["title"] = (text or (names[0] if names else "New chat"))[:48]
    store.save_conversation(conv)
    if conv.get("archived"):  # sending a message restores an archived chat
        chats.set_archived([conv["id"]], False)
        conv["archived"] = False
    st.query_params["s"] = conv["id"]
    runner.start(conv)
    st.rerun()


CHAT_KW = dict(accept_file="multiple", file_type=knowledge.SUPPORTED, accept_audio=True)


def page_chat():
    run = runner.get(ss.conv["id"])
    if run:  # share one session dict with its background run
        ss.conv = run.conv
    conv = ss.conv
    running = bool(run and run.active)
    # keep the address bar pointing at this session so reloads and bookmarks reopen it
    if conv["messages"] and st.query_params.get("s") != conv["id"]:
        st.query_params["s"] = conv["id"]
    space = store.get_space(conv.get("space_id"))

    if not conv["messages"]:
        name = S.get("user_name") or ""
        st.markdown(f'<div class="greeting"><span class="spark">✻</span> {greeting()}'
                    f'{", " + html.escape(name) if name else ""}</div>', unsafe_allow_html=True)
        if space:
            st.markdown(f'<div class="sub">in {space.get("emoji", "📁")} {html.escape(space["name"])}</div>',
                        unsafe_allow_html=True)
        with st.container(key="hero_box"):
            val = st.chat_input("How can I help you today?", key="hero", **CHAT_KW)
            with st.container(key="chips", horizontal=True):
                for label, text in SUGGESTIONS:
                    if st.button(label, key=f"sg_{label}"):
                        submit(conv, text)
        if val:
            submit(conv, val)
        return

    # header
    h1, h2 = st.columns([10, 1])
    badge = f"{space.get('emoji', '📁')} {html.escape(space['name'])} / " if space else ""
    h1.markdown(f'<div class="conv-title">{badge}{html.escape(conv["title"])}</div>', unsafe_allow_html=True)
    with h2.popover("", icon=":material/more_horiz:"):
        if conv.get("archived"):
            st.caption("This chat is archived. Sending a message restores it.")
        star = "Unstar" if conv.get("pinned") else "Star"
        if st.button(star, icon=":material/star:", width="stretch"):
            set_flag(conv["id"], pinned=not conv.get("pinned"))
            st.rerun()
        if st.button("Unarchive" if conv.get("archived") else "Archive", icon=":material/archive:", width="stretch"):
            archiving = not conv.get("archived")
            chats.set_archived([conv["id"]], archiving)
            conv["archived"] = archiving
            if archiving:
                new_chat()
                st.toast("Chat archived — find it in Chats → Archived", icon=":material/archive:")
            st.rerun()
        slug = "".join(ch if ch.isalnum() else "-" for ch in conv["title"])[:40] or "chat"
        st.download_button("Export Markdown", store.export_markdown(conv["id"]), f"{slug}.md",
                           icon=":material/download:", width="stretch")
        st.download_button("Export JSON", store.export_json(conv["id"]), f"{slug}.json",
                           icon=":material/data_object:", width="stretch")
        st.divider()
        new_title = st.text_input("Rename", conv["title"])
        spaces = store.list_spaces()
        opts = [None] + [s["id"] for s in spaces]
        sid = st.selectbox("Space", opts, index=opts.index(conv.get("space_id")) if conv.get("space_id") in opts else 0,
                           format_func=lambda x: "No space" if x is None else next(s["name"] for s in spaces if s["id"] == x))
        if st.button("Save", width="stretch"):
            conv["title"], conv["space_id"] = new_title, sid
            store.save_conversation(conv)
            st.rerun()
        if ss.get("confirm_delete_chat") == conv["id"]:
            st.warning("Delete this chat permanently? Its messages, screenshots and OpenClaw session go too.")
            y, n = st.columns(2)
            if y.button("Delete", type="primary", key="del_yes", width="stretch"):
                ss.pop("confirm_delete_chat", None)
                chats.delete([conv["id"]])
                new_chat()
                st.toast("Chat deleted", icon=":material/delete:")
                st.rerun()
            if n.button("Cancel", key="del_no", width="stretch"):
                ss.pop("confirm_delete_chat", None)
                st.rerun()
        elif st.button("Delete chat", icon=":material/delete:", width="stretch"):
            ss.confirm_delete_chat = conv["id"]
            st.rerun()

    if ss.get("watch") == conv["id"]:
        watch_panel(conv["id"])
    if running:
        live_view(conv["id"])
        st.chat_input("Working in the background…", key="reply", disabled=True, **CHAT_KW)
        return
    render_messages(conv)
    val = st.chat_input("Reply…", key="reply", **CHAT_KW)

    decision = ss.pop("decision", None)
    if decision:  # approval click → resume in the background
        cid, name, ok, always = decision
        if always and name not in S["approvals"]["always_allow"]:
            S["approvals"]["always_allow"].append(name)
            persist()
        runner.start(conv, {cid: ok})
        st.rerun()

    pending = agent.pending_approval(S, conv["messages"])
    if pending:
        approval_card(conv, pending)
    elif conv["messages"] and conv["messages"][-1]["role"] in ("user", "tool"):
        # the last run stopped before replying (stopped, step limit, model error, app restart…)
        err = ss.get("run_error")
        if run and run.status == "error":
            st.error(run.error[:1500], icon=":material/error:")
        elif err and err[0] == conv["id"]:
            st.error(err[1][:1500], icon=":material/error:")
        c1, c2 = st.columns([4, 1], vertical_alignment="center")
        c1.caption("Stopped." if run and run.status == "stopped" else "No reply to your last message yet.")
        if c2.button("Continue", icon=":material/play_arrow:", width="stretch"):
            ss.pop("run_error", None)
            runner.start(conv)
            st.rerun()
    if val:
        submit(conv, val)


# ============================================================================ chats (session management)
def page_chats():
    st.markdown("## Chats")
    q = st.text_input("Search", placeholder="Search titles and messages…", label_visibility="collapsed")
    c2 = st
    view = c2.segmented_control("View", ["All", "Starred", "Scheduled", "Archived"], default="All",
                                label_visibility="collapsed") or "All"
    filt = {"All": dict(archived=False), "Starred": dict(archived=False, pinned=True),
            "Scheduled": dict(archived=None, scheduled=True), "Archived": dict(archived=True)}[view]
    sessions = store.list_conversations(limit=500, search=q.strip(), **filt)
    spaces = {s["id"]: s for s in store.list_spaces()}

    selected = [c["id"] for c in sessions if ss.get(f"sel_{c['id']}")]
    b = st.columns([2, 1.3, 1.3, 1.3, 3])
    b[0].caption(f"{len(sessions)} chats" + (f" · {len(selected)} selected" if selected else ""))
    if selected:
        if b[1].button("Archive", key="bulk_arch", disabled=view == "Archived"):
            chats.set_archived(selected, True)
            if ss.conv["id"] in selected:
                ss.conv["archived"] = True
            st.rerun()
        if b[2].button("Restore", key="bulk_unarch", disabled=view != "Archived"):
            chats.set_archived(selected, False)
            if ss.conv["id"] in selected:
                ss.conv["archived"] = False
            st.rerun()
        if b[3].button("Delete", key="bulk_del", type="primary"):
            ss.confirm_delete = selected
    if ss.get("confirm_delete"):
        n = len(ss.confirm_delete)
        st.warning(f"Delete {n} chat{'s' if n > 1 else ''} permanently? Messages, screenshots and OpenClaw "
                   "sessions go too. This can't be undone.")
        y, no, _ = st.columns([1, 1, 5])
        if y.button("Delete", type="primary", key="bulk_yes"):
            chats.delete(ss.confirm_delete)
            if ss.conv["id"] in ss.confirm_delete:
                new_chat()
                ss.page = "chats"
            for cid in ss.pop("confirm_delete"):
                ss.pop(f"sel_{cid}", None)
            st.rerun()
        if no.button("Cancel", key="bulk_no"):
            del ss.confirm_delete
            st.rerun()

    if not sessions:
        st.caption("No chats here." if not q else f"No chats match “{q}”.")
    for c in sessions:
        with st.container(border=True):
            cb, main, menu = st.columns([0.5, 9, 1], vertical_alignment="center")
            cb.checkbox("Select", key=f"sel_{c['id']}", label_visibility="collapsed")
            sp = spaces.get(c["space_id"])
            meta = [f"{c['turns']} message{'s' if c['turns'] != 1 else ''}", c["updated"][:16].replace("T", " ")]
            if sp:
                meta.insert(0, f"{sp['emoji']} {sp['name']}")
            if c["task_id"]:
                meta.insert(0, "⏰ scheduled")
            title = ("★ " if c["pinned"] else "") + (c["title"] or "Untitled")
            if main.button(title, key=f"open_{c['id']}", type="tertiary"):
                open_conv(c["id"])
                st.rerun()
            main.caption(" · ".join(meta))
            with menu.popover("", icon=":material/more_horiz:"):
                new_t = st.text_input("Rename", c["title"], key=f"rn_{c['id']}")
                if st.button("Save name", key=f"rns_{c['id']}", width="stretch"):
                    set_flag(c["id"], title=new_t)
                    st.rerun()
                if st.button("Unstar" if c["pinned"] else "Star", key=f"st_{c['id']}", width="stretch"):
                    set_flag(c["id"], pinned=not c["pinned"])
                    st.rerun()
                if st.button("Restore" if c["archived"] else "Archive", key=f"ar_{c['id']}", width="stretch"):
                    chats.set_archived([c["id"]], not c["archived"])
                    if ss.conv["id"] == c["id"]:
                        ss.conv["archived"] = not c["archived"]
                    st.rerun()
                slug = "".join(ch if ch.isalnum() else "-" for ch in c["title"])[:40] or "chat"
                st.download_button("Export Markdown", store.export_markdown(c["id"]), f"{slug}.md",
                                   key=f"md_{c['id']}", width="stretch")
                if st.button("Delete", key=f"dl_{c['id']}", width="stretch"):
                    ss.confirm_delete = [c["id"]]
                    st.rerun()


# ============================================================================ spaces
def page_spaces():
    st.markdown("## Spaces")
    st.caption("Like projects: each space has its own instructions and keeps its chats together.")
    if "open_space" in ss and store.get_space(ss.open_space):
        sp = store.get_space(ss.open_space)
        if st.button("← All spaces", type="tertiary"):
            del ss.open_space
            st.rerun()
        st.markdown(f"### {sp.get('emoji', '📁')} {sp['name']}")
        st.button("New chat in this space", icon=":material/add:", type="primary", on_click=new_chat, args=(sp["id"],))
        with st.expander("Instructions", expanded=not sp.get("instructions")):
            with st.form("sp_edit"):
                sp["name"] = st.text_input("Name", sp["name"])
                sp["emoji"] = st.text_input("Emoji", sp.get("emoji", "📁"))
                sp["instructions"] = st.text_area("Instructions for the agent in this space", sp.get("instructions", ""), height=180)
                c1, c2 = st.columns(2)
                if c1.form_submit_button("Save"):
                    store.save_space(sp)
                    st.rerun()
                if c2.form_submit_button("Delete space"):
                    store.delete_space(sp["id"])
                    del ss.open_space
                    st.rerun()
        st.markdown("#### Chats")
        convs = store.list_conversations(space_id=sp["id"])
        if not convs:
            st.caption("No chats yet.")
        for c in convs:
            st.button(f"{c['title']}  ·  {c['updated'][:10]}", key=f"spc_{c['id']}", on_click=open_conv,
                      args=(c["id"],), type="tertiary")
        return

    spaces = store.list_spaces()
    cols = st.columns(2)
    for i, sp in enumerate(spaces):
        with cols[i % 2].container(border=True):
            st.markdown(f"**{sp.get('emoji', '📁')} {sp['name']}**")
            st.caption((sp.get("instructions") or "No instructions")[:120])
            n = len(store.list_conversations(space_id=sp["id"]))
            if st.button(f"Open · {n} chats", key=f"osp_{sp['id']}"):
                ss.open_space = sp["id"]
                st.rerun()
    with st.expander("➕ New space", expanded=not spaces):
        with st.form("new_space", clear_on_submit=True):
            name = st.text_input("Name", placeholder="Job hunt 2027")
            emoji = st.text_input("Emoji", "💼")
            ins = st.text_area("Instructions", placeholder="I'm applying for senior backend roles in Berlin. "
                                                           "Track every application in the 'job applications' tracker.")
            if st.form_submit_button("Create", type="primary") and name:
                ss.open_space = store.save_space({"name": name, "emoji": emoji, "instructions": ins})["id"]
                st.rerun()


# ============================================================================ knowledge
def page_knowledge():
    st.markdown("## Knowledge")
    st.caption("PDFs, Word docs and notes the agent can search. You can also attach files straight in chat.")
    files = st.file_uploader("Upload documents", type=knowledge.SUPPORTED, accept_multiple_files=True)
    if files and st.button("Add to knowledge", type="primary"):
        for f in files:
            try:
                st.success(f"{f.name}: indexed {knowledge.add_document(f.name, f.getvalue())} chunks")
            except Exception as e:
                st.error(f"{f.name}: {e}")
    c1, c2 = st.columns([4, 1])
    url = c1.text_input("Import a web page", placeholder="https://example.com/job-posting")
    c2.markdown("<div style='height:1.75rem'></div>", unsafe_allow_html=True)
    if c2.button("Import", width="stretch") and url:
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "openclaw-harness/0.2"})
            r.raise_for_status()
            name = url.split("//", 1)[-1].replace("/", "_")[:80] + ".html"
            st.success(f"Imported {name} ({knowledge.add_document(name, r.content, source=url)} chunks)")
        except Exception as e:
            st.error(str(e))
    docs = knowledge.list_documents()
    st.markdown(f"#### Documents · {len(docs)}")
    for d in docs:
        c1, c2, c3 = st.columns([6, 3, 1])
        c1.markdown(f"📄 **{d['name']}**  \n<span class='card-muted'>{html.escape(d['source'])}</span>",
                    unsafe_allow_html=True)
        c2.caption(f"{d['chars']:,} chars · {d['chunks']} chunks")
        if c3.button("", icon=":material/delete:", key="del_" + d["name"], type="tertiary"):
            knowledge.delete_document(d["name"])
            st.rerun()
    q = st.text_input("Test search")
    for h in knowledge.search(q, S["agent"]["knowledge_top_k"]) if q else []:
        with st.expander(f"{h['doc']} #{h['chunk']} · score {h['score']}"):
            st.text(h["text"])


# ============================================================================ trackers
def page_trackers():
    st.markdown("## Trackers")
    st.caption("Tables the agent keeps for you — just say “track …” in chat. Edit cells directly here.")
    for t in trackers.list_trackers():
        data = trackers.get(t["name"])
        with st.container(border=True):
            st.markdown(f"#### {data['name']}")
            df = pd.DataFrame(data["rows"], columns=data["columns"])
            edited = st.data_editor(df, num_rows="dynamic", width="stretch", key=f"ed_{t['slug']}", hide_index=True)
            nums = [c for c in edited.columns if c != "date" and pd.to_numeric(edited[c], errors="coerce").notna().any()]
            if nums and len(edited) > 1 and "date" in edited.columns:
                chart = edited.assign(**{c: pd.to_numeric(edited[c], errors="coerce") for c in nums})
                st.bar_chart(chart.groupby("date")[nums].sum(), height=200)
            c1, c2, _ = st.columns([1, 1, 4])
            if c1.button("Save", key=f"sv_{t['slug']}"):
                data["rows"] = json.loads(edited.to_json(orient="records"))
                data["columns"] = list(edited.columns)
                trackers.save(data)
                st.toast("Saved")
            if c2.button("Delete", key=f"dl_{t['slug']}"):
                trackers.delete(t["name"])
                st.rerun()
    with st.expander("➕ New tracker", expanded=not trackers.list_trackers()):
        with st.form("new_tracker", clear_on_submit=True):
            name = st.text_input("Name", placeholder="job applications")
            cols = st.text_input("Columns (comma separated)", placeholder="company, role, status, link")
            if st.form_submit_button("Create", type="primary") and name:
                trackers.create(name, [c.strip() for c in cols.split(",") if c.strip()])
                st.rerun()


# ============================================================================ tasks
def page_tasks():
    st.markdown("## Tasks")
    st.caption("Background work that keeps running while the app is open — even with the browser closed. "
               "You're only notified in the Inbox when something changes or needs approval.")
    for t in sorted(scheduler.list_tasks(), key=lambda x: x["created"]):
        with st.container(border=True):
            c1, c2 = st.columns([5, 1])
            c1.markdown(f"**{t['name']}** · every {t['every_minutes']} min")
            on = c2.toggle("On", t.get("enabled", True), key=f"tg_{t['id']}")
            if on != t.get("enabled"):
                t["enabled"] = on
                scheduler.save_task(t)
            st.caption(t["prompt"][:240])
            nxt = scheduler.next_run(t)
            st.caption(f"Last run: {t.get('last_run') or 'never'} · Next: "
                       f"{'paused' if not t.get('enabled') else nxt.strftime('%Y-%m-%d %H:%M')}")
            b1, b2, _ = st.columns([1, 1, 4])
            if b1.button("Run now", key=f"rn_{t['id']}"):
                scheduler.run_task_async(t)
                st.toast("Started — result will appear in the Inbox")
            if b2.button("Delete", key=f"dt_{t['id']}"):
                scheduler.delete_task(t["id"])
                st.rerun()
            if t.get("last_result"):
                with st.expander("Last result"):
                    st.markdown(t["last_result"])
    with st.expander("➕ New task", expanded=not scheduler.list_tasks()):
        with st.form("new_task", clear_on_submit=True):
            name = st.text_input("Name", placeholder="New backend jobs")
            prompt = st.text_area("What should it do?", placeholder="Check my job feeds for new senior backend roles in "
                                                                   "Berlin, add good matches to the 'job applications' tracker "
                                                                   "and summarise them.")
            c1, c2 = st.columns(2)
            n = c1.number_input("Every", 1, 1000, 6)
            unit = c2.selectbox("Unit", ["hours", "minutes", "days"])
            if st.form_submit_button("Create task", type="primary") and name and prompt:
                mins = int(n) * {"minutes": 1, "hours": 60, "days": 1440}[unit]
                scheduler.save_task({"name": name, "prompt": prompt, "every_minutes": mins, "enabled": True})
                st.rerun()


# ============================================================================ inbox
def inbox_approval(it: dict):
    """Approve or decline straight from the Inbox; the run resumes in the background."""
    run = runner.get(it["conv_id"])
    conv = run.conv if run else store.load_conversation(it["conv_id"])
    if not conv or (run and run.active):
        return
    pending = agent.pending_approval(S, conv["messages"])
    if not pending:
        return
    prev = last_page(conv["messages"])
    st.markdown(f"**{html.escape(step_label(pending['name'], pending['args'], prev))}**")
    c1, c2, _ = st.columns([1, 1, 4])
    if c1.button("Allow", type="primary", key=f"iba_{it['id']}", width="stretch"):
        store.mark_read(it["id"])
        runner.start(conv, {pending["id"]: True})
        st.rerun()
    if c2.button("Decline", key=f"ibd_{it['id']}", width="stretch"):
        store.mark_read(it["id"])
        runner.start(conv, {pending["id"]: False})
        st.rerun()


def page_inbox():
    st.markdown("## Inbox")
    items = store.inbox()
    if items and st.button("Mark all read"):
        store.mark_read()
        st.rerun()
    if not items:
        st.caption("Nothing yet. Background tasks report here when something changes or needs your approval.")
    icon = {"approval": "✋", "update": "✨", "error": "⚠️", "info": "ℹ️"}
    for it in items[:100]:
        with st.container(border=True):
            weight = "**" if not it["read"] else ""
            st.markdown(f"{icon.get(it['kind'], '•')} {weight}{it['title']}{weight}  \n"
                        f"<span class='card-muted'>{it['ts'].replace('T', ' ')}</span>", unsafe_allow_html=True)
            if it["body"]:
                st.markdown(it["body"][:600])
            if it["kind"] == "approval" and it.get("conv_id") and not it["read"]:
                inbox_approval(it)
            if it.get("conv_id") and st.button("Open", key=f"ib_{it['id']}"):
                store.mark_read(it["id"])
                open_conv(it["conv_id"])
                st.rerun()


# ============================================================================ activity
def page_activity():
    st.markdown("## Activity")
    st.caption("Every step the agent took, and what's planned next.")
    planned = [t for t in scheduler.list_tasks() if t.get("enabled")]
    if planned:
        st.markdown("#### Planned")
        st.dataframe(pd.DataFrame([{"task": t["name"], "next run": scheduler.next_run(t).strftime("%Y-%m-%d %H:%M"),
                                    "every (min)": t["every_minutes"]} for t in planned]),
                     hide_index=True, width="stretch")
    rows = store.activity()
    st.markdown("#### Completed")
    if not rows:
        st.caption("No activity yet.")
        return
    df = pd.DataFrame(rows)
    kinds = st.multiselect("Show", sorted(df["kind"].unique()), default=sorted(df["kind"].unique()))
    st.dataframe(df[df["kind"].isin(kinds)][["ts", "kind", "name", "status", "detail"]], hide_index=True,
                 width="stretch", height=520)


# ============================================================================ customize
def page_customize():
    st.markdown("## Memory & skills")
    st.caption(f"Plain markdown files in `{workspace.ws_path()}` — the same layout as an OpenClaw workspace.")
    tabs = st.tabs(["Soul", "Identity", "About you", "Rules", "Memory", "Daily notes", "Skills"])
    for tab, name in zip(tabs[:5], workspace.CORE_FILES):
        with tab:
            text = st.text_area(name, workspace.read_file(name), height=420, key="ws_" + name)
            if st.button(f"Save {name}", key="save_" + name):
                workspace.write_file(name, text)
                st.toast("Saved")
    with tabs[5]:
        logs = sorted(workspace.ws_path("memory").glob("*.md"), reverse=True)
        with st.form("add_mem", clear_on_submit=True):
            fact = st.text_input("Add a memory")
            lt = st.checkbox("Long-term (also MEMORY.md)", value=True)
            if st.form_submit_button("Remember") and fact:
                st.toast(workspace.remember(fact, lt))
        if not logs:
            st.caption("No daily notes yet.")
        for p in logs[:14]:
            with st.expander(p.stem, expanded=p == logs[0]):
                st.markdown(p.read_text("utf-8"))
    with tabs[6]:
        for s in workspace.list_skills():
            with st.expander(f"🧩 {s.name} — {s.description}"):
                new = st.text_area("SKILL.md", s.path.read_text("utf-8"), height=300, key="sk_" + s.name)
                c1, c2, _ = st.columns([1, 1, 4])
                if c1.button("Save", key="sks_" + s.name):
                    s.path.write_text(new, "utf-8")
                    st.toast("Saved")
                if c2.button("Delete", key="skd_" + s.name):
                    workspace.delete_skill(s.name)
                    st.rerun()
        with st.form("new_skill", clear_on_submit=True):
            st.markdown("**New skill**")
            n = st.text_input("Name (kebab-case)")
            d = st.text_input("When should the agent use it?")
            b = st.text_area("Instructions (markdown)", height=200)
            if st.form_submit_button("Create skill") and n and d:
                workspace.create_skill(n, d, b)
                st.rerun()


# ============================================================================ connectors
def page_connectors():
    st.markdown("## Connectors")
    st.caption("You choose what the agent can reach; switch any connector off to revoke it. Keys stay on this "
               "computer and are never shown to the model. Actions marked ✋ ask for approval first.")
    for key, cls in REGISTRY.items():
        cfg = S["connectors"].setdefault(key, {"enabled": False})
        inst = cls(cfg)
        with st.container(border=True):
            c1, c2 = st.columns([6, 1])
            c1.markdown(f"**{cls.icon} {cls.label}**  \n<span class='card-muted'>{cls.description}</span>",
                        unsafe_allow_html=True)
            enabled = c2.toggle("On", value=cfg.get("enabled", False), key="en_" + key)
            if enabled != cfg.get("enabled"):
                cfg["enabled"] = enabled
                persist()
            sens = inst.sensitive_tools()
            st.caption("Tools: " + ", ".join(f"`{s['function']['name']}`{' ✋' if s['function']['name'] in sens else ''}"
                                            for s, _ in inst.tools()))
            if not cls.fields:
                continue
            with st.expander("Configure", expanded=enabled and any(not cfg.get(f["name"]) for f in cls.fields)):
                with st.form("cf_" + key):
                    vals = {}
                    for f in cls.fields:
                        kw = dict(label=f["label"], value=cfg.get(f["name"], ""), key=f"cf_{key}_{f['name']}")
                        vals[f["name"]] = (st.text_area(**kw) if f["type"] == "textarea" else
                                           st.text_input(**kw, type="password" if f["type"] == "secret" else "default"))
                    b1, b2, _ = st.columns([1, 1, 3])
                    save, test = b1.form_submit_button("Save"), b2.form_submit_button("Test")
                if save or test:
                    cfg.update(vals)
                    persist()
                if test:
                    try:
                        st.info(cls(cfg).test())
                    except Exception as e:
                        st.error(f"{type(e).__name__}: {e}")


# ============================================================================ settings
def fill_profile_from_resume(prof: dict) -> str:
    """Pull form-ready facts out of the uploaded resume into empty profile fields."""
    path = web.resolve_document("")
    text = knowledge.get_document_text(path.name, 12000)
    keys = {k: label for k, label, _ in PROFILE_FIELDS}
    raw = agent.quick(S, "Extract these fields from the resume below for job application forms. Use only what "
                         "the resume states; empty string if absent; for total experience compute it exactly from "
                         f"the dates. Reply with one JSON object with keys {list(keys)}.\n\n{text}")
    m = re.search(r"\{.*\}", raw, re.S)
    data = json.loads(m.group(0)) if m else {}
    data = {k: ", ".join(map(str, v)) if isinstance(v, list) else v for k, v in data.items()}
    filled = [keys[k] for k, v in data.items() if k in keys and str(v).strip() and not prof.get(k)]
    for k, v in data.items():
        if k in keys and str(v).strip() and not prof.get(k):
            prof[k] = str(v).strip()
    return f"Filled from {path.name}: {', '.join(filled)}" if filled else "Nothing new found in the resume."


def page_settings():
    st.markdown("## Settings")
    t_prof, t_job, t_models, t_oc, t_agent, t_appr, t_db = st.tabs(
        ["Profile", "Job profile", "Models & API keys", "OpenClaw", "Agent", "Approvals", "Database"])

    with t_job:
        job = S.setdefault("job", {"profile": {}, "rules": DEFAULT_JOB_RULES})
        prof = job.setdefault("profile", {})
        st.caption("What application forms ask for. The agent fills forms with exactly these values and never "
                   "inflates them. Stored only in data/settings.json on this computer.")
        if st.button("Fill empty fields from my resume", icon=":material/auto_awesome:"):
            with st.spinner("Reading your resume…"):
                try:
                    st.success(fill_profile_from_resume(prof))
                    persist()
                except Exception as e:
                    st.error(str(e))
        with st.form("jobprofile"):
            c = st.columns(2)
            vals = {}
            for i, (k, label, hint) in enumerate(PROFILE_FIELDS):
                vals[k] = c[i % 2].text_input(label, prof.get(k, ""), placeholder=hint or None)
            rules = st.text_area("Job-search rules (the agent follows these strictly)", job.get("rules", ""), height=300)
            if st.form_submit_button("Save", type="primary"):
                prof.update({k: v.strip() for k, v in vals.items()})
                job["rules"] = rules
                persist()
                st.success("Saved.")

    with t_db:
        st.caption("Chats, messages, spaces, trackers, tasks, inbox, activity and document search live in PostgreSQL. "
                   "Settings and API keys stay in data/settings.json.")
        try:
            info = db.one("""SELECT version() AS version, pg_size_pretty(pg_database_size(current_database())) AS size,
                                    (SELECT count(*) FROM sessions) AS sessions, (SELECT count(*) FROM messages) AS messages,
                                    (SELECT count(*) FROM documents) AS documents, (SELECT count(*) FROM chunks) AS chunks""")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Chats", info["sessions"])
            m2.metric("Messages", info["messages"])
            m3.metric("Documents", info["documents"])
            m4.metric("Size", info["size"])
            st.caption(info["version"].split(",")[0] + " · " + db.database_url().split("@")[-1])
        except Exception as e:
            st.error(f"Not connected: {e}")
        with st.form("dbf"):
            url = st.text_input("Database URL", S.get("database_url") or db.DEFAULT_URL, type="password",
                                help="postgresql://user:password@host:port/dbname")
            c1, c2 = st.columns(2)
            save_url, start = c1.form_submit_button("Save & reconnect"), c2.form_submit_button("Start local database")
        if save_url:
            S["database_url"] = url
            persist()
            db.reset()
            st.rerun()
        if start:
            with st.spinner("docker compose up -d …"):
                st.code(start_local_db() or "started")

    with t_prof:
        with st.form("profile"):
            S["user_name"] = st.text_input("What should the agent call you?", S.get("user_name", ""))
            choice = st.radio("Where should chats run?", ["openclaw", "direct"], index=0 if S["backend"] == "openclaw" else 1,
                              format_func=lambda x: {
                                  "openclaw": "OpenClaw (recommended) — OpenClaw runs the agent with the models from "
                                              "Models & API keys",
                                  "direct": "Direct — the harness calls the model API itself (no OpenClaw)"}[x])
            if st.form_submit_button("Save", type="primary"):
                S["backend"] = choice
                persist()
                st.rerun()

    with t_models:
        if not S["models"]:
            st.info("No models yet — add one below.")
        for m in list(S["models"]):
            is_active = m["id"] == (active_model(S) or {}).get("id")
            with st.expander(f"{'● ' if is_active else ''}{m['name']} · {m['model']}"):
                with st.form("m_" + m["id"]):
                    m["name"] = st.text_input("Display name", m["name"])
                    m["base_url"] = st.text_input("Base URL", m["base_url"])
                    m["model"] = st.text_input("Model ID", m["model"])
                    m["api_key"] = st.text_input("API key", m.get("api_key", ""), type="password")
                    m["temperature"] = st.slider("Temperature", 0.0, 2.0, float(m.get("temperature") or 0.7), 0.1)
                    c1, c2, c3, c4 = st.columns(4)
                    saved, make_active = c1.form_submit_button("Save"), c2.form_submit_button("Use this model")
                    tested, deleted = c3.form_submit_button("Test"), c4.form_submit_button("Delete")
                if saved or make_active or tested:
                    if make_active:
                        S["active_model_id"] = m["id"]
                    persist()
                if tested:
                    try:
                        st.info(f"Model replied: {agent.test_connection({**S, 'backend': 'direct', 'active_model_id': m['id']})}")
                    except Exception as e:
                        st.error(str(e))
                if deleted:
                    S["models"].remove(m)
                    persist()
                    st.rerun()
        if len(S["models"]) > 1:
            ids = [None] + [m["id"] for m in S["models"]]
            cur = S.get("fast_model_id") if S.get("fast_model_id") in ids else None
            fast = st.selectbox("Fast model — titles, memory extraction and other small jobs (saves cost)", ids,
                                index=ids.index(cur), format_func=lambda x: "Same as the main model" if x is None
                                else next(f"{m['name']} · {m['model']}" for m in S["models"] if m["id"] == x))
            if fast != S.get("fast_model_id"):
                S["fast_model_id"] = fast
                persist()
        st.markdown("#### Add a model")
        preset = st.selectbox("Provider", list(PROVIDER_PRESETS), key="am_provider")
        key_url, example = PROVIDER_HINTS.get(preset, ("", ""))
        if key_url:
            st.caption(f"Get an API key: [{key_url.split('//')[1].split('/')[0]}]({key_url})"
                       + (" — free tier available" if preset in ("Google Gemini", "Groq", "OpenRouter") else ""))
        base = st.text_input("Base URL (OpenAI-compatible)", PROVIDER_PRESETS[preset], key=f"am_base_{preset}")
        key = st.text_input("API key", type="password", key=f"am_key_{preset}",
                            help="Leave empty for local Ollama / LM Studio")
        found = ss.get(f"am_models_{preset}") or []
        c1, c2 = st.columns([3, 1], vertical_alignment="bottom")
        if found:
            model_id = c1.selectbox("Model", found, key=f"am_pick_{preset}",
                                    index=found.index(example) if example in found else 0)
        else:
            model_id = c1.text_input("Model ID", example, key=f"am_mid_{preset}", placeholder="model name")
        if c2.button("Load models", icon=":material/refresh:", width="stretch",
                     help="Ask the provider which models your key can use"):
            try:
                ss[f"am_models_{preset}"] = agent.list_models(base, key)
                st.rerun()
            except Exception as e:
                st.error(f"Couldn't list models: {e}")
        name = st.text_input("Display name", placeholder=preset, key=f"am_name_{preset}")
        if st.button("Add model", type="primary"):
            if base and model_id:
                m = {"id": new_id(), "name": name or preset, "base_url": base.strip(), "api_key": key.strip(),
                     "model": model_id.strip(), "temperature": 0.7}
                S["models"].append(m)
                S["active_model_id"] = S["active_model_id"] or m["id"]
                persist()
                for k in [k for k in ss if str(k).startswith(("am_key_", "am_mid_", "am_name_", "am_models_"))]:
                    del ss[k]
                st.toast(f"Added {m['name']} · {m['model']}")
                st.rerun()
            else:
                st.error("Base URL and Model ID are required.")
        st.markdown("#### Voice")
        S["voice"]["transcription_model"] = st.text_input(
            "Transcription model (for the 🎤 button, uses the active model's provider)",
            S["voice"].get("transcription_model", "whisper-1"))
        if st.button("Save voice setting"):
            persist()

    with t_oc:
        oc = S["openclaw"]
        st.caption("OpenClaw is the agent: it runs each chat with its own tools, memory, skills and model "
                   "fallbacks. The harness gives it the models and API keys from **Models & API keys**, shares this "
                   "app's `workspace/` folder with it (persona, memory, skills), and lends it the approval-gated "
                   "browser, job search, documents, trackers and connected apps.")
        ok, state = openclaw.status(S)
        (st.success if ok else st.warning)(state, icon=":material/check_circle:" if ok else ":material/warning:")
        if not S["models"]:
            st.info("Add a model in **Models & API keys** — OpenClaw uses it for every chat.")
        c1, c2, c3, c4 = st.columns(4)
        if c1.button("Apply settings", icon=":material/sync:", width="stretch",
                     help=f"Write models, API keys, workspace and gateway settings into {openclaw.config_path()}"):
            try:
                changed = openclaw.apply(S)
                persist()
                st.success("Updated OpenClaw's config — the gateway picks it up by itself." if changed
                           else "OpenClaw's config is already up to date.")
            except Exception as e:
                st.error(str(e))
        if c2.button("Start gateway", icon=":material/play_arrow:", width="stretch", disabled=ok):
            try:
                st.success(openclaw.start(S))
                persist()
            except Exception as e:
                st.error(str(e))
        if c3.button("Stop gateway", icon=":material/stop_circle:", width="stretch",
                     disabled=not openclaw.started_here(), help="Only a gateway the harness started"):
            st.info(openclaw.stop())
        if c4.button("Test", icon=":material/bolt:", width="stretch", disabled=not ok):
            try:
                st.info(f"OpenClaw replied: {agent.test_connection({**S, 'backend': 'openclaw'})}")
            except Exception as e:
                st.error(str(e))
        with st.form("oc"):
            oc["gateway_url"] = st.text_input("Gateway URL", oc["gateway_url"],
                                              help="Loopback only — the gateway token is an owner credential")
            oc["agent_id"] = st.text_input("Agent id", oc.get("agent_id") or "default")
            oc["auto_start"] = st.toggle("Start the gateway with the harness", oc.get("auto_start", True))
            with st.expander("Advanced"):
                oc["token"] = st.text_input("Gateway token", oc.get("token", ""), type="password",
                                            help="Generated by the harness and written into OpenClaw's config")
                oc["model_override"] = st.text_input("Model override (optional)", oc.get("model_override", ""),
                                                     help="x-openclaw-model. Leave empty to use the active model "
                                                          "from Models & API keys.")
            if st.form_submit_button("Save"):
                persist()
                st.rerun()
        log = openclaw.log_tail()
        if log:
            with st.expander("Gateway log"):
                st.code(log, language="text")
        if not openclaw.cli():
            st.markdown(f"""
**Install OpenClaw once** (PowerShell, needs Node.js 24.16 or newer — `node --version`):
```powershell
npm install -g openclaw@latest --allow-scripts=esbuild,protobufjs,openclaw
```
Then press **Start gateway**. The harness writes OpenClaw's config ({openclaw.config_path()}) for you —
no `openclaw onboard` needed.""")

    with t_agent:
        a = S["agent"]
        with st.form("agent"):
            a["auto_memory"] = st.toggle("Active memory — learn lasting facts about you after each reply", a["auto_memory"])
            a["subagents"] = st.toggle("Sub-agents — let the agent run up to 4 helpers in parallel", a["subagents"])
            a["browser"] = st.toggle("Own browser — let the agent open and use websites (LinkedIn, Naukri, …)",
                                     a.get("browser", True))
            a["browser_visible"] = st.toggle("Show the browser window — watch it work and log in to sites yourself",
                                             a.get("browser_visible", False))
            a["max_tool_rounds"] = st.number_input("Max tool rounds per reply", 1, 150, a["max_tool_rounds"], help="Applying to one job takes ~10–25 steps.")
            a["knowledge_top_k"] = st.number_input("Passages per knowledge search", 1, 20, a["knowledge_top_k"])
            if st.form_submit_button("Save"):
                persist()
        with st.expander("Preview system prompt"):
            st.code(agent.system_prompt(S), language="markdown")

    with t_appr:
        ap = S["approvals"]
        with st.form("appr"):
            ap["mode"] = st.radio("Ask before…", ["sensitive", "all", "never"], index=["sensitive", "all", "never"].index(ap["mode"]),
                                  format_func=lambda x: {"sensitive": "Sensitive actions (send email, POST to APIs, schedule "
                                                                      "tasks, Submit/Apply/Send/Pay clicks) — recommended",
                                                         "all": "Every tool call", "never": "Never ask (not recommended)"}[x])
            all_names = sorted(agent.collect_tools({**S, "connectors": {k: {**v, "enabled": True} for k, v in S["connectors"].items()}}))
            ap["always_allow"] = st.multiselect("Always allowed without asking", sorted(set(all_names) | set(ap["always_allow"])),
                                                ap["always_allow"])
            if st.form_submit_button("Save"):
                persist()


{"chat": page_chat, "chats": page_chats, "spaces": page_spaces, "knowledge": page_knowledge, "trackers": page_trackers,
 "tasks": page_tasks, "inbox": page_inbox, "activity": page_activity, "customize": page_customize,
 "connectors": page_connectors, "settings": page_settings}[ss.page]()
