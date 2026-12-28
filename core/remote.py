"""Remote access for the phone app: the harness keeps running on this PC and the Android app opens it over
Tailscale (a private network between your own devices).

Two locks, both required for anyone who isn't this PC:
1. The connection must come from the Tailscale network (100.64.0.0/10 or fd7a:115c:a1e0::/48), judged from the
   raw TCP peer address, which a client can't forge. Wi-Fi neighbours and the internet are turned away.
2. It must carry the access key (`?key=…` on the first load; remembered for that browser session).
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

from .config import DATA_DIR, load_settings

TAILNET = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]
APP_SCHEME = "novaharness"
APK_PATH = DATA_DIR / "phone-app" / "nova-harness.apk"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def settings_block(settings: dict) -> dict:
    r = settings.setdefault("remote", {})
    r.setdefault("enabled", False)
    if not r.get("key"):
        r["key"] = new_key()
    return r


def new_key() -> str:
    return secrets.token_urlsafe(24)


def peer_ip() -> str | None:
    """The TCP peer of the current Streamlit session (not st.context.ip_address, which hides loopback)."""
    try:
        from streamlit import runtime
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        ctx = get_script_run_ctx()
        client = runtime.get_instance().get_client(ctx.session_id) if ctx else None
        cc = getattr(client, "client_context", None)
        return getattr(cc, "remote_ip", None)
    except Exception:
        return None


def classify(ip: str | None) -> str:
    """local | tailnet | other (unknown counts as other: fail closed)."""
    try:
        a = ipaddress.ip_address(ip or "")
    except ValueError:
        return "other"
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    if a.is_loopback:
        return "local"
    if any(a in n for n in TAILNET):
        return "tailnet"
    return "other"


def check(settings: dict, ip: str | None, key: str | None) -> tuple[bool, str]:
    """(allowed, reason shown to a refused visitor)."""
    where = classify(ip)
    if where == "local":
        return True, ""
    r = settings.get("remote") or {}
    if not r.get("enabled"):
        return False, "Remote access is off. Turn it on in Settings → Phone app on the PC."
    if where != "tailnet":
        return False, "This harness only accepts phones on your Tailscale network."
    if not (key and r.get("key") and hmac.compare_digest(str(key), str(r["key"]))):
        return False, "Wrong or missing access key. Scan the QR code in Settings → Phone app on the PC again."
    return True, ""


# ------------------------------------------------------------ Tailscale on this PC
def tailscale_cli() -> str | None:
    return shutil.which("tailscale") or next(
        (p for p in [r"C:\Program Files\Tailscale\tailscale.exe"] if Path(p).exists()), None)


def tailscale_ip() -> str | None:
    """This PC's Tailscale IPv4, from the CLI or, failing that, from the network adapters."""
    cli = tailscale_cli()
    if cli:
        try:
            out = subprocess.run([cli, "ip", "-4"], capture_output=True, text=True, timeout=8,
                                 creationflags=_NO_WINDOW).stdout.strip().splitlines()
            if out and classify(out[0]) == "tailnet":
                return out[0]
        except Exception:
            pass
    try:
        out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=8, creationflags=_NO_WINDOW).stdout
        return next((ip for ip in re.findall(r"IPv4[^:]*:\s*([\d.]+)", out) if classify(ip) == "tailnet"), None)
    except Exception:
        return None


def tailscale_status() -> str:
    """installed-and-connected | not-connected | not-installed"""
    if tailscale_ip():
        return "connected"
    return "not-connected" if tailscale_cli() else "not-installed"


# ------------------------------------------------------------ links
def base_url(ip: str, port: int) -> str:
    return f"http://{ip}:{port}/"


def browser_link(ip: str, port: int, key: str) -> str:
    return f"{base_url(ip, port)}?key={quote(key)}"


def app_link(ip: str, port: int, key: str) -> str:
    """Opens the Android app and saves this harness in it (scan the QR code with the phone's camera)."""
    return f"{APP_SCHEME}://connect?url={quote(base_url(ip, port), safe='')}&key={quote(key, safe='')}"


def qr_svg(text: str, dark: str = "#1B2433", light: str = "#FFFDF8") -> str:
    import segno

    return segno.make(text, error="m").svg_inline(scale=6, border=2, dark=dark, light=light)


def bind_address() -> str:
    """What run.ps1 binds Streamlit to: every interface when remote access is on (the checks above still turn
    away anyone off the tailnet or without the key), loopback only otherwise."""
    try:
        return "0.0.0.0" if (load_settings().get("remote") or {}).get("enabled") else "127.0.0.1"
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":  # used by run.ps1
    print(bind_address())
