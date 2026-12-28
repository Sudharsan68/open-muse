"""Single sign-on for connectors: "Sign in with Google / Microsoft / GitHub" instead of passwords and tokens.

- Google and Microsoft use OAuth 2.0 with PKCE and a one-time loopback redirect (http://127.0.0.1:<random port>):
  the sign-in happens on the provider's own page in your browser; the harness never sees your password.
- GitHub uses the device flow: you enter a short code on github.com.
- Each provider needs a free one-time "app registration" (a client ID) that you create in your own Google /
  Microsoft / GitHub account — Settings shows the steps. Nothing goes through a third-party server.
- Tokens are stored in data/accounts.json, encrypted with Windows DPAPI so only your Windows user can read them.
  Access tokens are refreshed automatically; "Sign out" deletes them.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sys
import threading
import time
import types
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

from .config import DATA_DIR

STORE = DATA_DIR / "accounts.json"
TIMEOUT = 20
SIGN_IN_WAIT = 300  # seconds the loopback page waits for the browser

PROVIDERS: dict[str, dict] = {
    "google": {
        "label": "Google",
        "flow": "loopback",
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "userinfo": "https://openidconnect.googleapis.com/v1/userinfo",
        # Gmail (read + send over IMAP/SMTP) and Calendar (read-only)
        "scopes": ["openid", "email", "https://mail.google.com/",
                   "https://www.googleapis.com/auth/calendar.readonly"],
        "extra": {"access_type": "offline", "prompt": "consent"},
        "needs_secret": True,
        "uses": "Email (Gmail) and Calendar",
        "setup": [
            "Open **console.cloud.google.com**, create a project (any name, e.g. *Harness*).",
            "**APIs & Services → Library**: enable **Gmail API** and **Google Calendar API**.",
            "**OAuth consent screen**: choose *External*, fill in the app name and your email. Under *Test users* "
            "add your own Gmail address. (Optional: *Publish app* so the sign-in doesn't expire every 7 days — "
            "Google will show an \"unverified app\" notice for your own app; choose *Advanced → Continue*.)",
            "**Credentials → Create credentials → OAuth client ID** → application type **Desktop app**.",
            "Copy the **Client ID** and **Client secret** into the fields below. (For desktop apps Google says the "
            "secret isn't confidential; it's still stored encrypted.)",
        ],
    },
    "microsoft": {
        "label": "Microsoft",
        "flow": "loopback",
        "auth_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        # first resource = Outlook IMAP/SMTP; Graph calendar is consented now and fetched with the refresh token
        "scopes": ["offline_access", "openid", "email", "https://outlook.office.com/IMAP.AccessAsUser.All",
                   "https://outlook.office.com/SMTP.Send"],
        "consent_also": ["https://graph.microsoft.com/Calendars.Read", "https://graph.microsoft.com/User.Read"],
        "extra": {"prompt": "select_account"},
        "needs_secret": False,
        "uses": "Email (Outlook / Microsoft 365) and Calendar",
        "setup": [
            "Open **entra.microsoft.com → App registrations → New registration** (or portal.azure.com).",
            "Name it (e.g. *Harness*); supported accounts: **Accounts in any organizational directory and personal "
            "Microsoft accounts**.",
            "Redirect URI: platform **Public client/native (mobile & desktop)**, value **http://localhost**.",
            "After it's created, copy the **Application (client) ID** into the field below. No secret is needed.",
        ],
    },
    "github": {
        "label": "GitHub",
        "flow": "device",
        "device_url": "https://github.com/login/device/code",
        "token_url": "https://github.com/login/oauth/access_token",
        "scopes": ["repo", "read:user", "user:email"],
        "needs_secret": False,
        "uses": "GitHub",
        "setup": [
            "Open **github.com/settings/developers → OAuth Apps → New OAuth App**.",
            "Any name; homepage and callback URL can both be **http://localhost**.",
            "After creating it, tick **Enable Device Flow** and save.",
            "Copy the **Client ID** into the field below. No secret is needed.",
        ],
    },
}

# pending sign-ins survive Streamlit module reloads
_S = sys.modules.setdefault("_harness_accounts_state", types.ModuleType("_harness_accounts_state"))
if not hasattr(_S, "pending"):
    _S.pending = {}  # provider -> {"status": waiting|done|error, "message", "user_code", "verify_url"}
    _S.lock = threading.RLock()


# ------------------------------------------------------------------ storage (DPAPI on Windows)
def _dpapi(data: bytes, encrypt: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src, out = BLOB(len(data), buf), BLOB()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)):  # 0x1 = UI forbidden
        raise OSError("Windows could not " + ("encrypt" if encrypt else "decrypt") + " the account store.")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _load() -> dict:
    if not STORE.exists():
        return {"apps": {}, "tokens": {}}
    raw = json.loads(STORE.read_text("utf-8"))
    if raw.get("dpapi"):
        raw = json.loads(_dpapi(base64.b64decode(raw["dpapi"]), encrypt=False))
    raw.setdefault("apps", {})
    raw.setdefault("tokens", {})
    return raw


def _save(data: dict) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(data).encode()
    if sys.platform == "win32":
        doc = {"dpapi": base64.b64encode(_dpapi(body, encrypt=True)).decode(),
               "note": "Connector sign-ins, encrypted for this Windows user. Delete this file to sign out of all."}
    else:
        doc = data
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1), "utf-8")
    tmp.replace(STORE)


# ------------------------------------------------------------------ app registrations
def app(provider: str) -> dict:
    with _S.lock:
        return dict(_load()["apps"].get(provider, {}))


def set_app(provider: str, client_id: str, client_secret: str = "") -> None:
    with _S.lock:
        d = _load()
        d["apps"][provider] = {"client_id": client_id.strip(), "client_secret": client_secret.strip()}
        _save(d)


def configured(provider: str) -> bool:
    a = app(provider)
    return bool(a.get("client_id")) and (bool(a.get("client_secret")) or not PROVIDERS[provider]["needs_secret"])


# ------------------------------------------------------------------ accounts
def account(provider: str) -> dict | None:
    """{"email", "signed_in"} for a signed-in provider, else None. Never includes tokens."""
    with _S.lock:
        t = _load()["tokens"].get(provider)
    return {"email": t.get("email", ""), "signed_in": t.get("signed_in", 0)} if t else None


def signed_in() -> list[str]:
    with _S.lock:
        return [p for p in _load()["tokens"] if p in PROVIDERS]


def sign_out(provider: str) -> None:
    with _S.lock:
        d = _load()
        d["tokens"].pop(provider, None)
        _save(d)
        _S.pending.pop(provider, None)


def token(provider: str, resource: str = "") -> str:
    """A valid access token for `provider` (refreshed if needed). `resource` picks another Microsoft API
    (e.g. "graph") using the same sign-in. Raises RuntimeError with a user-facing message."""
    with _S.lock:
        d = _load()
        t = d["tokens"].get(provider)
        if not t:
            raise RuntimeError(f"Not signed in to {PROVIDERS[provider]['label']}. Open Connectors and choose "
                               f"\"Sign in with {PROVIDERS[provider]['label']}\".")
        slot = t if not resource else t.setdefault("extra", {}).setdefault(resource, {})
        if slot.get("access_token") and (not slot.get("expires_at") or slot["expires_at"] > time.time() + 60):
            return slot["access_token"]
        if not t.get("refresh_token"):
            if not resource and provider == "github":
                return t["access_token"]
            raise RuntimeError(f"Your {PROVIDERS[provider]['label']} sign-in has expired. Sign in again in Connectors.")
        scope = None
        if provider == "microsoft":
            scope = " ".join(PROVIDERS["microsoft"]["consent_also"] if resource == "graph"
                             else PROVIDERS["microsoft"]["scopes"])
        new = _refresh(provider, t["refresh_token"], scope)
        slot["access_token"] = new["access_token"]
        slot["expires_at"] = time.time() + int(new.get("expires_in", 3600))
        if new.get("refresh_token"):
            t["refresh_token"] = new["refresh_token"]
        _save(d)
        return slot["access_token"]


def _refresh(provider: str, refresh_token: str, scope: str | None) -> dict:
    p, a = PROVIDERS[provider], app(provider)
    body = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": a.get("client_id", "")}
    if a.get("client_secret"):
        body["client_secret"] = a["client_secret"]
    if scope:
        body["scope"] = scope
    r = requests.post(p["token_url"], data=body, headers={"Accept": "application/json"}, timeout=TIMEOUT)
    data = r.json() if r.content else {}
    if r.status_code != 200 or "access_token" not in data:
        reason = data.get("error_description") or data.get("error") or f"HTTP {r.status_code}"
        raise RuntimeError(f"Your {p['label']} sign-in couldn't be renewed ({reason}). Sign in again in Connectors.")
    return data


# ------------------------------------------------------------------ sign-in flows
def pending(provider: str) -> dict | None:
    with _S.lock:
        p = _S.pending.get(provider)
        return dict(p) if p else None


def clear_pending(provider: str) -> None:
    with _S.lock:
        _S.pending.pop(provider, None)


def start_sign_in(provider: str, open_browser: bool = True) -> dict:
    """Start signing in on this PC. Returns the pending state; poll pending(provider) until done/error."""
    if not configured(provider):
        raise RuntimeError(f"Set up the {PROVIDERS[provider]['label']} sign-in app first (one-time, see the steps).")
    with _S.lock:
        cur = _S.pending.get(provider)
        if cur and cur["status"] == "waiting":
            return dict(cur)
        _S.pending[provider] = {"status": "waiting", "message": "Starting…"}
    flow = _loopback if PROVIDERS[provider]["flow"] == "loopback" else _device
    threading.Thread(target=_run_flow, args=(flow, provider, open_browser), daemon=True,
                     name=f"sign-in-{provider}").start()
    for _ in range(50):  # give the device flow a moment to fetch its code
        st = pending(provider)
        if st and (st.get("user_code") or st.get("auth_url") or st["status"] != "waiting"):
            break
        time.sleep(0.1)
    return pending(provider) or {}


def _set(provider: str, **kw) -> None:
    with _S.lock:
        _S.pending.setdefault(provider, {}).update(kw)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


_DONE_PAGE = ("<!doctype html><meta charset=utf-8><title>Signed in</title><body style='font-family:Georgia,serif;"
              "background:#14110d;color:#e9dfc8;display:grid;place-items:center;height:100vh;margin:0'><div style="
              "'text-align:center'><div style='font-size:42px'>🏛️</div><h2>{title}</h2><p>{body}</p></div>")


def _loopback(provider: str, open_browser: bool) -> dict:
    p, a = PROVIDERS[provider], app(provider)
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(24)
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            if q.get("state") != state:  # favicon requests, stray hits, forged callbacks
                self.send_response(404)
                self.end_headers()
                return
            result.update(q)
            ok = "code" in q
            page = _DONE_PAGE.format(
                title="Signed in" if ok else "Sign-in cancelled",
                body="You can close this tab and go back to the harness." if ok else
                html_escape(q.get("error_description") or q.get("error") or "No code returned."))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(page.encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    redirect = f"http://{'localhost' if provider == 'microsoft' else '127.0.0.1'}:{server.server_port}/"
    scopes = p["scopes"] + p.get("consent_also", [])
    params = {"client_id": a["client_id"], "response_type": "code", "redirect_uri": redirect,
              "scope": " ".join(scopes), "state": state, "code_challenge": challenge,
              "code_challenge_method": "S256", **p.get("extra", {})}
    url = p["auth_url"] + "?" + urllib.parse.urlencode(params)
    _set(provider, auth_url=url, message=f"Finish signing in with {p['label']} in your browser…")
    if open_browser:
        webbrowser.open(url)
    deadline = time.time() + SIGN_IN_WAIT
    try:
        while not result and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if not result:
        raise RuntimeError("Sign-in timed out. Try again.")
    if "code" not in result:
        raise RuntimeError("Sign-in was cancelled: " + (result.get("error_description") or result.get("error", "")))
    body = {"grant_type": "authorization_code", "code": result["code"], "redirect_uri": redirect,
            "client_id": a["client_id"], "code_verifier": verifier}
    if a.get("client_secret"):
        body["client_secret"] = a["client_secret"]
    if provider == "microsoft":
        body["scope"] = " ".join(p["scopes"])
    r = requests.post(p["token_url"], data=body, headers={"Accept": "application/json"}, timeout=TIMEOUT)
    data = r.json() if r.content else {}
    if "access_token" not in data:
        raise RuntimeError("The provider refused the sign-in: " +
                           (data.get("error_description") or data.get("error") or f"HTTP {r.status_code}"))
    if "id_token" in data:
        data["_id_email"] = _jwt_email(data["id_token"])
    return data


def _device(provider: str, open_browser: bool) -> dict:
    p, a = PROVIDERS[provider], app(provider)
    h = {"Accept": "application/json"}
    r = requests.post(p["device_url"], data={"client_id": a["client_id"], "scope": " ".join(p["scopes"])},
                      headers=h, timeout=TIMEOUT)
    d = r.json() if r.content else {}
    if "device_code" not in d:
        reason = d.get("error_description") or d.get("error") or f"HTTP {r.status_code}"
        if d.get("error") == "device_flow_disabled":
            reason = "Device Flow is off — tick “Enable Device Flow” in your GitHub OAuth App settings"
        raise RuntimeError(f"{p['label']} sign-in couldn't start: {reason}")
    verify = d.get("verification_uri", "https://github.com/login/device")
    _set(provider, user_code=d["user_code"], verify_url=verify,
         message=f"Enter the code {d['user_code']} on {verify}")
    if open_browser:
        webbrowser.open(verify)
    interval, deadline = int(d.get("interval", 5)), time.time() + int(d.get("expires_in", 900))
    while time.time() < deadline:
        time.sleep(interval)
        if not pending(provider):  # cancelled
            raise RuntimeError("Sign-in cancelled.")
        t = requests.post(p["token_url"], headers=h, timeout=TIMEOUT, data={
            "client_id": a["client_id"], "device_code": d["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}).json()
        if "access_token" in t:
            return t
        if t.get("error") == "slow_down":
            interval += 5
        elif t.get("error") not in ("authorization_pending",):
            raise RuntimeError("Sign-in stopped: " + (t.get("error_description") or t.get("error", "unknown")))
    raise RuntimeError("The code expired. Try again.")


def _jwt_email(id_token: str) -> str:
    try:
        part = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return claims.get("email") or claims.get("preferred_username") or ""
    except Exception:
        return ""


def _whoami(provider: str, access_token: str, id_email: str = "") -> str:
    """The signed-in account's email, for display and for IMAP/SMTP login. The id-token email is the reliable
    source for Microsoft (an Outlook-scoped token can't call Graph /me)."""
    if id_email:
        return id_email
    try:
        if provider == "google":
            return requests.get(PROVIDERS["google"]["userinfo"], timeout=TIMEOUT,
                                headers={"Authorization": f"Bearer {access_token}"}).json().get("email", "")
        if provider == "github":
            h = {"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github+json"}
            u = requests.get("https://api.github.com/user", headers=h, timeout=TIMEOUT).json()
            return u.get("email") or u.get("login", "")
    except Exception:
        return ""
    return ""


def html_escape(s: str) -> str:
    import html

    return html.escape(str(s))


def _run_flow(flow, provider: str, open_browser: bool) -> None:
    try:
        tokens = flow(provider, open_browser)
        email = _whoami(provider, tokens["access_token"], tokens.pop("_id_email", ""))
        tokens.pop("id_token", None)
        stored = {"access_token": tokens["access_token"], "refresh_token": tokens.get("refresh_token", ""),
                  "email": email, "signed_in": int(time.time()), "scope": tokens.get("scope", "")}
        if tokens.get("expires_in"):
            stored["expires_at"] = time.time() + int(tokens["expires_in"])
        with _S.lock:
            d = _load()
            d["tokens"][provider] = stored
            _save(d)
        _set(provider, status="done", message=f"Signed in as {email or PROVIDERS[provider]['label']}.")
    except Exception as e:  # shown to the user in Connectors
        _set(provider, status="error", message=str(e) or type(e).__name__)


# ------------------------------------------------------------------ helpers for connectors
def xoauth2(user: str, access_token: str) -> str:
    """The SASL XOAUTH2 string IMAP and SMTP accept instead of a password."""
    return f"user={user}\x01auth=Bearer {access_token}\x01\x01"


MAIL_HOSTS = {
    "google": {"imap": "imap.gmail.com", "smtp": "smtp.gmail.com", "port": 587},
    "microsoft": {"imap": "outlook.office365.com", "smtp": "smtp.office365.com", "port": 587},
}
