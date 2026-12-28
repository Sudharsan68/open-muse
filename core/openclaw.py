"""OpenClaw is the agent core: the harness UI sends each chat turn to an OpenClaw gateway, and OpenClaw runs the
agent loop (model calls, its own tools, memory, skills, sub-agents, model fallbacks).

This module keeps OpenClaw's config (~/.openclaw/openclaw.json) in step with the harness settings:
  - the models and API keys from Settings → Models become OpenClaw providers; the active model is the agent's
    primary model and the others are its fallbacks; the fast model is its utility model
  - OpenClaw's workspace is the harness `workspace/` folder, so SOUL/IDENTITY/USER/AGENTS/MEMORY and skills are
    shared directly (nothing to sync)
  - the gateway's OpenAI-compatible endpoint is on, bound to loopback, with a token only the harness knows
  - OpenClaw's own `browser` tool is off: the harness browser (approval-gated, with screenshots in the chat)
    is offered to it as a client tool instead

Other keys in the file are left exactly as they are.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import requests

from .config import DATA_DIR, WORKSPACE_DIR

PROVIDER_PREFIX = "harness-"
# OpenClaw's own versions of these are turned off: the harness provides them as client tools, so every search,
# page visit and plan shows up in the chat (browser cards with screenshots, the plan checklist) and approvals apply.
HARNESS_OWNED_TOOLS = ["browser", "web_search", "web_fetch", "progress_card"]
LOG_FILE = DATA_DIR / "openclaw-gateway.log"
INSTALL_HINT = ("Install OpenClaw (needs Node.js 24.16 or newer):\n"
                "    npm install -g openclaw@latest --allow-scripts=esbuild,protobufjs,openclaw\n"
                "then press Start gateway (or restart the harness).")
_proc: subprocess.Popen | None = None


def config_path() -> Path:
    if os.environ.get("OPENCLAW_CONFIG_PATH"):
        return Path(os.environ["OPENCLAW_CONFIG_PATH"]).expanduser()
    state = os.environ.get("OPENCLAW_STATE_DIR")
    return (Path(state).expanduser() if state else Path.home() / ".openclaw") / "openclaw.json"


def cli() -> str | None:
    """Path of the `openclaw` command, if installed."""
    return shutil.which("openclaw")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:24] or "model"


LOCAL_CONTEXT = 32768  # tokens for local Ollama models: fits the agent's prompt + tools + a page on an 8 GB GPU


def is_ollama(m: dict) -> bool:
    """A model served by a local Ollama (default port 11434)."""
    u = urlparse(m.get("base_url", ""))
    return u.port == 11434 or "ollama" in (u.hostname or "") and u.hostname != "ollama.com"


def provider_id(m: dict) -> str:
    return f"{PROVIDER_PREFIX}{_slug(m.get('name') or 'model')}-{m['id'][:6]}"


def model_ref(m: dict) -> str:
    return f"{provider_id(m)}/{m['model']}"


def _read() -> dict:
    p = config_path()
    if not p.exists():
        return {}
    raw = p.read_text("utf-8")
    try:
        return json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as e:
        raise RuntimeError(f"{p} isn't plain JSON (it may contain JSON5 comments), so the harness won't rewrite it. "
                           f"Remove the comments or apply these settings with `openclaw config set`. ({e})") from e


def _port(settings: dict) -> int:
    return urlparse(settings["openclaw"]["gateway_url"]).port or 18789


def desired(settings: dict, cfg: dict) -> dict:
    """`cfg` with the harness-owned keys set from `settings` (returns a new dict)."""
    cfg = json.loads(json.dumps(cfg))
    oc = settings["openclaw"]

    gw = cfg.setdefault("gateway", {})
    gw.setdefault("mode", "local")
    gw["port"] = _port(settings)
    gw.setdefault("bind", "loopback")
    auth = gw.setdefault("auth", {})
    if not oc.get("token"):
        oc["token"] = auth.get("token") if auth.get("mode", "token") == "token" and auth.get("token") \
            else secrets.token_urlsafe(32)
    auth.update({"mode": "token", "token": oc["token"]})
    gw.setdefault("http", {}).setdefault("endpoints", {}).setdefault("chatCompletions", {})["enabled"] = True

    providers = cfg.setdefault("models", {}).setdefault("providers", {})
    for pid in [k for k in providers if k.startswith(PROVIDER_PREFIX)]:
        del providers[pid]  # rebuilt below, so deleted harness models disappear from OpenClaw too
    for m in settings.get("models", []):
        entry = {"name": m.get("name") or m["model"], "baseUrl": m["base_url"].rstrip("/"),
                 "api": "openai-completions", "models": [{"id": m["model"], "name": m.get("name") or m["model"]}]}
        if is_ollama(m):
            # Native Ollama API: sends num_ctx with every request (Ollama's /v1 ignores it and falls back to a small
            # default that would cut off the agent's prompt) and handles Qwen-style thinking properly.
            ctx = int(m.get("context") or LOCAL_CONTEXT)
            entry.update(baseUrl=re.sub(r"/v1/?$", "", entry["baseUrl"]), api="ollama", apiKey="ollama-local")
            entry["models"][0].update(reasoning=True, input=["text", "image"], contextWindow=ctx,
                                      contextTokens=ctx, maxTokens=8192, params={"num_ctx": ctx},
                                      cost={"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0})
        elif m.get("api_key"):
            entry["apiKey"] = m["api_key"]
        providers[provider_id(m)] = entry

    defaults = cfg.setdefault("agents", {}).setdefault("defaults", {})
    defaults["workspace"] = str(WORKSPACE_DIR)
    models = settings.get("models", [])
    active = next((m for m in models if m["id"] == settings.get("active_model_id")), models[0] if models else None)
    if active:
        defaults["model"] = {"primary": model_ref(active),
                             "fallbacks": [model_ref(m) for m in models if m is not active]}
        fast = next((m for m in models if m["id"] == settings.get("fast_model_id")), None)
        if fast:
            defaults["utilityModel"] = {"primary": model_ref(fast)}
        elif str((defaults.get("utilityModel") or {}).get("primary", "")).startswith(PROVIDER_PREFIX):
            defaults.pop("utilityModel")

    tools = cfg.setdefault("tools", {})
    deny = list(tools.get("deny") or [])
    for name in HARNESS_OWNED_TOOLS:
        if name not in deny:
            deny.append(name)
    tools["deny"] = deny
    # Tool Search's default mode makes client tools search-only: the model never sees browser_open, job_search…
    # unless it searches first, and it often doesn't. Sending every schema directly (toolSearch: false) costs
    # ~60k tokens of OpenClaw's own tools per request — more than a local model's whole window. "directory" mode
    # keeps the harness (client) tools and core primitives direct and defers only OpenClaw's optional tools
    # behind tool_search, which they rarely need here.
    tools["toolSearch"] = {"mode": "directory", "include": [{"source": "openclaw"}]}
    return cfg


def apply(settings: dict) -> bool:
    """Write the harness settings into OpenClaw's config. True if the file changed (the gateway reloads it)."""
    cfg = _read()
    new = desired(settings, cfg)
    if new == cfg:
        return False
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.harness-tmp")
    tmp.write_text(json.dumps(new, indent=2), "utf-8")
    os.replace(tmp, p)
    return True


