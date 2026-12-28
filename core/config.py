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

PROFILE_FIELDS = [  # (key, label, help) — what application forms ask for
    ("full_name", "Full name", ""), ("email", "Email", ""), ("phone", "Phone", "with country code"),
    ("location", "Current city", ""), ("linkedin", "LinkedIn URL", ""), ("github", "GitHub / portfolio URL", ""),
    ("experience", "Total experience", "exact, e.g. '1 year 3 months' — never rounded up"),
    ("current_ctc", "Current CTC", "e.g. 4.5 LPA"), ("expected_ctc", "Expected CTC", "e.g. 15 LPA"),
    ("notice_period", "Notice period", "e.g. 60 days"),
    ("preferred_locations", "Preferred locations", "e.g. Bengaluru, Chennai, Remote"),
    ("work_mode", "Work mode", "remote / hybrid / onsite"), ("work_authorization", "Work authorization / visa", ""),
    ("target_roles", "Target roles", "e.g. AI Engineer, LLM Engineer, Agentic AI Engineer"),
    ("skills", "Core skills (only true ones)", "e.g. LangGraph, RAG, MCP, Python"),
]

DEFAULT_JOB_RULES = """Goal: maximize company replies, not application count.
1. Use LinkedIn only as a lead source — don't apply through LinkedIn / Easy Apply.
2. Verify every role on the employer's official careers page before applying. Closed or not found → skip.
3. Apply only to strong-fit roles (score 7/10 or more against my profile).
4. Tailor the resume to each JD truthfully. Never invent skills, years or metrics.
5. Skip portals that force creating an account/profile.
6. Skip roles that need fixed overlap hours, bonds, or pay below my current CTC — unless I say otherwise.
7. Cold-email only publicly posted HR/recruiter emails, with my resume attached.
8. Count an application only after a confirmation page or application ID.
9. Never apply twice to the same company + role.
10. Report honestly: submitted vs confirmed, sent vs bounced, replies."""

DEFAULT_SETTINGS = {
    "user_name": "",
    "theme": "light",  # light | dark
    # "openclaw" = OpenClaw runs the agent (it uses the models below; see core/openclaw.py)
    # "direct" = harness runs its own agent loop against a model API
    "backend": "openclaw",
    "active_model_id": None,
    "fast_model_id": None,  # optional cheaper model for titles, memory extraction and other small jobs
    "models": [],  # {id, name, base_url, api_key, model, temperature}
    "remote": {"enabled": False, "key": ""},  # phone app over Tailscale (core/remote.py)
    "openclaw": {
        "gateway_url": "http://127.0.0.1:18789",
        "token": "",
        "agent_id": "default",
        "model_override": "",
        "auto_start": True,    # start `openclaw gateway run` with the harness when it isn't running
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
    "job": {"profile": {}, "rules": DEFAULT_JOB_RULES},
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
    "Google Gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "Groq": "https://api.groq.com/openai/v1",
    "Ollama (local)": "http://localhost:11434/v1",
    "LM Studio (local)": "http://localhost:1234/v1",
    "Custom": "",
}


# where to get a key + an example model id, shown under the provider picker
PROVIDER_HINTS = {
    "OpenAI": ("https://platform.openai.com/api-keys", "gpt-4.1-mini"),
    "Anthropic (OpenAI-compatible)": ("https://console.anthropic.com/settings/keys", "claude-sonnet-5-5"),
    "OpenRouter": ("https://openrouter.ai/settings/keys", "google/gemini-2.5-flash"),
    "Google Gemini": ("https://aistudio.google.com/apikey", "gemini-2.5-flash"),
    "Groq": ("https://console.groq.com/keys", "llama-3.3-70b-versatile"),
    "Ollama (local)": ("", "llama3.1"),
    "LM Studio (local)": ("", "local-model"),
    "Custom": ("", ""),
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
