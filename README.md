# OpenClaw Harness

A local, Muse-style personal agent around [OpenClaw](../openclaw) with a Claude-style UI.
It doesn't just chat — it acts: uses your apps, keeps trackers, works in the background, and asks before
anything sensitive.

## Muse abilities → what's here

| Muse | Harness |
|---|---|
| Does things, not just chat | tool-calling agent over connectors (email, calendar, GitHub, Notion, folder, feeds, any HTTP API) |
| Opens its own browser and uses websites | built-in `web_search` (no key), `web_fetch`, `job_search` and a Playwright browser (`browser_open/click/type/…`); clicks that submit/apply/buy need approval; "Show the browser window" lets you watch and log in |
| Asks approval before sending / buying | ✋ approval card in chat; mode + "always allow" list in Settings → Approvals |
| Activity log of completed and planned steps | **Activity** page |
| Keeps working when the app is closed, contacts you on change | **Tasks** (scheduler thread) → **Inbox**, `NO_CHANGE` runs stay silent |
| Sub-agents in parallel | `run_subagents` tool (up to 4 helpers) |
| Active Memory | learns lasting facts after each reply → MEMORY.md (toggle in Settings → Agent) |
| Active Focus | tool errors go back to the model with "try a different approach"; rules in AGENTS.md |
| Custom trackers / dashboards | **Trackers** page (`tracker_add`): expenses, calories, job applications… with charts |
| Spaces | **Spaces** — per-space instructions and chats |
| Name your Muse | IDENTITY.md |
| Voice | 🎤 in the chat box (transcribed with the provider's `/audio/transcriptions`) |
| Credentials hidden from the agent | connector keys stay in `data/settings.json`; the model only sees tool names |
| Connect / revoke each service | **Connectors** page toggles |

```
harness/
├── app.py                  Streamlit UI (Chat · Spaces · Knowledge · Trackers · Tasks · Inbox · Activity · …)
├── core/
│   ├── agent.py            streaming tool loop, approvals, sub-agents, active memory
│   ├── runner.py           background runs: every chat keeps working when you leave the page
│   ├── documents.py        tailored resumes / cover letters as PDF or DOCX
│   ├── scheduler.py        background tasks → inbox
│   ├── store.py            conversations, spaces, inbox, activity log
│   ├── trackers.py         tracker tables
│   ├── workspace.py        SOUL/MEMORY/skills loading, system prompt, sync → OpenClaw
│   ├── knowledge.py        PDF/DOCX/TXT extraction, chunking, BM25 search
│   ├── connectors.py       Email, Calendar, Web, Tavily, GitHub, Notion, Local folder, RSS, Custom HTTP
│   └── config.py           settings in data/settings.json
├── workspace/              ← same layout as ~/.openclaw/workspace
│   ├── SOUL.md             persona, tone, boundaries
│   ├── IDENTITY.md         name / vibe / emoji
│   ├── USER.md             who you are
│   ├── AGENTS.md           operating rules
│   ├── MEMORY.md           curated long-term memory
│   ├── memory/YYYY-MM-DD.md  daily notes
│   └── skills/<name>/SKILL.md
└── data/                   settings.json (API keys) + knowledge/ (uploads) — git-ignored
```

## Run

```powershell
cd harness
.\run.ps1          # creates .venv, installs deps, opens http://localhost:8501
```

## OpenClaw is the agent core (Settings → Profile → Where should chats run?)

```
UI (you type) ──► harness ──► OpenClaw gateway  POST /v1/chat/completions  model "openclaw/default"
                                │  OpenClaw runs the turn: model calls with YOUR keys from Settings → Models,
                                │  its own tools (web_search, web_fetch, memory, skills, sub-agents, planning),
                                │  model fallbacks, one session per chat (user = "harness:<chat id>")
                    ◄── tool call (browser_*, job_search, create_document, trackers, email…)
  harness runs it (approval card + screenshot in the chat when it submits/sends/buys) ──► result ──► OpenClaw
```

What the harness writes into `~/.openclaw/openclaw.json` (on every settings save; other keys are untouched):

| OpenClaw key | From the harness |
|---|---|
| `models.providers.harness-*` | each model + API key in **Models & API keys** (OpenAI-compatible) |
| `agents.defaults.model` | active model = primary, the others = fallbacks; fast model = `utilityModel` |
| `agents.defaults.workspace` | this `workspace/` folder — persona, MEMORY.md and skills are shared, nothing to sync |
| `gateway.*` | loopback, port from the Gateway URL, a generated token, chat-completions endpoint on |
| `tools.deny: ["browser"]` | OpenClaw uses the harness browser (approvals, screenshots, your logins) instead |

The harness starts `openclaw gateway run` itself (log: `data/openclaw-gateway.log`); Settings → OpenClaw shows
its status with Start/Stop/Test. **Direct** is still there: the harness runs its own loop against the model API.

### OpenClaw install (once)

Needs Node.js 24.16 or newer:

```powershell
npm install -g openclaw@latest --allow-scripts=esbuild,protobufjs,openclaw
```

No `openclaw onboard` needed — the harness writes the config.

## Agent tools

| Tool | Purpose |
|---|---|
| `search_knowledge`, `read_document` | uploaded PDFs/DOCX/notes |
| `load_skill`, `create_skill` | progressive-disclosure skills in `workspace/skills/` |
| `remember` | daily log; `long_term=true` also appends to MEMORY.md |
| connector tools | `web_fetch`, `web_search`, `github_*`, `notion_*`, `folder_*`, `rss_read`, custom HTTP |

## Add a connector

Subclass `Connector` in `core/connectors.py`, declare `fields` (rendered in the UI) and `tools()`,
then add it to `REGISTRY`. It shows up on the Connectors page automatically.

## Database (PostgreSQL)

Chats (sessions + messages), spaces, trackers, tasks, inbox, activity and document search are stored in a
local PostgreSQL 17 running in Docker (`docker-compose.yml`, bound to 127.0.0.1:5432, data in the
`harness-pgdata` volume). `run.ps1` starts it; the app also offers a **Start local database** button.
Settings and API keys stay in `data/settings.json`. Use another server with `HARNESS_DATABASE_URL` or
Settings → Database. Older JSON data is imported automatically on first start (files renamed `*.imported`).

## Sessions

- Every chat has its own URL (`?s=<id>`) — reloads and bookmarks reopen it.
- **Chats** page: search titles and message text, filter All / Starred / Scheduled / Archived,
  multi-select to archive, restore or delete, per-chat rename / star / export.
- Chat menu (⋯): star, archive, export Markdown or JSON, rename, move to a space, delete.