def _headers(settings: dict) -> dict:
    tok = settings["openclaw"].get("token")
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def status(settings: dict) -> tuple[bool, str]:
    """(gateway is serving the chat endpoint, human-readable state)."""
    url = settings["openclaw"]["gateway_url"].rstrip("/")
    try:
        r = requests.get(url + "/v1/models", headers=_headers(settings), timeout=3)
    except requests.RequestException:
        if _proc and _proc.poll() is None:
            return False, "Gateway is starting…"
        if not cli():
            return False, "OpenClaw isn't installed. " + INSTALL_HINT
        return False, f"Gateway isn't running at {url}."
    if r.status_code == 401:
        return False, "Gateway rejected the token. Press Apply settings, then restart the gateway."
    if r.status_code == 404:
        return False, "Gateway is running but its chat endpoint is off. Press Apply settings, then restart the gateway."
    if r.status_code >= 400:
        return False, f"Gateway answered HTTP {r.status_code}: {r.text[:200]}"
    return True, f"Connected to {url}"


def start(settings: dict) -> str:
    """Apply the settings and start `openclaw gateway run` in the background (logs in data/openclaw-gateway.log)."""
    global _proc
    exe = cli()
    if not exe:
        raise RuntimeError("OpenClaw isn't installed. " + INSTALL_HINT)
    if _proc and _proc.poll() is None:
        return "The gateway is already running (started by the harness)."
    apply(settings)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log = LOG_FILE.open("ab")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    _proc = subprocess.Popen([exe, "gateway", "run", "--port", str(_port(settings))],
                             stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
    return f"Started the gateway (pid {_proc.pid}). Log: {LOG_FILE}"


def stop() -> str:
    """Stop the gateway only if the harness started it."""
    global _proc
    if not _proc or _proc.poll() is not None:
        return "No gateway started by the harness is running."
    _proc.terminate()
    try:
        _proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        _proc.kill()
    _proc = None
    return "Stopped the gateway."


# ------------------------------------------------------------ chat sessions
# A harness chat <id> is the OpenClaw session "agent:<agent>:openai-user:harness:<id>" (from the OpenAI `user`
# field the harness sends). Lifecycle actions go through OpenClaw's own `sessions` tool via POST /tools/invoke,
# which needs the session's current sessionId (looked up with sessions_list).
def session_user(cid: str) -> str:
    return f"harness:{cid}"


def _invoke(settings: dict, tool: str, args: dict):
    url = settings["openclaw"]["gateway_url"].rstrip("/") + "/tools/invoke"
    r = requests.post(url, headers=_headers(settings), json={"tool": tool, "args": args}, timeout=30)
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code >= 400 or not data.get("ok"):
        raise RuntimeError((data.get("error") or {}).get("message") or f"HTTP {r.status_code}: {r.text[:200]}")
    text = data["result"]["content"][0]["text"]
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def find_session(settings: dict, cid: str) -> dict | None:
    """OpenClaw's row for this chat (archived ones included), or None if OpenClaw has no session for it."""
    res = _invoke(settings, "sessions_list", {"search": cid, "archived": "all", "limit": 200})
    suffix = f":openai-user:{session_user(cid)}"
    return next((s for s in (res or {}).get("sessions", []) if s.get("key", "").endswith(suffix)), None)


def set_session_archived(settings: dict, cid: str, archived: bool) -> str:
    row = find_session(settings, cid)
    if not row:
        return "no OpenClaw session"
    if bool(row.get("archived")) == archived:
        return "already " + ("archived" if archived else "active")
    _invoke(settings, "sessions", {"action": "patch", "sessionKey": row["key"],
                                   "expectedSessionId": row["sessionId"], "archived": archived})
    return "archived" if archived else "restored"


def delete_session(settings: dict, cid: str) -> str:
    """Delete the chat's OpenClaw session. OpenClaw keeps its transcript as a *.deleted file in its state folder."""
    row = find_session(settings, cid)
    if not row:
        return "no OpenClaw session"
    _invoke(settings, "sessions", {"action": "delete", "sessionKey": row["key"],
                                   "expectedSessionId": row["sessionId"]})
    return "deleted"


def started_here() -> bool:
    return bool(_proc and _proc.poll() is None)


def log_tail(lines: int = 40) -> str:
    if not LOG_FILE.exists():
        return ""
    return "\n".join(LOG_FILE.read_text("utf-8", errors="replace").splitlines()[-lines:])
