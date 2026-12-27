"""The agent's own web abilities: search (no API key), page reading, job search and a real browser.

The browser is one Chromium with a persistent profile (data/browser-profile), so logins you make in its
window are remembered. It is driven from a single asyncio loop: every task (a chat, a background job, a
sub-agent) works in its own tab, tabs run at the same time, and steps within one tab run in order.

"Hidden" means the window sits off-screen, not headless: showing it (to log in or take over) only moves the
window onto the screen, so no tab — and no half-filled form in another job — is lost.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
import time
import types
import uuid
from concurrent.futures import Future
from pathlib import Path
from urllib.parse import quote_plus

import requests

from .config import DATA_DIR

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36"}
TIMEOUT = 20
# logins persist here; HARNESS_BROWSER_PROFILE lets a second copy of the app (e.g. a test run) use its own
PROFILE_DIR = Path(os.environ.get("HARNESS_BROWSER_PROFILE") or DATA_DIR / "browser-profile")
SHOT_DIR = DATA_DIR / "browser-shots"


# ------------------------------------------------------------------ search
def search(query: str, max_results: int = 8, tavily_key: str = "") -> list[dict]:
    """[{title, url, snippet}] — Tavily when a key is set, otherwise keyless search engines."""
    if tavily_key:
        r = requests.post("https://api.tavily.com/search", timeout=TIMEOUT,
                          json={"api_key": tavily_key, "query": query, "max_results": max_results})
        r.raise_for_status()
        return [{"title": x["title"], "url": x["url"], "snippet": x.get("content", "")} for x in r.json()["results"]]
    from ddgs import DDGS

    last = None
    for backend in ("bing", "yahoo", "duckduckgo", "brave"):
        try:
            hits = DDGS().text(query, max_results=max_results, backend=backend)
        except Exception as e:  # engine refused / no results → try the next one
            last = e
            continue
        out = [{"title": h.get("title", ""), "url": h.get("href", ""), "snippet": h.get("body", "")}
               for h in hits if str(h.get("href", "")).startswith("http")]
        if out:
            return out
    if last:
        raise RuntimeError(f"Web search failed: {last}")
    return []


def format_results(results: list[dict]) -> str:
    return "\n\n".join(f"{i + 1}. {r['title']}\n{r['url']}\n{r['snippet'][:300]}" for i, r in enumerate(results)) \
        or "No results."


def fetch(url: str, max_chars: int = 12000) -> str:
    from bs4 import BeautifulSoup

    r = requests.get(url, headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    if "html" not in r.headers.get("content-type", ""):
        return r.text[:max_chars]
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    title = soup.title.get_text(strip=True) if soup.title else ""
    text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    if len(text) < 400:
        text += "\n\n(Very little text — the page probably needs JavaScript or a login. Try browser_open.)"
    return f"# {title}\n{url}\n\n{text[:max_chars]}"


# ------------------------------------------------------------------ jobs
JOB_SITES = {  # boards reached through web search (LinkedIn is read directly in the browser)
    "Naukri": "site:naukri.com",
    "Wellfound": "site:wellfound.com/jobs",
    "Instahyre": "site:instahyre.com",
    "Indeed": "site:indeed.com",
}
LINKEDIN_JS = """() => {
  const seen = new Set(), out = [];
  for (const li of document.querySelectorAll('ul.jobs-search__results-list > li')) {
    const q = s => (li.querySelector(s)?.innerText || '').trim();
    const a = li.querySelector('a.base-card__full-link, a[href*="/jobs/view/"]');
    const url = a ? a.href.split('?')[0] : '';
    if (!url || seen.has(url)) continue; seen.add(url);
    out.push({title: q('.base-search-card__title'), company: q('.base-search-card__subtitle'),
              location: q('.job-search-card__location'), posted: li.querySelector('time')?.getAttribute('datetime') || '',
              url});
  }
  return out;
}"""


async def _linkedin(page, query, location, remote, days):
    params = f"keywords={quote_plus(query)}&location={quote_plus(location or 'Worldwide')}"
    if remote:
        params += "&f_WT=2"
    if days:
        params += f"&f_TPR=r{int(days) * 86400}"
    await page.goto(f"https://www.linkedin.com/jobs/search?{params}", wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(2500)
    jobs = await page.evaluate(LINKEDIN_JS)
    try:
        shot = await _shot(page)
    except Exception:
        shot = ""
    return jobs, {"screenshot": shot, "url": page.url, "title": await page.title()}


def job_search(query: str, location: str = "", remote: bool = False, sites: list[str] | None = None,
               limit: int = 25, tavily_key: str = "", use_browser: bool = True, visible: bool = False,
               posted_within_days: int = 0) -> str:
    """Live postings: LinkedIn (public search, via the browser) + other boards via web search + Remotive."""
    from concurrent.futures import ThreadPoolExecutor

    wanted = sites or ["LinkedIn", *JOB_SITES]
    where = " ".join(x for x in [location, "remote" if remote else ""] if x)
    rows, errors, view = [], [], {}
    tab = current_tab()  # worker threads below don't inherit the caller's tab

    def board(site):
        hits = search(f"{JOB_SITES[site]} {query} {where}".strip(), 8, tavily_key)
        return [(site, h["title"], h["url"], h["snippet"][:200]) for h in hits]

    def linkedin():
        b = browser(visible)
        jobs, shot = b.call(_linkedin, query, location, remote, posted_within_days, tab=tab)
        if not jobs:  # LinkedIn sometimes serves a sign-in wall first; one retry usually gets the list
            jobs, shot = b.call(_linkedin, query, location, remote, posted_within_days, tab=tab)
        view.update(shot)
        return [("LinkedIn", f"{j['title']} — {j['company']}", j["url"],
                 f"{j['location']} · posted {j['posted']}") for j in jobs]

    def remotive():
        words = [w for w in re.findall(r"[a-z0-9+#]+", query.lower()) if len(w) > 2]
        jobs = requests.get("https://remotive.com/api/remote-jobs", params={"search": query, "limit": 50},
                            timeout=TIMEOUT).json().get("jobs", [])
        return [("Remotive", f"{j['title']} — {j['company_name']}", j["url"],
                 f"Remote ({j.get('candidate_required_location', '')}) · posted {j.get('publication_date', '')[:10]}")
                for j in jobs if any(w in j["title"].lower() for w in words)]

    jobs = {}
    if "LinkedIn" in wanted and use_browser:
        jobs["LinkedIn"] = linkedin
    for site in wanted:
        if site in JOB_SITES:
            jobs[site] = lambda site=site: board(site)
    if remote or "remote" in location.lower():
        jobs["Remotive"] = remotive
    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = {name: ex.submit(fn) for name, fn in jobs.items()}
        for name, fut in futures.items():
            try:
                rows += fut.result(timeout=120)
            except Exception as e:
                errors.append(f"{name}: {str(e)[:120]}")

    def is_posting(url: str) -> bool:  # drop ads and search/category pages, keep single postings
        if "bing.com/aclick" in url:
            return False
        if "naukri.com" in url:
            return "job-listings" in url
        if "indeed." in url:
            return "viewjob" in url or bool(re.search(r"[?&]jk=", url))
        if "instahyre.com" in url:
            return "/job-" in url
        return True

    by_source: dict[str, list] = {}
    seen = set()
    for r in rows:
        if r[2] not in seen and is_posting(r[2]):
            seen.add(r[2])
            by_source.setdefault(r[0], []).append(r)
    uniq = []  # round-robin so every board is represented
    while len(uniq) < limit and any(by_source.values()):
        for src in list(by_source):
            if by_source[src] and len(uniq) < limit:
                uniq.append(by_source[src].pop(0))
    out = "\n\n".join(f"{i + 1}. [{src}] {title}\n{url}\n{snip}" for i, (src, title, url, snip) in enumerate(uniq))
    if not out:
        out = "No postings found. Try a broader title or another location."
    if errors:
        out += "\n\n(Some sources failed: " + "; ".join(errors) + ")"
    out += "\n\nRead a posting with web_fetch, or browser_open for LinkedIn/JavaScript pages."
    return {"text": out, **view} if view.get("screenshot") else out


# ------------------------------------------------------------------ browser
SNAPSHOT_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const clean = t => (t || '').trim().replace(/\s+/g, ' ');
  document.querySelectorAll('[data-hx]').forEach(e => e.removeAttribute('data-hx'));
  const sel = 'a[href], button, input:not([type=hidden]), textarea, select, [role=button], [role=link], [role=tab], '
            + '[role=checkbox], [role=radio], [role=combobox], [role=option], [role=switch], [contenteditable=true]';
  const items = []; let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const tag = el.tagName.toLowerCase(), type = (el.type || '').toLowerCase();
    const isFile = tag === 'input' && type === 'file';   // file inputs are usually hidden behind a styled button
    if ((!isFile && !vis(el)) || i >= 200) continue;
    el.setAttribute('data-hx', String(++i));
    const field = ['input', 'textarea', 'select'].includes(tag);
    let label = field
      ? clean((el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute('aria-label')
              || el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name'))
      : clean(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || el.value);
    label = label.slice(0, 90);
    let kind = tag === 'input' ? 'input[' + (type || 'text') + ']' : tag;
    if (tag === 'a') kind = 'link';
    if (el.getAttribute('role') && tag !== 'a' && tag !== 'button') kind = el.getAttribute('role');
    let extra = '';
    if (tag === 'select') {
      const opts = [...el.options].map(o => clean(o.text)).filter(Boolean);
      extra = ` = "${clean(el.selectedOptions[0] ? el.selectedOptions[0].text : '')}" options: ${opts.slice(0, 15).join(' | ')}`
              + (opts.length > 15 ? ' | …' : '');
    } else if (type === 'checkbox' || type === 'radio') {
      extra = el.checked ? ' [checked]' : ' [ ]';
    } else if (el.getAttribute('aria-checked')) {
      extra = el.getAttribute('aria-checked') === 'true' ? ' [checked]' : ' [ ]';
    } else if (isFile) {
      extra = el.files && el.files.length ? ` = "${el.files[0].name}"` : ' (empty — use browser_upload)';
    } else if (field && el.value) {
      extra = ` = "${clean(el.value).slice(0, 60)}"`;
    }
    if (el.required || el.getAttribute('aria-required') === 'true') extra += ' *required';
    if (el.disabled) extra += ' (disabled)';
    const invalid = el.getAttribute('aria-invalid') === 'true';
    if (invalid) extra += ' (invalid)';
    items.push(`[${i}] ${kind} ${label}${extra}` + (tag === 'a' && el.href ? ` → ${el.href.slice(0, 90)}` : ''));
  }
  const frames = [...document.querySelectorAll('iframe')].filter(f => vis(f) && f.src && f.getBoundingClientRect().height > 200)
                 .map(f => f.src.slice(0, 150));
  const text = (document.body ? document.body.innerText : '').replace(/\n{3,}/g, '\n\n');
  return {title: document.title, url: location.href, text, items, frames};
}
"""


