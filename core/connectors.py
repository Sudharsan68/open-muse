"""Connectors: pluggable integrations that give the agent tools.

To add a connector, subclass Connector, declare `fields` (shown in Settings)
and `tools()`, then add it to REGISTRY at the bottom of this file.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import requests

TIMEOUT = 20
UA = {"User-Agent": "openclaw-harness/0.1"}


def _tool(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required or []},
        },
    }


def _html_to_text(html: str, limit: int = 12000) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        tag.decompose()
    text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    return text[:limit]


class Connector:
    key = ""
    label = ""
    description = ""
    icon = "🔌"
    # each field: {"name", "label", "type": "text"|"secret"|"textarea", "help"}
    fields: list[dict] = []
    # tool names that act on the outside world and so need the user's approval
    sensitive: set[str] = set()
    # providers this connector can use instead of its fields ("Sign in with …", see core/accounts.py)
    sso: list[str] = []

    def __init__(self, cfg: dict):
        self.cfg = cfg or {}

    def sensitive_tools(self) -> set[str]:
        return set(self.sensitive)

    def sign_in(self) -> str:
        """The provider this connector signs in with, or "" to use its fields (password / token / URL).
        cfg["sign_in"] picks one explicitly ("manual" = fields); otherwise the first signed-in provider."""
        from . import accounts

        choice = self.cfg.get("sign_in", "")
        if choice == "manual":
            return ""
        if choice in self.sso:
            return choice
        return next((p for p in self.sso if accounts.account(p)), "")

    def tools(self) -> list[tuple[dict, Callable[..., str]]]:
        return []

    def test(self) -> str:
        return "OK (no test for this connector)"


# --------------------------------------------------------------------- web
class WebConnector(Connector):
    key = "web"
    label = "Web browser"
    description = "Fetch any URL and read it as text."
    icon = "🌐"

    def fetch(self, url: str) -> str:
        r = requests.get(url, headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
        if "html" in r.headers.get("content-type", ""):
            return _html_to_text(r.text)
        return r.text[:12000]

    def tools(self):
        return [(_tool("web_fetch", "Fetch a web page and return its readable text.",
                       {"url": {"type": "string"}}, ["url"]), self.fetch)]


# --------------------------------------------------------------- web search
class TavilyConnector(Connector):
    key = "tavily"
    label = "Web search (Tavily)"
    description = "Optional: higher-quality results for the built-in web_search and job_search (free key at tavily.com)."
    icon = "🔎"
    fields = [{"name": "api_key", "label": "Tavily API key", "type": "secret"}]

    def search(self, query: str, max_results: int = 5) -> str:
        r = requests.post("https://api.tavily.com/search", timeout=TIMEOUT, json={
            "api_key": self.cfg.get("api_key"), "query": query, "max_results": max_results,
        })
        r.raise_for_status()
        res = r.json().get("results", [])
        return "\n\n".join(f"{x['title']}\n{x['url']}\n{x.get('content','')}" for x in res) or "No results."

    def test(self):
        return self.search("OpenClaw", 1)[:200]


# ------------------------------------------------------------------ github
class GitHubConnector(Connector):
    key = "github"
    label = "GitHub"
    description = "Search repos/issues and read files. Sign in with GitHub, or paste a personal access token."
    icon = "🐙"
    fields = [{"name": "token", "label": "Personal access token", "type": "secret"}]
    sso = ["github"]

    def _token(self) -> str:
        from . import accounts

        return accounts.token("github") if self.sign_in() else self.cfg.get("token", "")

    def _get(self, path: str, **params) -> Any:
        h = {**UA, "Accept": "application/vnd.github+json"}
        if tok := self._token():
            h["Authorization"] = f"Bearer {tok}"
        r = requests.get(f"https://api.github.com{path}", headers=h, params=params, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    def search_repos(self, query: str) -> str:
        items = self._get("/search/repositories", q=query, per_page=8)["items"]
        return "\n".join(f"{i['full_name']} ★{i['stargazers_count']} — {i['description']}" for i in items)

    def search_issues(self, query: str) -> str:
        items = self._get("/search/issues", q=query, per_page=8)["items"]
        return "\n".join(f"[{i['state']}] {i['title']} — {i['html_url']}" for i in items)

    def read_file(self, repo: str, path: str, ref: str = "") -> str:
        import base64

        params = {"ref": ref} if ref else {}
        data = self._get(f"/repos/{repo}/contents/{path}", **params)
        if isinstance(data, list):
            return "\n".join(f"{d['type']}: {d['path']}" for d in data)
        return base64.b64decode(data["content"]).decode("utf-8", errors="replace")[:15000]

    def tools(self):
        return [
            (_tool("github_search_repos", "Search GitHub repositories.", {"query": {"type": "string"}}, ["query"]),
             self.search_repos),
            (_tool("github_search_issues", "Search GitHub issues and PRs (GitHub search syntax).",
                   {"query": {"type": "string"}}, ["query"]), self.search_issues),
            (_tool("github_read_file", "Read a file or list a directory in a repo.",
                   {"repo": {"type": "string", "description": "owner/name"}, "path": {"type": "string"},
                    "ref": {"type": "string"}}, ["repo", "path"]), self.read_file),
        ]

    def test(self):
        return "Authenticated as " + self._get("/user")["login"] if self._token() else "Not signed in"


# ------------------------------------------------------------------ notion
class NotionConnector(Connector):
    key = "notion"
    label = "Notion"
    description = "Search and read pages shared with your Notion integration."
    icon = "📓"
    fields = [{"name": "token", "label": "Internal integration secret", "type": "secret"}]

    def _h(self):
        return {"Authorization": f"Bearer {self.cfg.get('token')}", "Notion-Version": "2022-06-28"}

    def search(self, query: str) -> str:
        r = requests.post("https://api.notion.com/v1/search", headers=self._h(), timeout=TIMEOUT,
                          json={"query": query, "page_size": 10})
        r.raise_for_status()
        out = []
        for p in r.json()["results"]:
            title = ""
            for prop in p.get("properties", {}).values():
                if prop.get("type") == "title" and prop["title"]:
                    title = prop["title"][0]["plain_text"]
            out.append(f"{p['id']} — {title or p['object']} — {p.get('url','')}")
        return "\n".join(out) or "No results."

    def read_page(self, page_id: str) -> str:
        r = requests.get(f"https://api.notion.com/v1/blocks/{page_id}/children?page_size=100",
                         headers=self._h(), timeout=TIMEOUT)
        r.raise_for_status()
        lines = []
        for b in r.json()["results"]:
            rich = b.get(b["type"], {}).get("rich_text", [])
            if rich:
                lines.append("".join(t["plain_text"] for t in rich))
        return "\n".join(lines)[:15000]

    def tools(self):
        return [
            (_tool("notion_search", "Search Notion pages.", {"query": {"type": "string"}}, ["query"]), self.search),
            (_tool("notion_read_page", "Read a Notion page's text.", {"page_id": {"type": "string"}},
                   ["page_id"]), self.read_page),
        ]

    def test(self):
        return self.search("")[:200]


# ------------------------------------------------------------ local folder
class LocalFolderConnector(Connector):
    key = "local_folder"
    label = "Local folder"
    description = "Read-only access to one folder on this computer."
    icon = "📁"
    fields = [{"name": "path", "label": "Folder path", "type": "text"}]

    def _root(self) -> Path:
        return Path(self.cfg.get("path", "")).expanduser().resolve()

    def _safe(self, rel: str) -> Path:
        root = self._root()
        p = (root / rel).resolve()
        if root != p and root not in p.parents:
            raise ValueError("Path is outside the connected folder.")
        return p

    def list_files(self, subdir: str = "") -> str:
        base = self._safe(subdir)
        items = sorted(base.rglob("*"))[:300]
        return "\n".join(str(p.relative_to(self._root())) for p in items if p.is_file())

    def read(self, path: str) -> str:
        p = self._safe(path)
        if p.suffix.lower() in (".pdf", ".docx", ".html"):
            from .knowledge import extract_text
            return extract_text(p.name, p.read_bytes())[:15000]
        return p.read_text("utf-8", errors="replace")[:15000]

    def tools(self):
        return [
            (_tool("folder_list", "List files in the connected local folder.", {"subdir": {"type": "string"}}),
             self.list_files),
            (_tool("folder_read", "Read a file (txt, md, pdf, docx...) from the connected folder.",
                   {"path": {"type": "string"}}, ["path"]), self.read),
        ]

    def test(self):
        root = self._root()
        return f"{root} — {sum(1 for p in root.rglob('*') if p.is_file())} files" if root.is_dir() else "Folder not found"


# --------------------------------------------------------------------- rss
class RSSConnector(Connector):
    key = "rss"
    label = "RSS / job feeds"
    description = "Read RSS or Atom feeds (news, blogs, job boards)."
    icon = "📰"
    fields = [{"name": "feeds", "label": "Feed URLs (one per line)", "type": "textarea"}]

    def read_feeds(self, limit: int = 10) -> str:
        import feedparser

        out = []
        for url in [u.strip() for u in self.cfg.get("feeds", "").splitlines() if u.strip()]:
            feed = feedparser.parse(url)
            out.append(f"## {feed.feed.get('title', url)}")
            for e in feed.entries[:limit]:
                out.append(f"- {e.get('title')} — {e.get('link')}")
        return "\n".join(out) or "No feeds configured."

    def tools(self):
        return [(_tool("rss_read", "Read latest items from the configured feeds.", {"limit": {"type": "integer"}}),
                 self.read_feeds)]

    def test(self):
        return self.read_feeds(2)[:300]


# ------------------------------------------------------------ custom http
class HTTPConnector(Connector):
    key = "http"
    label = "Custom HTTP API"
    description = "Turn any REST endpoint / webhook (n8n, Zapier, your own API) into a tool."
    icon = "🛠️"
    fields = [
        {"name": "tool_name", "label": "Tool name (e.g. create_ticket)", "type": "text"},
        {"name": "tool_description", "label": "What it does (shown to the model)", "type": "text"},
        {"name": "url", "label": "Endpoint URL", "type": "text"},
        {"name": "method", "label": "Method (GET/POST)", "type": "text"},
        {"name": "headers", "label": "Headers JSON (e.g. auth)", "type": "secret"},
    ]

    def _name(self) -> str:
        return (self.cfg.get("tool_name") or "custom_http").strip().replace(" ", "_")

    def sensitive_tools(self) -> set[str]:
        return set() if (self.cfg.get("method") or "POST").upper() == "GET" else {self._name()}

    def call(self, payload: str = "{}") -> str:
        try:
            body = json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            body = {"input": payload}
        headers = {**UA, **json.loads(self.cfg.get("headers") or "{}")}
        method = (self.cfg.get("method") or "POST").upper()
        if method == "GET":
            r = requests.get(self.cfg["url"], params=body, headers=headers, timeout=TIMEOUT)
        else:
            r = requests.request(method, self.cfg["url"], json=body, headers=headers, timeout=TIMEOUT)
        return f"HTTP {r.status_code}\n{r.text[:8000]}"

    def tools(self):
        return [(_tool(self._name(), self.cfg.get("tool_description") or "Call the custom HTTP API.",
                       {"payload": {"type": "string", "description": "JSON body / query params"}}), self.call)]


# ------------------------------------------------------------------ email
class EmailConnector(Connector):
    key = "email"
    label = "Email"
    description = "Read your inbox and send email. Sign in with Google or Microsoft — or use IMAP/SMTP with an app password."
    icon = "✉️"
    fields = [
        {"name": "address", "label": "Email address", "type": "text"},
        {"name": "password", "label": "Password / App password", "type": "secret"},
        {"name": "imap_host", "label": "IMAP host (e.g. imap.gmail.com)", "type": "text"},
        {"name": "smtp_host", "label": "SMTP host (e.g. smtp.gmail.com)", "type": "text"},
        {"name": "smtp_port", "label": "SMTP port (587)", "type": "text"},
    ]
    sensitive = {"email_send"}
    sso = ["google", "microsoft"]

    def _sso(self) -> tuple[str, str, dict] | None:
        """(address, access token, hosts) when signed in with a provider, else None."""
        from . import accounts

        if not (prov := self.sign_in()):
            return None
        tok = accounts.token(prov)
        addr = (accounts.account(prov) or {}).get("email") or self.cfg.get("address", "")
        return addr, tok, accounts.MAIL_HOSTS[prov]

    def _address(self) -> str:
        sso = self._sso()
        return sso[0] if sso else self.cfg["address"]

    def _imap(self):
        import imaplib

        from .accounts import xoauth2

        if sso := self._sso():
            addr, tok, hosts = sso
            m = imaplib.IMAP4_SSL(hosts["imap"])
            m.authenticate("XOAUTH2", lambda _: xoauth2(addr, tok).encode())
        else:
            m = imaplib.IMAP4_SSL(self.cfg.get("imap_host") or "imap.gmail.com")
            m.login(self.cfg["address"], self.cfg["password"])
        m.select("INBOX", readonly=True)
        return m

    def _smtp_login(self, s) -> None:
        import base64

        from .accounts import xoauth2

        if sso := self._sso():
            addr, tok, _ = sso
            code, resp = s.docmd("AUTH", "XOAUTH2 " + base64.b64encode(xoauth2(addr, tok).encode()).decode())
            if code != 235:
                raise RuntimeError(f"The mail server refused the sign-in ({code}): {resp.decode(errors='replace')}")
        else:
            s.login(self.cfg["address"], self.cfg["password"])

    @staticmethod
    def _hdr(value) -> str:
        from email.header import decode_header, make_header

        try:
            return str(make_header(decode_header(value or "")))
        except Exception:
            return str(value or "")

    def list_emails(self, limit: int = 10, unread_only: bool = False, search: str = "") -> str:
        import email

        m = self._imap()
        try:
            crit = ["UNSEEN" if unread_only else "ALL"]
            if search:
                crit += ["TEXT", '"' + search.replace('"', "") + '"']
            _, data = m.search(None, *crit)
            ids = data[0].split()[-int(limit):][::-1]
            out = []
            for i in ids:
                _, d = m.fetch(i, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
                msg = email.message_from_bytes(d[0][1])
                out.append(f"[{i.decode()}] {msg['Date']} | {self._hdr(msg['From'])} | {self._hdr(msg['Subject'])}")
            return "\n".join(out) or "No emails."
        finally:
            m.logout()

    def read_email(self, email_id: str) -> str:
        import email

        m = self._imap()
        try:
            _, d = m.fetch(str(email_id).encode(), "(BODY.PEEK[])")
            msg = email.message_from_bytes(d[0][1])
        finally:
            m.logout()
        body, html = "", ""
        for part in msg.walk():
            ctype = part.get_content_type()
            if part.get_content_maintype() == "multipart" or part.get_filename():
                continue
            payload = (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", "replace")
            if ctype == "text/plain" and not body:
                body = payload
            elif ctype == "text/html" and not html:
                html = payload
        text = body or (_html_to_text(html) if html else "")
        return (f"From: {self._hdr(msg['From'])}\nTo: {self._hdr(msg['To'])}\nDate: {msg['Date']}\n"
                f"Subject: {self._hdr(msg['Subject'])}\n\n{text[:10000]}")

    def send_email(self, to: str, subject: str, body: str, attachments: list | None = None) -> str:
        import mimetypes
        import smtplib
        from email.message import EmailMessage

        from .web import resolve_document

        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self._address(), to, subject
        msg.set_content(body)
        names = []
        for a in attachments or []:
            path = resolve_document(str(a))
            ctype = (mimetypes.guess_type(path.name)[0] or "application/octet-stream").split("/")
            msg.add_attachment(path.read_bytes(), maintype=ctype[0], subtype=ctype[1], filename=path.name)
            names.append(path.name)
        sso = self._sso()
        host, port = ((sso[2]["smtp"], sso[2]["port"]) if sso else
                      (self.cfg.get("smtp_host") or "smtp.gmail.com", int(self.cfg.get("smtp_port") or 587)))
        with smtplib.SMTP(host, port, timeout=TIMEOUT) as s:
            s.ehlo()
            s.starttls()
            s.ehlo()
            self._smtp_login(s)
            s.send_message(msg)
        return f"Handed to the mail server for {to}" + (f" with {', '.join(names)}" if names else "") + (
            ". Sent is not delivered: check email_list later for bounces or replies.")

    def tools(self):
        return [
            (_tool("email_list", "List recent emails (newest first).",
                   {"limit": {"type": "integer"}, "unread_only": {"type": "boolean"}, "search": {"type": "string"}}),
             self.list_emails),
            (_tool("email_read", "Read one email by the id shown in email_list.", {"email_id": {"type": "string"}},
                   ["email_id"]), self.read_email),
            (_tool("email_send", "Send an email, optionally attaching the user's documents by file name "
                                 "(e.g. a tailored resume). Requires the user's approval.",
                   {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"},
                    "attachments": {"type": "array", "items": {"type": "string"}}},
                   ["to", "subject", "body"]), self.send_email),
        ]

    def test(self):
        m = self._imap()
        try:
            _, data = m.search(None, "ALL")
            return f"Connected — {len(data[0].split())} emails in INBOX"
        finally:
            m.logout()


# --------------------------------------------------------------- calendar
class CalendarConnector(Connector):
    key = "calendar"
    label = "Calendar"
    description = "Read your calendar. Sign in with Google or Microsoft — or paste a secret iCal (.ics) address."
    icon = "📅"
    fields = [{"name": "ics_urls", "label": "iCal URLs (one per line)", "type": "textarea"}]
    sso = ["google", "microsoft"]

    def _sso_events(self, prov: str, start, end) -> list[tuple[str, str, str, str]]:
        import datetime as dt

        from . import accounts

        rows = []
        if prov == "google":
            r = requests.get("https://www.googleapis.com/calendar/v3/calendars/primary/events", timeout=TIMEOUT,
                             headers={"Authorization": f"Bearer {accounts.token('google')}"},
                             params={"timeMin": start.astimezone().isoformat(), "timeMax": end.astimezone().isoformat(),
                                     "singleEvents": "true", "orderBy": "startTime", "maxResults": 100})
            r.raise_for_status()
            for ev in r.json().get("items", []):
                s = ev.get("start", {})
                if "dateTime" in s:
                    when = dt.datetime.fromisoformat(s["dateTime"].replace("Z", "+00:00")).astimezone()
                    label = f"{when:%a %d %b %H:%M}"
                else:
                    when = dt.date.fromisoformat(s.get("date", "1970-01-01"))
                    label = f"{when:%a %d %b} (all day)"
                rows.append((str(when), label, ev.get("summary", ""), ev.get("location", "")))
        else:
            r = requests.get("https://graph.microsoft.com/v1.0/me/calendarView", timeout=TIMEOUT,
                             headers={"Authorization": f"Bearer {accounts.token('microsoft', 'graph')}",
                                      "Prefer": 'outlook.timezone="UTC"'},
                             params={"startDateTime": start.astimezone(dt.timezone.utc).isoformat(),
                                     "endDateTime": end.astimezone(dt.timezone.utc).isoformat(),
                                     "$orderby": "start/dateTime", "$top": 100})
            r.raise_for_status()
            for ev in r.json().get("value", []):
                when = dt.datetime.fromisoformat(ev["start"]["dateTime"][:19]).replace(
                    tzinfo=dt.timezone.utc).astimezone()
                label = f"{when:%a %d %b}" + (" (all day)" if ev.get("isAllDay") else f" {when:%H:%M}")
                rows.append((str(when), label, ev.get("subject", ""), (ev.get("location") or {}).get("displayName", "")))
        return rows

    def events(self, days: int = 7, days_back: int = 0) -> str:
        import datetime as dt

        import icalendar
        import recurring_ical_events

        start = dt.datetime.now() - dt.timedelta(days=days_back)
        end = dt.datetime.now() + dt.timedelta(days=days)
        rows = self._sso_events(prov, start, end) if (prov := self.sign_in()) else []
        for url in [u.strip() for u in self.cfg.get("ics_urls", "").splitlines() if u.strip()] if not prov else []:
            cal = icalendar.Calendar.from_ical(requests.get(url, headers=UA, timeout=TIMEOUT).content)
            for ev in recurring_ical_events.of(cal).between(start, end):
                when = ev.get("DTSTART").dt
                rows.append((str(when), f"{when:%a %d %b %H:%M}" if hasattr(when, "hour") else f"{when:%a %d %b} (all day)",
                             str(ev.get("SUMMARY", "")), str(ev.get("LOCATION", ""))))
        rows.sort()
        return "\n".join(f"{r[1]} — {r[2]}" + (f" @ {r[3]}" if r[3] else "") for r in rows) or "No events."

    def tools(self):
        return [(_tool("calendar_events", "List calendar events in the next N days.",
                       {"days": {"type": "integer"}, "days_back": {"type": "integer"}}), self.events)]

    def test(self):
        return self.events(7)[:300]


REGISTRY: dict[str, type[Connector]] = {
    c.key: c
    for c in [EmailConnector, CalendarConnector, TavilyConnector, GitHubConnector,
              NotionConnector, LocalFolderConnector, RSSConnector, HTTPConnector]
}


def enabled_connectors(settings: dict) -> list[Connector]:
    out = []
    for key, cfg in settings.get("connectors", {}).items():
        if cfg.get("enabled") and key in REGISTRY:
            out.append(REGISTRY[key](cfg))
    return out
