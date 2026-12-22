"""Agent workspace: SOUL.md, MEMORY.md, daily memory logs and skills/.

Layout mirrors the OpenClaw workspace (~/.openclaw/workspace) so the same
folder can be synced into OpenClaw unchanged.
"""
from __future__ import annotations

import datetime as dt
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .config import WORKSPACE_DIR

CORE_FILES = ["SOUL.md", "IDENTITY.md", "USER.md", "AGENTS.md", "MEMORY.md"]
MAX_FILE_CHARS = 20_000


@dataclass
class Skill:
    name: str
    description: str
    path: Path
    body: str


def ws_path(*parts: str) -> Path:
    return WORKSPACE_DIR.joinpath(*parts)


def read_file(name: str) -> str:
    p = ws_path(name)
    return p.read_text("utf-8") if p.exists() else ""


def write_file(name: str, text: str) -> None:
    p = ws_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, "utf-8")


# ---------------------------------------------------------------- memory
def today_log_name(day: dt.date | None = None) -> str:
    return f"memory/{(day or dt.date.today()).isoformat()}.md"


def remember(fact: str, long_term: bool = False) -> str:
    """Append a fact to the daily log, and to MEMORY.md if long_term."""
    stamp = dt.datetime.now().strftime("%H:%M")
    log = ws_path(today_log_name())
    log.parent.mkdir(parents=True, exist_ok=True)
    if not log.exists():
        log.write_text(f"# {dt.date.today().isoformat()}\n\n", "utf-8")
    with log.open("a", encoding="utf-8") as f:
        f.write(f"- {stamp} {fact.strip()}\n")
    if long_term:
        mem = ws_path("MEMORY.md")
        text = mem.read_text("utf-8") if mem.exists() else "# MEMORY\n\n"
        if not text.endswith("\n"):
            text += "\n"
        mem.write_text(text + f"- {fact.strip()}\n", "utf-8")
        return "Saved to MEMORY.md and today's log."
    return f"Saved to {today_log_name()}."


def recent_logs(days: int = 2) -> str:
    out = []
    for i in range(days - 1, -1, -1):
        day = dt.date.today() - dt.timedelta(days=i)
        p = ws_path(today_log_name(day))
        if p.exists():
            out.append(p.read_text("utf-8").strip())
    return "\n\n".join(out)


# ---------------------------------------------------------------- skills
_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)


def _parse_skill(path: Path) -> Skill:
    raw = path.read_text("utf-8")
    meta, body = {}, raw
    m = _FRONT.match(raw)
    if m:
        body = m.group(2)
        for line in m.group(1).splitlines():
            if ":" in line and not line.startswith((" ", "\t")):
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip().strip('"').strip("'")
    return Skill(
        name=meta.get("name", path.parent.name),
        description=meta.get("description", ""),
        path=path,
        body=body.strip(),
    )


def list_skills() -> list[Skill]:
    root = ws_path("skills")
    if not root.exists():
        return []
    return [_parse_skill(p) for p in sorted(root.glob("*/SKILL.md"))]


def get_skill(name: str) -> Skill | None:
    for s in list_skills():
        if s.name == name or s.path.parent.name == name:
            return s
    return None


def create_skill(name: str, description: str, body: str) -> Path:
    slug = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or "skill"
    p = ws_path("skills", slug, "SKILL.md")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f'---\nname: {slug}\ndescription: "{description}"\n---\n\n{body.strip()}\n', "utf-8")
    return p


def delete_skill(name: str) -> None:
    s = get_skill(name)
    if s:
        shutil.rmtree(s.path.parent)


# ---------------------------------------------------------------- prompt
def _clip(text: str) -> str:
    return text if len(text) <= MAX_FILE_CHARS else text[:MAX_FILE_CHARS] + "\n…[truncated]"


def build_system_prompt(extra_sections: list[str] | None = None) -> str:
    parts = []
    for name in CORE_FILES:
        text = read_file(name).strip()
        if text:
            parts.append(f"## {name}\n{_clip(text)}")
    logs = recent_logs()
    if logs:
        parts.append(f"## Recent memory (today + yesterday)\n{_clip(logs)}")
    skills = list_skills()
    if skills:
        lines = "\n".join(f"- {s.name}: {s.description}" for s in skills)
        parts.append(
            "## Skills\nLoad a skill's full instructions with the `load_skill` tool "
            f"before doing a task it covers.\n{lines}"
        )
    parts.extend(extra_sections or [])
    parts.append(f"Current date: {dt.date.today().isoformat()}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- openclaw sync
def sync_to_openclaw(target: str) -> list[str]:
    """Copy workspace files (persona, memory, skills) into an OpenClaw workspace."""
    dst = Path(target).expanduser()
    dst.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in CORE_FILES:
        src = ws_path(name)
        if src.exists():
            shutil.copy2(src, dst / name)
            copied.append(name)
    for folder in ("skills", "memory"):
        src = ws_path(folder)
        if src.exists():
            shutil.copytree(src, dst / folder, dirs_exist_ok=True)
            copied.append(f"{folder}/")
    return copied
