"""The agent's own web abilities: search (no API key), page reading, job search and a real browser.

The browser runs in one background thread that owns a Playwright Chromium with a persistent
profile (data/browser-profile), so logins you make in the visible window are remembered.
"""
from __future__ import annotations

import json
import queue
import re
import threading
import uuid
from concurrent.futures import Future
from pathlib import Path
from urllib.parse import quote_plus

import requests

from .config import DATA_DIR

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36"}
TIMEOUT = 20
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


def _linkedin(page, query, location, remote, days):
    params = f"keywords={quote_plus(query)}&location={quote_plus(location or 'Worldwide')}"
    if remote:
        params += "&f_WT=2"
    if days:
        params += f"&f_TPR=r{int(days) * 86400}"
    page.goto(f"https://www.linkedin.com/jobs/search?{params}", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    jobs = page.evaluate(LINKEDIN_JS)
    try:
        shot = _shot(page)
    except Exception:
        shot = ""
    return jobs, {"screenshot": shot, "url": page.url, "title": page.title()}


def job_search(query: str, location: str = "", remote: bool = False, sites: list[str] | None = None,
               limit: int = 25, tavily_key: str = "", use_browser: bool = True, visible: bool = False,
               posted_within_days: int = 0) -> str:
    """Live postings: LinkedIn (public search, via the browser) + other boards via web search + Remotive."""
    from concurrent.futures import ThreadPoolExecutor

    wanted = sites or ["LinkedIn", *JOB_SITES]
    where = " ".join(x for x in [location, "remote" if remote else ""] if x)
    rows, errors, view = [], [], {}

    def board(site):
        hits = search(f"{JOB_SITES[site]} {query} {where}".strip(), 8, tavily_key)
        return [(site, h["title"], h["url"], h["snippet"][:200]) for h in hits]

    def linkedin():
        jobs, shot = browser(visible).call(_linkedin, query, location, remote, posted_within_days)
        if not jobs:  # LinkedIn sometimes serves a sign-in wall first; one retry usually gets the list
            jobs, shot = browser(visible).call(_linkedin, query, location, remote, posted_within_days)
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


_tab = threading.local()
MAX_TABS = 8


def set_tab(key: str) -> None:
    """Every task (a chat run, a sub-agent, a scheduled task) works in its own tab of the shared browser."""
    _tab.key = key


def current_tab() -> str:
    return getattr(_tab, "key", "main")


class _Browser:
    def __init__(self, visible: bool):
        self.visible = visible
        self.q: queue.Queue = queue.Queue()
        self.thread = threading.Thread(target=self._run, name="harness-browser", daemon=True)
        self.ready = Future()
        self.thread.start()
        self.ready.result(timeout=90)

    def _run(self):
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    str(DATA_DIR / "browser-profile"), headless=not self.visible,
                    viewport={"width": 1280, "height": 860}, user_agent=UA["User-Agent"])
                first = ctx.pages[0] if ctx.pages else ctx.new_page()
                pages: dict = {"main": first}
                self.ready.set_result(True)
                while True:
                    fn, args, fut, tab = self.q.get()
                    if fn is None:
                        ctx.close()
                        fut.set_result(True)
                        return
                    if getattr(fn, "peek", False):  # look at a tab without creating or reordering it
                        pg = pages.get(tab)
                        try:
                            fut.set_result(fn(pg) if pg is not None and not pg.is_closed() else None)
                        except Exception as e:
                            fut.set_exception(e)
                        continue
                    page = pages.pop(tab, None)
                    if page is None or page.is_closed():
                        page = first if tab == "main" and not first.is_closed() else ctx.new_page()
                    pages[tab] = page  # re-inserted last = most recently used
                    while len(pages) > MAX_TABS:
                        old_key = next(iter(pages))
                        old = pages.pop(old_key)
                        if old is not first:
                            old.close()
                    try:
                        fut.set_result(fn(page, *args))
                    except Exception as e:
                        fut.set_exception(e)
        except Exception as e:
            if not self.ready.done():
                self.ready.set_exception(e)

    def call(self, fn, *args, timeout: int = 90, tab: str | None = None):
        fut: Future = Future()
        self.q.put((fn, args, fut, tab or current_tab()))
        return fut.result(timeout=timeout)

    def close(self):
        try:
            self.call(None)
        except Exception:
            pass


_browser: _Browser | None = None
_browser_lock = threading.Lock()


WINDOW_STATE: dict[str, str] = {}  # UI status of 'Take control' per chat
_force_visible = False  # set by browser_handoff / "Watch live": keep the window on screen for this app run


