"""Settings storage for the harness (data/settings.json)."""
from __future__ import annotations

import json
import threading
import uuid
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
WORKSPACE_DIR = ROOT / "workspace"
SETTINGS_FILE = DATA_DIR / "settings.json"
LOCK = threading.RLock()  # shared by every module that writes under data/

DEFAULT_SETTINGS = {
    "user_name": "",
    "theme": "light",  # light | dark
    # "direct" = harness runs its own agent loop against a model API
    # "openclaw" = chat is forwarded to a running OpenClaw gateway
    "backend": "direct",
    "active_model_id": None,
    "models": [],  # {id, name, base_url, api_key, model, temperature}
    "openclaw": {
        "gateway_url": "http://127.0.0.1:18789",
        "token": "",
        "agent_id": "default",
        "model_override": "",
        "workspace_path": str(Path.home() / ".openclaw" / "workspace"),
    },
    "connectors": {},  # key: {"enabled": bool, ...fields}
    "agent": {
        "max_tool_rounds": 30,
        "knowledge_top_k": 4,
        "auto_memory": True,   # "Active Memory": learn durable facts after each reply
        "subagents": True,     # allow run_subagents (parallel helpers)
        "browser": True,       # the agent's own Chromium (Playwright)
        "browser_visible": False,  # show the window so you can watch / log in
    },
    "approvals": {
        "mode": "sensitive",   # sensitive | all | never
        "always_allow": [],
    },
    "voice": {"transcription_model": "whisper-1"},
}

PROVIDER_PRESETS = {
    "OpenAI": "https://api.openai.com/v1",
    "Anthropic (OpenAI-compatible)": "https://api.anthropic.com/v1",
    "OpenRouter": "https://openrouter.ai/api/v1",
    "Groq": "https://api.groq.com/openai/v1",
    "Ollama (local)": "http://localhost:11434/v1",
    "LM Studio (local)": "http://localhost:1234/v1",
    "Custom": "",
}


def _merge(base: dict, override: dict) -> dict:
    out = deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_settings() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK:
        if SETTINGS_FILE.exists():
            try:
                return _merge(DEFAULT_SETTINGS, json.loads(SETTINGS_FILE.read_text("utf-8")))
            except json.JSONDecodeError:
                pass
    return deepcopy(DEFAULT_SETTINGS)


def save_settings(settings: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK:
        SETTINGS_FILE.write_text(json.dumps(settings, indent=2), "utf-8")


def new_id() -> str:
    return uuid.uuid4().hex[:10]


def active_model(settings: dict) -> dict | None:
    models = settings.get("models", [])
    for m in models:
        if m["id"] == settings.get("active_model_id"):
            return m
    return models[0] if models else None