# Process-wide state that must survive Streamlit reloading this module (it does when the file changes): a reload
# that forgot the running Chromium would start a second one on the same profile, which Chromium refuses.
_S = sys.modules.setdefault("_harness_web_state", types.ModuleType("_harness_web_state"))
for _k, _v in {"browser": None, "lock": threading.Lock(), "tab": threading.local(), "window_state": {},
               "force_visible": False}.items():
    if not hasattr(_S, _k):
        setattr(_S, _k, _v)
_tab = _S.tab
MAX_TABS = 8
OFFSCREEN = {"left": -32000, "top": -32000}
ONSCREEN = {"left": 80, "top": 40, "width": 1300, "height": 940}


def set_tab(key: str) -> None:
    """Every task (a chat run, a sub-agent, a scheduled task) works in its own tab of the shared browser."""
    _tab.key = key


def current_tab() -> str:
    return getattr(_tab, "key", "main")


async def _window(page, show: bool) -> None:
    """Move the page's browser window onto the screen (show) or off it (hide). The page keeps running."""
    cdp = await page.context.new_cdp_session(page)
    try:
        win = (await cdp.send("Browser.getWindowForTarget"))["windowId"]
        await cdp.send("Browser.setWindowBounds", {"windowId": win, "bounds": {"windowState": "normal"}})
        await cdp.send("Browser.setWindowBounds", {"windowId": win, "bounds": ONSCREEN if show else OFFSCREEN})
    finally:
        await cdp.detach()
    if show:
        await page.bring_to_front()