def browser(visible: bool) -> _Browser:
    global _browser
    visible = visible or _force_visible
    with _browser_lock:
        if _browser and (_browser.visible != visible or not _browser.thread.is_alive()):
            _browser.close()
            _browser = None
        if _browser is None:
            try:
                _browser = _Browser(visible)
            except Exception as e:
                raise RuntimeError(f"Browser unavailable ({e}). Install it with: "
                                   ".venv\\Scripts\\python -m playwright install chromium") from e
        return _browser


def _snapshot(page, max_chars: int = 7000) -> str:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
        page.wait_for_timeout(800)
    except Exception:
        pass
    s = page.evaluate(SNAPSHOT_JS)
    text = s["text"][:max_chars] + ("\n…(more below — use browser_scroll)" if len(s["text"]) > max_chars else "")
    frames = ("\n\n## Embedded frames (a form inside one of these can't be filled here — browser_open its URL)\n"
              + "\n".join(s["frames"])) if s.get("frames") else ""
    return (f"# {s['title']}\n{s['url']}\n\n## Page text\n{text}\n\n## Interactive elements "
            f"(use the number as ref; = shows the current value)\n" + "\n".join(s["items"]) + frames)


HIGHLIGHT_JS = """([ref, on]) => { const e = document.querySelector(`[data-hx="${ref}"]`); if (!e) return;
  if (on) { e.dataset.hxOutline = e.style.outline; e.style.outline = '3px solid #D97757'; e.style.outlineOffset = '2px';
            e.scrollIntoView({block: 'center'}); }
  else { e.style.outline = e.dataset.hxOutline || ''; } }"""


def _shot(page, highlight_ref=None) -> str:
    """Save a JPEG of the current viewport (optionally outlining one element) and return its path."""
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = SHOT_DIR / f"{uuid.uuid4().hex[:12]}.jpg"
    if highlight_ref is not None:
        page.evaluate(HIGHLIGHT_JS, [str(highlight_ref), True])
    try:
        page.screenshot(path=str(path), type="jpeg", quality=60, timeout=15000)
    finally:
        if highlight_ref is not None:
            page.evaluate(HIGHLIGHT_JS, [str(highlight_ref), False])
    return str(path)


def _result(page) -> dict:
    """What a browser step returns: text for the model, screenshot/url/title for the chat UI."""
    text = _snapshot(page)
    try:
        shot = _shot(page)
    except Exception:
        shot = ""
    return {"text": text, "screenshot": shot, "url": page.url, "title": page.title()}


def _peek(page):
    return {"jpeg": page.screenshot(type="jpeg", quality=55, timeout=4000), "url": page.url, "title": page.title()}


_peek.peek = True


def peek(tab: str) -> dict | None:
    """Live look at a task's tab for the in-chat viewer. Never starts a browser or opens a tab."""
    b = _browser
    if not b or not b.thread.is_alive():
        return None
    try:
        return b.call(_peek, timeout=3, tab=tab)
    except Exception:  # busy with a slow step (page load) — the viewer keeps the last frame
        return None


def _front(page):
    page.bring_to_front()
    return page.url


def show_window(tab: str, url: str = "") -> str:
    """Put the agent's browser on the user's screen at this task's page (to log in or take over).
    Switching a hidden browser to a visible one restarts it; the page is reopened at the same address."""
    global _force_visible
    cur = ""
    if _browser and _browser.thread.is_alive():
        try:
            cur = _browser.call(lambda p: p.url, timeout=20, tab=tab)
        except Exception:
            pass
    target = url or (cur if cur and cur != "about:blank" else "")
    was_visible = bool(_browser and _browser.visible and _browser.thread.is_alive())
    _force_visible = True
    b = browser(True)
    if target and (not was_visible or not cur or cur == "about:blank"):
        b.call(_open, target, tab=tab)
    return b.call(_front, tab=tab, timeout=20)


def preview(visible: bool, ref, tab: str | None = None) -> str:
    """Screenshot with element `ref` outlined — shown on the approval card before a consequential click."""
    return browser(visible).call(_shot, ref, timeout=30, tab=tab)


def _open(page, url):
    if not re.match(r"^https?://", url):
        url = "https://www.google.com/search?q=" + quote_plus(url) if " " in url else "https://" + url
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    return _result(page)


def _click(page, ref):
    page.locator(f'[data-hx="{int(ref)}"]').first.click(timeout=10000)
    page.wait_for_timeout(1200)
    return _result(page)


