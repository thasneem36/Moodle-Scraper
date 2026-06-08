from __future__ import annotations

"""
Chrome cookie reader — handles Chrome v127+ App Bound Encryption (v20 prefix).

Chrome v127+ encrypts every cookie with "App Bound Encryption" (v20 prefix).
These cookies can ONLY be decrypted by Chrome itself.  The only way to read
them externally is to ask Chrome via the Chrome DevTools Protocol (CDP).

Strategy (in order):
  1. browser_cookie3        — works on Chrome < v127 (v10/v11 cookies)
  2. CDP Network.getCookies — works on all Chrome versions as long as Chrome
                              is running with --remote-debugging-port=XXXX
                              Uses websocket-client to call the CDP directly,
                              which returns cookies already decrypted by Chrome.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path


# ── Public API ───────────────────────────────────────────────────────────────

def get_google_cookies() -> dict:
    """Return a dict of Google auth cookies from Chrome."""
    errors: list[str] = []

    # Strategy 1: browser_cookie3  (fast path; works for v10/v11)
    try:
        cookies = _try_browser_cookie3()
        if cookies:
            print(f"[chrome_cookies] Strategy 1 (browser_cookie3): {len(cookies)} cookies")
            return cookies
    except Exception as exc:
        errors.append(f"browser_cookie3: {exc}")
        print(f"[chrome_cookies] Strategy 1 failed: {exc}")

    # Strategy 2: CDP via websocket Network.getCookies (works for v20)
    try:
        cookies = _try_cdp_via_websocket()
        if cookies:
            print(f"[chrome_cookies] Strategy 2 (CDP websocket): {len(cookies)} cookies")
            return cookies
    except Exception as exc:
        errors.append(f"CDP: {exc}")
        print(f"[chrome_cookies] Strategy 2 failed: {exc}")

    # Both strategies failed — build a helpful error message
    debug_port = find_chrome_debug_port()
    if debug_port is None:
        fix_hint = (
            "Chrome is not running with a debugging port. "
            "Start Chrome once with: "
            "chrome.exe --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 "
            "(or use the helper shortcut). "
            "After that, restart this app."
        )
    else:
        fix_hint = f"Debug port {debug_port} was found but cookie read failed."

    raise Exception(
        "Could not read Google cookies from Chrome. "
        f"{fix_hint} "
        f"(Internal: {'; '.join(errors)})"
    )


def verify_google_cookies(cookie_dict: dict) -> bool:
    important = ["SID", "HSID", "SSID", "APISID", "SAPISID"]
    return sum(1 for k in important if k in cookie_dict) >= 2


# ── Strategy 1: browser_cookie3 ──────────────────────────────────────────────

def _try_browser_cookie3() -> dict:
    import browser_cookie3  # raises ImportError if not installed

    cookie_dict: dict = {}
    for domain in (".google.com", "drive.usercontent.google.com"):
        try:
            for c in browser_cookie3.chrome(domain_name=domain):
                if c.value:
                    cookie_dict[c.name] = c.value
        except Exception:
            pass

    if not cookie_dict:
        raise Exception("browser_cookie3 returned 0 cookies (all cookies are likely v20 encrypted)")

    return cookie_dict


# ── Strategy 2: CDP via websocket-client (Network.getCookies) ────────────────

_GOOGLE_URLS = [
    "https://google.com",
    "https://www.google.com",
    "https://accounts.google.com",
    "https://drive.google.com",
    "https://drive.usercontent.google.com",
    "https://docs.google.com",
]

_DRIVE_KEY_COOKIES = [
    "__Secure-1PSID",
    "__Secure-3PSID",
    "SAPISID",
    "SSID",
    "SID",
]


def _try_cdp_via_websocket() -> dict:
    """
    Use Chrome DevTools Protocol via websocket-client to call
    Network.getCookies(urls=[...]).  This queries Chrome's cookie store
    directly (all v20 cookies are already decrypted in Chrome's memory)
    and returns every cookie that would be sent to those URLs.

    Chrome must be running with --remote-debugging-port=XXXX
    and --remote-allow-origins=* (both flags are in the created shortcut).
    """
    import json
    import threading
    import urllib.request

    import websocket  # websocket-client

    port = find_chrome_debug_port()
    if port is None:
        raise Exception(
            "Chrome does not have a remote debugging port open. "
            "Use the 'Create Desktop Shortcut' button in Settings, "
            "then close Chrome and reopen it with that shortcut."
        )

    # Pick a target (tab) to send CDP commands to
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/json", timeout=5
    ) as resp:
        targets = json.loads(resp.read())

    if not targets:
        raise Exception("No Chrome tabs found on CDP port")

    ws_url = targets[0].get("webSocketDebuggerUrl")
    if not ws_url:
        raise Exception("No webSocketDebuggerUrl in CDP target list")

    # Try connecting with different origins — Chrome's policy depends on
    # whether it was started with --remote-allow-origins.
    # Try localhost first (often more permissive), then 127.0.0.1.
    last_error = ""
    for origin in (f"http://localhost:{port}", f"http://127.0.0.1:{port}"):
        result = _cdp_get_cookies_ws(ws_url, origin)
        if result is not None:
            collected, err = result
            if err:
                last_error = err
                continue
            if collected is not None:
                cookie_dict = {c["name"]: c["value"] for c in collected if c.get("value")}
                print(f"[chrome_cookies] CDP collected {len(cookie_dict)} cookies")
                print(f"[chrome_cookies] Keys (first 15): {list(cookie_dict.keys())[:15]}")

                found_drive = [k for k in _DRIVE_KEY_COOKIES if k in cookie_dict]
                print(f"[chrome_cookies] Drive key cookies present: {found_drive}")

                if not found_drive and not cookie_dict:
                    raise Exception(
                        "CDP returned 0 cookies. "
                        "Make sure you are logged into Google in Chrome."
                    )
                if not found_drive:
                    raise Exception(
                        "Drive-specific cookies missing. "
                        "Open drive.google.com in Chrome and sign in, "
                        "then click Refresh Chrome Cookies."
                    )
                return cookie_dict

    # Both origins failed — likely Chrome needs --remote-allow-origins
    raise Exception(
        f"WebSocket origin rejected by Chrome. "
        "Chrome must be started with --remote-allow-origins=* flag. "
        "Click 'Create Desktop Shortcut' in Settings, close Chrome, "
        "and reopen it using that shortcut. "
        f"(Last error: {last_error})"
    )


def _cdp_get_cookies_ws(
    ws_url: str, origin: str
) -> tuple[list | None, str] | None:
    """
    Open a WebSocket to ws_url with the given origin and send
    Network.getCookies.  Returns (cookies_list, "") on success,
    (None, error_str) on error.
    """
    import json
    import threading
    import websocket

    collected: list = []
    done = threading.Event()
    error_box: list[str] = []

    def on_message(ws_conn, message: str) -> None:
        try:
            data = json.loads(message)
            if data.get("id") == 1:
                collected.extend(data.get("result", {}).get("cookies", []))
                done.set()
        except Exception:
            done.set()

    def on_error(ws_conn, error) -> None:
        error_box.append(str(error))
        done.set()

    def on_open(ws_conn) -> None:
        ws_conn.send(json.dumps({
            "id": 1,
            "method": "Network.getCookies",
            "params": {"urls": _GOOGLE_URLS},
        }))

    ws_app = websocket.WebSocketApp(
        ws_url,
        on_open=on_open,
        on_message=on_message,
        on_error=on_error,
    )
    t = threading.Thread(
        target=ws_app.run_forever,
        kwargs={"origin": origin},
        daemon=True,
    )
    t.start()
    done.wait(timeout=8)
    ws_app.close()

    if error_box:
        return None, error_box[0]
    if not done.is_set():
        return None, "timeout waiting for CDP response"
    return collected, ""


# ── Chrome debug-port detection ───────────────────────────────────────────────

def find_chrome_debug_port() -> int | None:
    """
    Return Chrome's remote debugging port, or None if Chrome is not running
    with remote debugging enabled.

    Chrome writes a DevToolsActivePort file to the User Data directory when
    it starts with --remote-debugging-port.  We also scan the well-known
    default ports as a fallback.
    """
    # 1. Check DevToolsActivePort file (most reliable)
    udd = _chrome_user_data_dir()
    if udd:
        port_file = udd / "DevToolsActivePort"
        if port_file.exists():
            try:
                first_line = port_file.read_text().splitlines()[0].strip()
                port = int(first_line)
                if _is_chrome_cdp_port(port):
                    return port
            except Exception:
                pass

    # 2. Scan well-known ports
    for port in (9222, 9223, 9224, 9225, 9226):
        if _is_chrome_cdp_port(port):
            return port

    return None


def _is_chrome_cdp_port(port: int) -> bool:
    """Return True if a Chrome CDP endpoint is listening on this port."""
    try:
        import urllib.request
        url = f"http://127.0.0.1:{port}/json/version"
        with urllib.request.urlopen(url, timeout=1) as resp:
            return resp.status == 200
    except Exception:
        return False


# ── Helper: create Chrome debugging shortcut ─────────────────────────────────

def create_chrome_debug_shortcut() -> Path:
    """
    Create a Windows batch file on the Desktop that launches Chrome with
    remote debugging enabled.  Returns the path to the created file.
    Checks both the standard Desktop path and the OneDrive Desktop path.
    """
    chrome_exe = _find_chrome_exe()

    # Prefer the real Desktop (may be in OneDrive on Windows 11)
    desktop_candidates = [
        Path(os.environ.get("USERPROFILE", "")) / "OneDrive" / "Desktop",
        Path(os.environ.get("USERPROFILE", "")) / "Desktop",
        Path.home() / "OneDrive" / "Desktop",
        Path.home() / "Desktop",
    ]
    desktop = next((p for p in desktop_candidates if p.is_dir()), Path.home())
    bat_path = desktop / "Chrome (Moodle Debug).bat"

    content = (
        "@echo off\n"
        f'start "" "{chrome_exe}" '
        "--remote-debugging-port=9222 "
        "--remote-debugging-address=127.0.0.1 "
        "--remote-allow-origins=*\n"
    )
    bat_path.write_text(content, encoding="utf-8")
    return bat_path


def _find_chrome_exe() -> Path:
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Google/Chrome/Application/chrome.exe",
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    for p in candidates:
        if p.exists():
            return p
    return Path("chrome")   # fallback — rely on PATH


# ── Helpers shared with diagnostics ──────────────────────────────────────────

def _chrome_user_data_dir() -> Path | None:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/User Data"
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support/Google/Chrome"
    else:
        base = Path.home() / ".config/google-chrome"
    return base if base.exists() else None


def get_chrome_cookie_paths() -> list[Path]:
    base = _chrome_user_data_dir()
    if base is None:
        return []
    return [
        base / "Default/Network/Cookies",
        base / "Default/Cookies",
        base / "Profile 1/Network/Cookies",
        base / "Profile 1/Cookies",
    ]


def find_chrome_cookie_path() -> Path | None:
    return next((p for p in get_chrome_cookie_paths() if p.exists()), None)


def inspect_cookie_db() -> dict:
    """Read cookie DB metadata without decrypting (used by debug route)."""
    cookie_path = find_chrome_cookie_path()
    if not cookie_path:
        return {
            "error": "Cookie DB not found",
            "paths_checked": [str(p) for p in get_chrome_cookie_paths()],
        }

    tmp = tempfile.mktemp(suffix=".db")
    shutil.copy2(cookie_path, tmp)
    try:
        conn = sqlite3.connect(tmp)
        cur = conn.cursor()

        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]

        cur.execute("PRAGMA table_info(cookies)")
        columns = [r[1] for r in cur.fetchall()]
        host_col = "host_key" if "host_key" in columns else "host"

        cur.execute("SELECT COUNT(*) FROM cookies")
        total = cur.fetchone()[0]

        cur.execute(f"""
            SELECT {host_col}, name, value, encrypted_value
            FROM cookies
            WHERE {host_col} LIKE '%.google%'
               OR {host_col} LIKE '%drive.usercontent%'
        """)
        rows = cur.fetchall()
        conn.close()

        prefix_counts: dict = {}
        for _, _, value, enc in rows:
            if value:
                prefix_counts["plaintext"] = prefix_counts.get("plaintext", 0) + 1
            elif enc:
                p = enc[:3].decode("latin-1", errors="replace")
                prefix_counts[p] = prefix_counts.get(p, 0) + 1

        return {
            "cookie_db_path":         str(cookie_path),
            "total_cookies":          total,
            "google_cookies_in_db":   len(rows),
            "encryption_prefixes":    prefix_counts,
            "v20_note": (
                "v20 = Chrome v127+ App Bound Encryption. "
                "Must use CDP to read these."
                if "v20" in prefix_counts else ""
            ),
            "cdp_port": find_chrome_debug_port(),
        }
    finally:
        os.unlink(tmp)