class _Browser:
    def __init__(self, visible: bool, profile: Path):
        self.visible = visible
        self.profile = profile
        self.note = ""          # told to the agent once, e.g. "using a temporary profile"
        self.loop = asyncio.new_event_loop()
        self.ready: Future = Future()
        self.pages: dict = {}   # tab key → page, least recently used first
        self.locks: dict = {}   # tab key → asyncio.Lock: one step at a time per tab
        self.thread = threading.Thread(target=self._run, name="harness-browser", daemon=True)
        self.thread.start()
        self.ready.result(timeout=90)

    @property
    def alive(self) -> bool:
        return self.thread.is_alive() and not self.loop.is_closed()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._start())
        except Exception as e:
            self.ready.set_exception(e)
            return
        self.ready.set_result(True)
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()

    async def _start(self):
        from playwright.async_api import async_playwright

        self.pw = await async_playwright().start()
        pos = [] if self.visible else [f"--window-position={OFFSCREEN['left']},{OFFSCREEN['top']}"]
        self.ctx = await self.pw.chromium.launch_persistent_context(
            str(self.profile), headless=False, args=pos,
            viewport={"width": 1280, "height": 860}, user_agent=UA["User-Agent"])
        self.first = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        self.pages["main"] = self.first
        if not self.visible:
            try:
                await _window(self.first, False)
            except Exception:
                pass

    async def _page(self, tab: str):
        page = self.pages.pop(tab, None)
        if page is None or page.is_closed():
            if tab == "main" and not self.first.is_closed():
                page = self.first
            else:
                page = await self.ctx.new_page()
                if not self.visible:  # a new tab may open a new window: keep it off-screen too
                    try:
                        await _window(page, False)
                    except Exception:
                        pass
        self.pages[tab] = page  # re-inserted last = most recently used
        idle = [k for k in self.pages if k != tab and not (self.locks.get(k) and self.locks[k].locked())]
        while len(self.pages) > MAX_TABS and idle:  # close the oldest tab that isn't mid-step
            old_key = idle.pop(0)
            old = self.pages.pop(old_key)
            self.locks.pop(old_key, None)
            if old is not self.first:
                await old.close()
        return page

    async def _exec(self, fn, args, tab: str, peek: bool):
        if peek:  # look at a tab without waiting for its current step, creating it or reordering it
            pg = self.pages.get(tab)
            return await fn(pg, *args) if pg is not None and not pg.is_closed() else None
        lock = self.locks.setdefault(tab, asyncio.Lock())
        async with lock:
            return await fn(await self._page(tab), *args)

    def call(self, fn, *args, timeout: int = 90, tab: str | None = None, peek: bool = False):
        fut = asyncio.run_coroutine_threadsafe(self._exec(fn, args, tab or current_tab(), peek), self.loop)
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise TimeoutError(f"The browser step took longer than {timeout}s.") from None

    def set_visible(self, show: bool, tab: str | None = None) -> None:
        """Show one tab's window (or all), or hide every window. Nothing restarts and no tab is lost."""
        async def go():
            pages = [self.pages[tab]] if show and tab in self.pages else list(self.pages.values())
            for p in pages:
                if not p.is_closed():
                    try:
                        await _window(p, show)
                    except Exception:
                        pass

        asyncio.run_coroutine_threadsafe(go(), self.loop).result(timeout=20)
        self.visible = show

    def close(self):
        async def shut():
            await self.ctx.close()
            await self.pw.stop()

        try:
            asyncio.run_coroutine_threadsafe(shut(), self.loop).result(timeout=20)
        except Exception:
            pass
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except RuntimeError:
            pass