def _type(page, ref, text, press_enter):
    loc = page.locator(f'[data-hx="{int(ref)}"]').first
    if (loc.get_attribute("type") or "").lower() == "password":
        raise PermissionError("Refusing to type into a password field. Ask the user to log in themselves "
                              "(turn on 'Show the browser window' in Settings → Agent).")
    loc.fill(text, timeout=10000)
    if press_enter:
        loc.press("Enter")
        page.wait_for_timeout(1500)
    return _result(page)


def _loc(page, ref):
    return page.locator(f'[data-hx="{int(ref)}"]').first


def _set_field(page, ref, value):
    """Fill one field the right way for its kind: text, select, checkbox/radio, or custom combobox."""
    loc = _loc(page, ref)
    tag = loc.evaluate("e => e.tagName.toLowerCase()")
    typ = (loc.get_attribute("type") or "").lower()
    role = (loc.get_attribute("role") or "").lower()
    if typ == "password":
        raise PermissionError("Refusing to type into a password field. Call browser_handoff so the user logs in.")
    if typ == "file":
        raise ValueError("That is a file field — use browser_upload.")
    if tag == "select":
        try:
            loc.select_option(label=str(value), timeout=5000)
        except Exception:
            opts = loc.evaluate("e => [...e.options].map(o => [o.value, o.text.trim()])")
            v = str(value).lower()
            match = next((o for o in opts if v in o[1].lower() or v == o[0].lower()), None)
            if not match:
                raise ValueError(f"No option like {value!r}. Options: {[o[1] for o in opts][:20]}")
            loc.select_option(value=match[0], timeout=5000)
    elif typ in ("checkbox", "radio") or role in ("checkbox", "radio", "switch"):
        want = str(value).lower() not in ("false", "no", "0", "off", "uncheck")
        checked = loc.is_checked() if typ in ("checkbox", "radio") else loc.get_attribute("aria-checked") == "true"
        if checked != want:
            loc.click(timeout=10000)
    else:
        loc.fill(str(value), timeout=10000)
        if role == "combobox" or loc.get_attribute("aria-autocomplete"):  # typeahead: pick the first suggestion
            page.wait_for_timeout(900)
            opt = page.locator("[role=option]:visible").first
            if opt.count():
                opt.click(timeout=5000)
    page.wait_for_timeout(250)


def _fill(page, fields):
    done, errors = [], []
    for f in fields:
        try:
            _set_field(page, f["ref"], f.get("value", ""))
            done.append(str(f["ref"]))
        except Exception as e:
            errors.append(f"[{f.get('ref')}] {type(e).__name__}: {str(e)[:160]}")
    r = _result(page)
    r["text"] = (f"Filled {len(done)} field(s)." + (" Problems:\n" + "\n".join(errors) if errors else "")
                 + "\n\n" + r["text"])
    return r


def _select(page, ref, option):
    _set_field(page, ref, option)
    return _result(page)


def _upload(page, ref, path):
    loc = _loc(page, ref)
    if (loc.get_attribute("type") or "").lower() == "file":
        loc.set_input_files(path, timeout=10000)
    else:  # a styled "Upload resume" button: click it and catch the file chooser
        with page.expect_file_chooser(timeout=10000) as fc:
            loc.click(timeout=10000)
        fc.value.set_files(path)
    page.wait_for_timeout(1500)
    r = _result(page)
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


def handoff(visible_setting: bool, reason: str):
    """Put the agent's browser on the user's screen (same page, same profile) so they can log in / solve a captcha."""
    global _force_visible
    url = ""
    if _browser and _browser.thread.is_alive():
        try:
            url = _browser.call(lambda p: p.url, timeout=10)  # this task's tab
        except Exception:
            pass
    _force_visible = True
    b = browser(True)
    if url and url != "about:blank":
        r = b.call(_open, url)
    else:
        r = b.call(_result)
    r["text"] = (f"The browser window is now open on the user's screen at {r['url']}. Tell the user exactly what to "
                 f"do there ({reason}) and END YOUR TURN. When they reply 'done', call browser_read and continue. "
                 "Logins are kept for next time.\n\n" + r["text"])
    return r


def _scroll(page, direction):
    page.mouse.wheel(0, 900 if direction != "up" else -900)
    page.wait_for_timeout(600)
    return _result(page)


def _back(page):
    page.go_back(timeout=20000)
    return _result(page)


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
                      "submits, applies, sends, posts, books, buys or deletes something — the user must approve.",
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