WINDOW_STATE: dict[str, str] = _S.window_state  # UI status of 'Take control' per chat


def _profile_in_use(e: Exception) -> bool:
    return "already in use" in str(e) or "existing browser session" in str(e)


def _profile_holders(profile: Path) -> tuple[list[int], list[int]]:
    """Chromium processes using this profile: (ours or abandoned → safe to close, owned by another live app)."""
    if os.name != "nt":
        return [], []
    ps = ("Get-CimInstance Win32_Process | ForEach-Object { [pscustomobject]@{i=$_.ProcessId; p=$_.ParentProcessId; "
          "n=$_.Name; c=$(if ($_.Name -eq 'chrome.exe') { $_.CommandLine } else { '' })} } | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        procs = {x["i"]: x for x in json.loads(out or "[]")}
    except Exception:
        return [], []
    want = str(profile).lower().replace("/", "\\").rstrip("\\")
    mine, others = [], []
    for pid, x in procs.items():
        cmd = (x.get("c") or "").lower().replace("/", "\\")
        if "--type=" in cmd or f"--user-data-dir={want}" not in cmd:
            continue
        chain, cur, seen = [], x.get("p"), set()
        while cur in procs and cur not in seen:  # ancestors: playwright's node driver, then the python app
            seen.add(cur)
            chain.append(cur)
            cur = procs[cur].get("p")
        app = next((a for a in chain if procs[a]["n"].lower().startswith("python")), None)
        (mine if app is None or os.getpid() in chain else others).append(pid)
    return mine, others


def _launch(want: bool) -> _Browser:
    try:
        return _Browser(want, PROFILE_DIR)
    except Exception as e:
        if not _profile_in_use(e):
            raise RuntimeError(f"Browser unavailable ({e}). Install it with: "
                               ".venv\\Scripts\\python -m playwright install chromium") from e
    # The profile is locked. A Chromium left by this app (a reload, a crash) or by an app that's gone: close it.
    mine, others = _profile_holders(PROFILE_DIR)
    for pid in mine:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if mine:
        time.sleep(2)
        try:
            return _Browser(want, PROFILE_DIR)
        except Exception as e:
            if not _profile_in_use(e):
                raise RuntimeError(f"Browser unavailable ({e})") from e
    # Another running copy of the harness has it: keep working in a separate profile (without saved logins)
    alt = DATA_DIR / f"browser-profile-{os.getpid()}"
    b = _Browser(want, alt)
    b.note = (f"Using a temporary browser profile: another running copy of the harness has {PROFILE_DIR} "
              f"(pids {others}). Saved logins aren't available here — close the other copy to get them back.")
    return b


def browser(visible: bool) -> _Browser:
    want = visible or _S.force_visible
    with _S.lock:
        b = _S.browser
        if b and not b.alive:
            b.close()
            b = _S.browser = None
        if b is None:
            b = _S.browser = _launch(want)
        elif b.visible != want:
            b.set_visible(want, current_tab())
        return b


async def _snapshot(page, max_chars: int = 7000) -> str:
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
        await page.wait_for_timeout(800)
    except Exception:
        pass
    s = await page.evaluate(SNAPSHOT_JS)
    text = s["text"][:max_chars] + ("\n…(more below — use browser_scroll)" if len(s["text"]) > max_chars else "")
    frames = ("\n\n## Embedded frames (a form inside one of these can't be filled here — browser_open its URL)\n"
              + "\n".join(s["frames"])) if s.get("frames") else ""
    return (f"# {s['title']}\n{s['url']}\n\n## Page text\n{text}\n\n## Interactive elements "
            f"(use the number as ref; = shows the current value)\n" + "\n".join(s["items"]) + frames)


HIGHLIGHT_JS = """([ref, on]) => { const e = document.querySelector(`[data-hx="${ref}"]`); if (!e) return;
  if (on) { e.dataset.hxOutline = e.style.outline; e.style.outline = '3px solid #D97757'; e.style.outlineOffset = '2px';
            e.scrollIntoView({block: 'center'}); }
  else { e.style.outline = e.dataset.hxOutline || ''; } }"""


async def _shot(page, highlight_ref=None) -> str:
    """Save a JPEG of the current viewport (optionally outlining one element) and return its path."""
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = SHOT_DIR / f"{uuid.uuid4().hex[:12]}.jpg"
    if highlight_ref is not None:
        await page.evaluate(HIGHLIGHT_JS, [str(highlight_ref), True])
    try:
        await page.screenshot(path=str(path), type="jpeg", quality=60, timeout=15000)
    finally:
        if highlight_ref is not None:
            await page.evaluate(HIGHLIGHT_JS, [str(highlight_ref), False])
    return str(path)


async def _result(page) -> dict:
    """What a browser step returns: text for the model, screenshot/url/title for the chat UI."""
    text = await _snapshot(page)
    try:
        shot = await _shot(page)
    except Exception:
        shot = ""
    b = _S.browser
    if b and b.note:  # say it once, so the agent can tell the user
        text, b.note = f"(Note: {b.note})\n\n{text}", ""
    return {"text": text, "screenshot": shot, "url": page.url, "title": await page.title()}


async def _peek(page):
    return {"jpeg": await page.screenshot(type="jpeg", quality=55, timeout=4000), "url": page.url,
            "title": await page.title()}


def peek(tab: str) -> dict | None:
    """Live look at a task's tab for the in-chat viewer. Never starts a browser or opens a tab, and doesn't wait
    for the tab's current step."""
    b = _S.browser
    if not b or not b.alive:
        return None
    try:
        return b.call(_peek, timeout=5, tab=tab, peek=True)
    except Exception:  # page mid-navigation — the viewer keeps the last frame
        return None


async def _show(page, url: str = ""):
    if url and page.url in ("", "about:blank"):
        await _open(page, url)
    await _window(page, True)
    return page.url


def show_window(tab: str, url: str = "") -> str:
    """Put the agent's browser window for this task on the user's screen (to log in or take over).
    The page stays exactly where it is — other tasks' tabs keep running."""
    _S.force_visible = True
    b = browser(True)
    return b.call(_show, url, tab=tab, timeout=60)


def preview(visible: bool, ref, tab: str | None = None) -> str:
    """Screenshot with element `ref` outlined — shown on the approval card before a consequential click."""
    return browser(visible).call(_shot, ref, timeout=30, tab=tab)


# ------------------------------------------------------------ consequential actions
# Decided in code from the element itself, so a Submit click needs approval even if the model forgets to say so.
CLASSIFY_JS = """(ref) => { const e = document.querySelector(`[data-hx="${ref}"]`); if (!e) return null;
  const f = e.form || e.closest('form');
  const t = s => (s || '').trim().replace(/\\s+/g, ' ');
  return {tag: e.tagName.toLowerCase(), type: (e.getAttribute('type') || '').toLowerCase(),
          role: (e.getAttribute('role') || '').toLowerCase(),
          text: t(e.innerText || e.value || e.getAttribute('aria-label') || e.getAttribute('title')).slice(0, 120),
          hint: t([e.getAttribute('name'), e.getAttribute('id'), e.getAttribute('placeholder'),
                   e.getAttribute('aria-label')].join(' ')),
          inForm: !!f, formRole: f ? (f.getAttribute('role') || '') + ' ' + (f.getAttribute('action') || '') : ''}; }"""

_ACT = re.compile(r"\b(submit|apply|send|post|publish|pay|buy|purchase|order|checkout|check out|book|reserve|confirm|"
                  r"delete|remove|unsubscribe|sign up|register|create account|finish|place)\b", re.I)
_LINK_ACT = re.compile(r"\b(delete|remove|unsubscribe|pay|buy|purchase|checkout|confirm)\b", re.I)
_HARMLESS = re.compile(r"\b(search|filter|filters|sort|next|continue|review|back|previous|cancel|close|save draft|"
                       r"show|view|more|load|see|learn|apply filters?)\b", re.I)
_SEARCHY = re.compile(r"search|query|keyword|\bq\b|location|filter", re.I)


async def _classify(page, ref):
    return await page.evaluate(CLASSIFY_JS, str(int(ref)))


def consequential_reason(name: str, args: dict) -> str:
    """Why this browser step submits/sends/buys something ('' if it doesn't look like it). Only inspects an
    already-open tab of this task; never starts the browser."""
    if name not in ("browser_click", "browser_type") or "ref" not in args:
        return ""
    if name == "browser_type" and not args.get("press_enter"):
        return ""
    b = _S.browser
    if not b or not b.alive:
        return ""
    try:
        el = b.call(_classify, args["ref"], timeout=10, peek=True)
    except Exception:
        return ""
    if not el:
        return ""
    text = el.get("text", "")
    if name == "browser_type":
        searchy = el["type"] == "search" or el["role"] in ("searchbox", "combobox") \
            or _SEARCHY.search(el.get("hint", "")) or _SEARCHY.search(el.get("formRole", ""))
        return "" if searchy or not el["inForm"] else "pressing Enter submits a form"
    if el["tag"] == "a" or el["role"] == "link":
        return f"link “{text[:40]}”" if _LINK_ACT.search(text) else ""
    is_button = el["tag"] in ("button", "input") or el["role"] == "button"
    if not is_button:
        return ""
    if _ACT.search(text) and not _HARMLESS.search(text):
        return f"button “{text[:40]}”"
    if el["type"] == "submit" and el["inForm"] and not _HARMLESS.search(text):
        return f"form submit button “{text[:40]}”"
    return ""


# ------------------------------------------------------------ steps
async def _open(page, url):
    if not re.match(r"^https?://", url):
        url = "https://www.google.com/search?q=" + quote_plus(url) if " " in url else "https://" + url
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    return await _result(page)


def _loc(page, ref):
    return page.locator(f'[data-hx="{int(ref)}"]').first


async def _click(page, ref):
    await _loc(page, ref).click(timeout=10000)
    await page.wait_for_timeout(1200)
    return await _result(page)


async def _type(page, ref, text, press_enter):
    loc = _loc(page, ref)
    if ((await loc.get_attribute("type")) or "").lower() == "password":
        raise PermissionError("Refusing to type into a password field. Call browser_handoff so the user logs in.")
    await loc.fill(text, timeout=10000)
    if press_enter:
        await loc.press("Enter")
        await page.wait_for_timeout(1500)
    return await _result(page)


async def _set_field(page, ref, value):
    """Fill one field the right way for its kind: text, select, checkbox/radio, or custom combobox."""
    loc = _loc(page, ref)
    tag = await loc.evaluate("e => e.tagName.toLowerCase()")
    typ = ((await loc.get_attribute("type")) or "").lower()
    role = ((await loc.get_attribute("role")) or "").lower()
    if typ == "password":
        raise PermissionError("Refusing to type into a password field. Call browser_handoff so the user logs in.")
    if typ == "file":
        raise ValueError("That is a file field — use browser_upload.")
    if tag == "select":
        try:
            await loc.select_option(label=str(value), timeout=5000)
        except Exception:
            opts = await loc.evaluate("e => [...e.options].map(o => [o.value, o.text.trim()])")
            v = str(value).lower()
            match = next((o for o in opts if v in o[1].lower() or v == o[0].lower()), None)
            if not match:
                raise ValueError(f"No option like {value!r}. Options: {[o[1] for o in opts][:20]}")
            await loc.select_option(value=match[0], timeout=5000)
    elif typ in ("checkbox", "radio") or role in ("checkbox", "radio", "switch"):
        want = str(value).lower() not in ("false", "no", "0", "off", "uncheck")
        checked = await loc.is_checked() if typ in ("checkbox", "radio") \
            else (await loc.get_attribute("aria-checked")) == "true"
        if checked != want:
            await loc.click(timeout=10000)
    else:
        await loc.fill(str(value), timeout=10000)
        if role == "combobox" or await loc.get_attribute("aria-autocomplete"):  # typeahead: pick the first suggestion
            await page.wait_for_timeout(900)
            opt = page.locator("[role=option]:visible").first
            if await opt.count():
                await opt.click(timeout=5000)
    await page.wait_for_timeout(250)


async def _fill(page, fields):
    done, errors = [], []
    for f in fields:
        try:
            await _set_field(page, f["ref"], f.get("value", ""))
            done.append(str(f["ref"]))
        except Exception as e:
            errors.append(f"[{f.get('ref')}] {type(e).__name__}: {str(e)[:160]}")
    r = await _result(page)
    r["text"] = (f"Filled {len(done)} field(s)." + (" Problems:\n" + "\n".join(errors) if errors else "")
                 + "\n\n" + r["text"])
    return r


async def _select(page, ref, option):
    await _set_field(page, ref, option)
    return await _result(page)


async def _upload(page, ref, path):
    loc = _loc(page, ref)
    if ((await loc.get_attribute("type")) or "").lower() == "file":
        await loc.set_input_files(path, timeout=10000)
    else:  # a styled "Upload resume" button: click it and catch the file chooser
        async with page.expect_file_chooser(timeout=10000) as fc:
            await loc.click(timeout=10000)
        await (await fc.value).set_files(path)
    await page.wait_for_timeout(1500)
    r = await _result(page)
    r["text"] = f"Uploaded {Path(path).name}.\n\n" + r["text"]
    return r


def resolve_document(name: str = "") -> Path:
    """Find an uploaded file to attach: by (partial) name, else the newest resume/CV."""
    files = sorted((p for p in (DATA_DIR / "knowledge" / "files").glob("*") if p.is_file()),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        raise FileNotFoundError("No uploaded documents. Ask the user to upload their resume (Knowledge page or 📎 in chat).")
    if name:
        n = name.lower()
        hit = next((p for p in files if p.name.lower() == n), None) or next((p for p in files if n in p.name.lower()), None)
        if hit:
            return hit
    base = [p for p in files if not p.name.startswith("Tailored - ")]  # default = the user's own resume
    hit = next((p for p in base if re.search(r"resume|cv|curriculum", p.name, re.I)), None)
    if hit or not name:
        return hit or next((p for p in base or files if p.suffix.lower() in (".pdf", ".docx")), files[0])
    raise FileNotFoundError(f"No document like {name!r}. Available: {[p.name for p in files]}")


async def _handoff(page):
    await _window(page, True)
    return await _result(page)


def handoff(visible_setting: bool, reason: str):
    """Put this task's browser window on the user's screen (same page, same profile) so they can log in or
    solve a captcha. The page isn't reloaded and other tasks keep their tabs."""
    _S.force_visible = True
    r = browser(True).call(_handoff)
    r["text"] = (f"The browser window is now open on the user's screen at {r['url']}. Tell the user exactly what to "
                 f"do there ({reason}) and END YOUR TURN. When they reply 'done', call browser_read and continue. "
                 "Logins are kept for next time.\n\n" + r["text"])
    return r


async def _scroll(page, direction):
    await page.mouse.wheel(0, 900 if direction != "up" else -900)
    await page.wait_for_timeout(600)
    return await _result(page)


async def _back(page):
    await page.go_back(timeout=20000)
    return await _result(page)


def browser_tools(visible: bool) -> dict:
    b = lambda: browser(visible)  # noqa: E731 — started on first use
    return {
        "browser_open": lambda url: b().call(_open, url),
        "browser_click": lambda ref, consequential=False: b().call(_click, ref),
        "browser_type": lambda ref, text, press_enter=False, consequential=False: b().call(_type, ref, text, press_enter),
        "browser_scroll": lambda direction="down": b().call(_scroll, direction),
        "browser_back": lambda: b().call(_back),
        "browser_read": lambda: b().call(_result),
        "browser_fill": lambda fields: b().call(_fill, fields, timeout=180),
        "browser_select": lambda ref, option: b().call(_select, ref, option),
        "browser_upload": lambda ref, document="": b().call(_upload, ref, str(resolve_document(document))),
        "browser_handoff": lambda reason="log in": handoff(visible, reason),
    }


BROWSER_SPECS = [
    ("browser_open", "Open a URL in your own browser (handles JavaScript sites like LinkedIn). Returns the page text "
                     "and numbered interactive elements.", {"url": {"type": "string"}}, ["url"]),
    ("browser_click", "Click element number `ref` from the last snapshot. Set consequential=true if the click "
                      "submits, applies, sends, posts, books, buys or deletes something — the user must approve. "
                      "Clicks on Submit/Apply/Send/Pay-type buttons are also detected and paused for approval "
                      "automatically.",
     {"ref": {"type": "integer"}, "consequential": {"type": "boolean"}}, ["ref"]),
    ("browser_type", "Type text into element `ref` (optionally press Enter). Set consequential=true if pressing "
                     "Enter submits something irreversible.",
     {"ref": {"type": "integer"}, "text": {"type": "string"}, "press_enter": {"type": "boolean"},
      "consequential": {"type": "boolean"}}, ["ref", "text"]),
    ("browser_scroll", "Scroll the page and return a new snapshot.",
     {"direction": {"type": "string", "enum": ["down", "up"]}}, []),
    ("browser_back", "Go back to the previous page.", {}, []),
    ("browser_read", "Re-read the current page.", {}, []),
    ("browser_fill", "Fill several form fields at once (text boxes, dropdowns, checkboxes, radio buttons, typeaheads). "
                     "Use it for application forms: one call per form page. value 'true'/'false' for checkboxes.",
     {"fields": {"type": "array", "items": {"type": "object", "properties": {
         "ref": {"type": "integer"}, "value": {"type": "string"}}, "required": ["ref", "value"]}}}, ["fields"]),
    ("browser_select", "Choose an option in a dropdown by its visible text.",
     {"ref": {"type": "integer"}, "option": {"type": "string"}}, ["ref", "option"]),
    ("browser_upload", "Attach one of the user's uploaded documents (default: their resume/CV) to a file field or "
                       "an 'Upload resume' button.",
     {"ref": {"type": "integer"}, "document": {"type": "string", "description": "file name; omit for the resume"}},
     ["ref"]),
    ("browser_handoff", "Show the browser window on the user's screen at the current page so THEY can log in, "
                        "solve a captcha or verify a code. Use it at any login wall, then stop and wait for the user.",
     {"reason": {"type": "string", "description": "what the user should do, e.g. 'log in to LinkedIn'"}}, []),
]
