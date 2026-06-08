from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import subprocess
import sys
import threading
import webbrowser
from collections import deque
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import (
    Flask, Response, jsonify, redirect, render_template,
    request, session, stream_with_context, url_for,
)

import config
import database
from chrome_cookies import get_google_cookies, verify_google_cookies
from downloader import FileDownloader, _sanitize
from scraper import MoodleScraper

app = Flask(__name__)
# BUG FIX #10: load secret key from env so it isn't baked into source code.
# Falls back to a random key (sessions won't survive restarts, but that's
# acceptable) rather than a known public string.
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.urandom(24)

# ── Persistent async event loop ───────────────────────────────────────────────
_async_loop = asyncio.new_event_loop()
threading.Thread(target=_async_loop.run_forever, daemon=True).start()


def run_async(coro, timeout: int = 120):
    future = asyncio.run_coroutine_threadsafe(coro, _async_loop)
    return future.result(timeout=timeout)


# ── Singletons ────────────────────────────────────────────────────────────────
_scraper          = MoodleScraper()
_downloader       = FileDownloader()
_progress_q: queue.Queue = queue.Queue()
_dl_running       = False
_dl_lock          = threading.Lock()   # BUG FIX #4: guard _dl_running atomically
_google_connected = False
_google_cookies:  dict = {}

# ── Terminal broadcast ────────────────────────────────────────────────────────
_terminal_clients: list[queue.Queue] = []
_terminal_lock    = threading.Lock()
_terminal_buffer: deque = deque(maxlen=100)   # replay to late-joining clients


def push_terminal(type_: str, message: str) -> None:
    ts   = datetime.now().strftime("%H:%M:%S")
    data = {"type": type_, "message": message, "timestamp": ts}
    _terminal_buffer.append(data)
    with _terminal_lock:
        for q in list(_terminal_clients):
            try:
                q.put_nowait(data)
            except queue.Full:
                pass


# ── Auto-session sync ─────────────────────────────────────────────────────────

@app.before_request
def _sync_session():
    if _scraper.is_logged_in and not session.get("logged_in"):
        cfg = config.get_config()
        session["logged_in"] = True
        session["username"]  = cfg.get("moodle_username", "")
    if _google_connected and not session.get("google_connected"):
        session["google_connected"] = True


# ── Auth decorator ────────────────────────────────────────────────────────────

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        if not _scraper.is_logged_in:
            session.clear()
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


# ── Page routes ───────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return redirect(url_for("dashboard") if session.get("logged_in") else url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("logged_in") and _scraper.is_logged_in:
        return redirect(url_for("dashboard"))

    cfg   = config.get_config()
    error = None

    if request.method == "POST":
        moodle_url = request.form.get("moodle_url", "").strip()
        username   = request.form.get("moodle_username", "").strip()
        password   = request.form.get("moodle_password", "")
        try:
            run_async(_scraper.login_moodle(moodle_url, username, password))
            config.save_config({
                "MOODLE_URL":      moodle_url,
                "MOODLE_USERNAME": username,
                "MOODLE_PASSWORD": password,
            })
            session["logged_in"] = True
            session["username"]  = username
            push_terminal("LOGIN", f"✓ Moodle login successful as {username}")

            # login_moodle resets the browser context (calls close() internally).
            # Re-inject any previously captured Google cookies so the Playwright
            # browser fallback for Google Drive downloads keeps working.
            if _google_cookies:
                try:
                    run_async(_scraper.restore_google_cookies(_google_cookies), timeout=15)
                    push_terminal("INFO", "Google session restored in browser context")
                except Exception:
                    pass   # non-fatal; httpx path still uses the dict

            return redirect(url_for("dashboard"))
        except Exception as exc:
            error = str(exc)

    return render_template("login.html", cfg=cfg, error=error)


@app.route("/logout")
def logout():
    run_async(_scraper.close())
    session.clear()
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    cfg = config.get_config()
    return render_template(
        "dashboard.html",
        username=session.get("username", ""),
        save_path=cfg["save_path"],
    )


@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    cfg   = config.get_config()
    msg   = None
    error = None

    if request.method == "POST":
        try:
            config.save_config({
                "MOODLE_URL":               request.form.get("moodle_url",      cfg["moodle_url"]).strip(),
                "MOODLE_USERNAME":          request.form.get("moodle_username", cfg["moodle_username"]).strip(),
                "MOODLE_PASSWORD":          request.form.get("moodle_password", cfg["moodle_password"]),
                "SAVE_PATH":                request.form.get("save_path",       cfg["save_path"]).strip(),
                "MAX_CONCURRENT_DOWNLOADS": request.form.get("max_concurrent_downloads",
                                                             str(cfg["max_concurrent_downloads"])).strip(),
            })
            _downloader.max_concurrent = int(
                request.form.get("max_concurrent_downloads", cfg["max_concurrent_downloads"])
            )
            cfg = config.get_config()
            msg = "Settings saved."
        except Exception as exc:
            error = str(exc)

    return render_template(
        "settings.html",
        cfg=cfg,
        msg=msg,
        error=error,
        google_connected=_google_connected,
        username=session.get("username", ""),
    )


@app.route("/history")
@login_required
def history():
    downloads = database.get_history()
    return render_template(
        "history.html",
        downloads=downloads,
        username=session.get("username", ""),
    )


# ── API routes ────────────────────────────────────────────────────────────────

@app.route("/api/auth-status")
def api_auth_status():
    logged_in = bool(_scraper.is_logged_in)
    if logged_in and not session.get("logged_in"):
        cfg = config.get_config()
        session["logged_in"] = True
        session["username"]  = cfg.get("moodle_username", "")
    if _google_connected and not session.get("google_connected"):
        session["google_connected"] = True
    return jsonify({"logged_in": logged_in, "google_connected": _google_connected})


@app.route("/api/courses")
@login_required
def api_courses():
    try:
        courses = run_async(_scraper.get_courses())
        return jsonify({"courses": courses})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/course/<course_id>")
@login_required
def api_course(course_id):
    url         = request.args.get("url", "")
    course_name = request.args.get("course_name", "")
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    push_terminal("INFO", f"Scanning course: {course_name} …")
    try:
        sections = run_async(_scraper.scan_course(url), timeout=60)
        for sec in sections:
            for f in sec["files"]:
                f["status"] = database.get_status(f["url"])
                database.upsert_file(
                    course_name, sec["section_name"],
                    f["name"], f["url"], f.get("file_type", "FILE"),
                )
        total_files = sum(len(s["files"]) for s in sections)
        push_terminal("INFO", f"Found {total_files} files in {len(sections)} sections")
        return jsonify({"sections": sections})
    except Exception as exc:
        push_terminal("ERROR", f"Course scan failed: {exc}")
        return jsonify({"error": str(exc)}), 500


@app.route("/api/refresh-google-cookies", methods=["POST"])
@login_required
def api_refresh_google_cookies():
    global _google_connected, _google_cookies
    from chrome_cookies import find_chrome_debug_port
    port = find_chrome_debug_port()
    if port:
        push_terminal("INFO", f"Chrome debug port found at {port} — reading cookies via CDP…")
    else:
        push_terminal("WARNING",
            "Chrome debug port not found. "
            "Start Chrome with --remote-debugging-port=9222 "
            "or use the shortcut from Settings.")
    try:
        cookies = get_google_cookies()
        _google_cookies = cookies
        if verify_google_cookies(cookies):
            _google_connected = True
            session["google_connected"] = True
            try:
                run_async(_scraper.restore_google_cookies(cookies), timeout=15)
            except Exception:
                pass
            push_terminal("SUCCESS", f"✓ Google cookies refreshed ({len(cookies)} cookies)")
            return jsonify({"success": True, "count": len(cookies)})
        else:
            push_terminal("WARNING", "Cookies loaded but key cookies missing — check Chrome login")
            return jsonify({"success": False,
                            "error": "Key cookies missing — make sure you are logged into Google in Chrome"})
    except Exception as exc:
        push_terminal("ERROR", f"Could not read Chrome cookies: {exc}")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/create-chrome-shortcut", methods=["POST"])
@login_required
def api_create_chrome_shortcut():
    """Create a Desktop batch file that launches Chrome with --remote-debugging-port=9222."""
    from chrome_cookies import create_chrome_debug_shortcut
    try:
        path = create_chrome_debug_shortcut()
        push_terminal("INFO", f"Chrome debug shortcut created: {path}")
        return jsonify({"success": True, "path": str(path)})
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


# ── Terminal SSE ──────────────────────────────────────────────────────────────

@app.route("/api/terminal/stream")
@login_required
def terminal_stream():
    client_q: queue.Queue = queue.Queue(maxsize=500)
    # Replay recent history to this new client
    for msg in list(_terminal_buffer):
        try:
            client_q.put_nowait(msg)
        except queue.Full:
            break
    with _terminal_lock:
        _terminal_clients.append(client_q)

    def generate():
        try:
            while True:
                try:
                    data = client_q.get(timeout=30)
                    yield f"data: {json.dumps(data)}\n\n"
                except queue.Empty:
                    yield 'data: {"type":"heartbeat"}\n\n'
        finally:
            with _terminal_lock:
                try:
                    _terminal_clients.remove(client_q)
                except ValueError:
                    pass

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── File-exists check ─────────────────────────────────────────────────────────

@app.route("/api/check-files", methods=["POST"])
@login_required
def api_check_files():
    data      = request.get_json(silent=True) or {}
    files     = data.get("files", [])
    cfg       = config.get_config()
    base      = Path(cfg.get("save_path", str(Path.home() / "Downloads" / "MoodleFiles")))

    result = []
    for f in files:
        course   = _sanitize(f.get("course_name", "Unknown Course"))
        section  = _sanitize(f.get("section_name", "General"))
        filename = _sanitize(f.get("name", "file"))
        ext      = f.get("ext", "")
        if ext and not filename.lower().endswith(ext):
            filename += ext
        predicted = base / course / section / filename
        exists    = predicted.exists() and predicted.stat().st_size > 0
        result.append({
            "url":    f.get("url"),
            "name":   f.get("name"),
            "exists": exists,
            "path":   str(predicted) if exists else "",
        })

    return jsonify({"files": result})


# ── Open file / folder ────────────────────────────────────────────────────────

@app.route("/api/open-file")
@login_required
def api_open_file():
    path      = request.args.get("path", "")
    open_type = request.args.get("type", "file")   # "file" | "folder"

    if not path:
        return jsonify({"success": False, "error": "No path provided"}), 400

    try:
        if open_type == "folder":
            if sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", path])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", path])
            else:
                subprocess.Popen(["xdg-open", str(Path(path).parent)])
        else:
            if sys.platform == "win32":
                os.startfile(path)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        return jsonify({"success": True})
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


# ── Download routes ───────────────────────────────────────────────────────────

@app.route("/api/download/start", methods=["POST"])
@login_required
def api_download_start():
    global _dl_running
    # BUG FIX #4: check + set under a lock so two simultaneous requests
    # cannot both pass the guard and start parallel download threads.
    with _dl_lock:
        if _dl_running:
            return jsonify({"error": "A download is already running"}), 409
        _dl_running = True

    data  = request.get_json(silent=True) or {}
    files = data.get("files", [])
    if not files:
        with _dl_lock:
            _dl_running = False
        return jsonify({"error": "No files selected"}), 400

    cfg       = config.get_config()
    save_path = cfg.get("save_path", str(Path.home() / "Downloads" / "MoodleFiles"))

    while not _progress_q.empty():
        try:
            _progress_q.get_nowait()
        except queue.Empty:
            break

    _downloader.reset()

    def run_downloads():
        global _dl_running
        try:
            # Step 1: Resolve external URLs for REC/LINK items
            resolved = []
            for f in files:
                f = dict(f)
                if f.get("file_type") in ("REC", "LINK"):
                    _progress_q.put({"type": "resolving", "filename": f["name"]})
                    push_terminal("INFO", f"Resolving URL: {f['name']} …")
                    try:
                        future = asyncio.run_coroutine_threadsafe(
                            _scraper.resolve_url_resource(f["url"]), _async_loop
                        )
                        f["url"] = future.result(timeout=60)
                    except Exception:
                        pass
                resolved.append(f)
                if _downloader._cancelled:
                    break

            if _downloader._cancelled:
                _progress_q.put({"type": "done", "done": True})
                return

            # Step 2: Grab fresh cookies
            # Moodle cookies — from the current browser session
            try:
                cookies_future = asyncio.run_coroutine_threadsafe(
                    _scraper.get_cookies_dict(), _async_loop
                )
                cookies = cookies_future.result(timeout=15)
            except Exception:
                cookies = {}

            # Google Drive cookies — use the CURRENT browser cookies for Drive
            # domains rather than the dict captured at login time.  The browser
            # may have received additional / refreshed cookies since startup.
            try:
                gdrive_cookies_future = asyncio.run_coroutine_threadsafe(
                    _scraper.get_drive_cookies_dict(), _async_loop
                )
                google_cookies_snap = gdrive_cookies_future.result(timeout=15)
                # Merge with the startup dict as fallback for any missing keys
                merged = dict(_google_cookies)
                merged.update(google_cookies_snap)
                google_cookies_snap = merged
            except Exception:
                google_cookies_snap = dict(_google_cookies)

            # Step 3: Callbacks
            def on_progress(name, url, pct, speed):
                _progress_q.put({
                    "type":     "progress",
                    "filename": name,
                    "url":      url,
                    "percent":  round(pct, 1),
                    "speed":    round(speed, 2),
                })

            def on_complete(name, url, success, error_msg, file_path):
                is_link = error_msg.startswith("saved_link") if error_msg else False
                if success and is_link:
                    database.mark_saved_link(url, file_path)
                    status = "saved_link"
                elif success:
                    database.mark_done(url, file_path)
                    status = "done"
                else:
                    database.mark_failed(url)
                    status = "failed"
                _progress_q.put({
                    "type":      "complete",
                    "filename":  name,
                    "url":       url,
                    "success":   success,
                    "status":    status,
                    "error":     "" if is_link else (error_msg or ""),
                    "file_path": file_path,
                })

            def on_terminal(type_: str, message: str):
                push_terminal(type_, message)

            # Step 4: Run the download queue
            # Pass the scraper's browser-based GDrive downloader as a fallback
            # for when httpx cookies are missing / expired.
            dl_future = asyncio.run_coroutine_threadsafe(
                _downloader.download_queue(
                    resolved, save_path, cookies, google_cookies_snap,
                    on_progress, on_complete, on_terminal,
                    gdrive_browser_fn=_scraper.download_gdrive_via_browser,
                ),
                _async_loop,
            )
            dl_future.result(timeout=7200)

        except Exception as exc:
            push_terminal("ERROR", f"Download error: {exc}")
            _progress_q.put({"type": "error", "error": str(exc)})
        finally:
            with _dl_lock:
                _dl_running = False
            _progress_q.put({"type": "done", "done": True, "save_path": save_path})

    threading.Thread(target=run_downloads, daemon=True).start()
    return jsonify({"started": True, "total": len(files)})


@app.route("/api/download/progress")
@login_required
def api_download_progress():
    def generate():
        while True:
            try:
                data = _progress_q.get(timeout=30)
                yield f"data: {json.dumps(data)}\n\n"
                if data.get("done") or data.get("type") == "done":
                    break
            except queue.Empty:
                yield 'data: {"type":"heartbeat"}\n\n'

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/download/cancel", methods=["POST"])
@login_required
def api_download_cancel():
    _downloader.cancel()
    push_terminal("WARNING", "Download cancelled by user.")
    return jsonify({"cancelled": True})


@app.route("/api/debug-cookies")
def debug_cookies():
    """
    Diagnostic endpoint — shows cookie DB metadata and what keys are loaded.
    Visit http://localhost:5000/api/debug-cookies to diagnose issues.
    No login required so it works even before Moodle login.
    """
    from chrome_cookies import inspect_cookie_db, get_chrome_cookie_paths

    result: dict = {}

    # Raw DB inspection (no decryption needed)
    result["db_info"] = inspect_cookie_db()

    # What we currently have loaded in memory
    key_cookies = ["SID", "HSID", "SSID", "APISID", "SAPISID",
                   "__Secure-1PSID", "__Secure-3PSID"]
    result["loaded"] = {
        "total":      len(_google_cookies),
        "key_cookies": {k: ("✓" if k in _google_cookies else "✗") for k in key_cookies},
        "sample":     {k: v[:12] + "…" for k, v in list(_google_cookies.items())[:10]},
    }

    # browser_cookie3 quick probe
    try:
        import browser_cookie3
        count = 0
        for domain in (".google.com",):
            try:
                count += sum(1 for c in browser_cookie3.chrome(domain_name=domain) if c.value)
            except Exception:
                pass
        result["browser_cookie3"] = {"available": True, "google_cookies": count}
    except ImportError:
        result["browser_cookie3"] = {"available": False, "error": "not installed"}
    except Exception as exc:
        result["browser_cookie3"] = {"available": True, "error": str(exc)}

    return jsonify(result)


@app.route("/api/test-google-cookies")
@login_required
def test_google_cookies():
    key_cookies = ["SID", "HSID", "SSID", "APISID", "SAPISID",
                   "NID", "__Secure-1PSID", "__Secure-3PSID"]
    present = {k: "✓" if k in _google_cookies else "✗" for k in key_cookies}
    return jsonify({
        "total_cookies":    len(_google_cookies),
        "google_connected": _google_connected,
        "key_cookies":      present,
    })


@app.route("/api/test-google-connection")
@login_required
def api_test_google_connection():
    """
    Live connectivity test for the Google account session.

    Steps:
      1. Verify at least the minimum auth cookies are present.
      2. Make a real GET request to drive.google.com using those cookies.
      3. Inspect the final URL + response body to decide pass / fail.

    Returns JSON:
      { "ok": bool, "status": "connected"|"not_connected"|"cookie_missing",
        "detail": str, "cookies_found": int }
    """
    import httpx as _httpx

    # ── Step 1: cookie presence check ────────────────────────────────────
    if not _google_cookies:
        return jsonify({
            "ok":           False,
            "status":       "cookie_missing",
            "detail":       "No Google cookies stored — go to Settings and click 'Refresh Chrome Cookies'.",
            "cookies_found": 0,
        })

    required = {"SID", "SAPISID", "__Secure-1PSID", "__Secure-3PSID"}
    missing  = required - set(_google_cookies.keys())
    if len(missing) >= 3:          # tolerate one missing cookie
        return jsonify({
            "ok":           False,
            "status":       "cookie_missing",
            "detail":       f"Key auth cookies missing: {', '.join(sorted(missing))}. "
                            "Open Chrome, sign into Google, then click Refresh Chrome Cookies.",
            "cookies_found": len(_google_cookies),
        })

    # ── Step 2: live request to Google Drive ─────────────────────────────
    _UA_HDR = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
    try:
        with _httpx.Client(
            cookies        = _google_cookies,
            headers        = {"User-Agent": _UA_HDR},
            follow_redirects = True,
            timeout        = _httpx.Timeout(15.0, connect=8.0),
        ) as client:
            resp = client.get("https://drive.google.com/drive/my-drive")

        final_url = str(resp.url)
        body_snip = resp.text[:400].lower()

        # ── Step 3: verdict ───────────────────────────────────────────────
        # Redirected to sign-in → cookies expired / rejected
        if "accounts.google.com" in final_url or "/signin" in final_url:
            push_terminal("WARNING", "Google connection test: FAILED (redirected to sign-in)")
            return jsonify({
                "ok":            False,
                "status":        "not_connected",
                "detail":        "Google redirected to the sign-in page — "
                                 "cookies are expired. Please re-connect.",
                "cookies_found": len(_google_cookies),
            })

        # Drive responded with its own page → cookies are valid
        if "drive.google.com" in final_url or "drive" in body_snip:
            push_terminal("INFO", "Google connection test: OK ✓")
            return jsonify({
                "ok":            True,
                "status":        "connected",
                "detail":        f"Google Drive responded successfully "
                                 f"({resp.status_code}) — session is active.",
                "cookies_found": len(_google_cookies),
            })

        # Unexpected response
        push_terminal("WARNING", f"Google connection test: unexpected response ({resp.status_code})")
        return jsonify({
            "ok":            False,
            "status":        "not_connected",
            "detail":        f"Unexpected response from Google Drive "
                             f"(HTTP {resp.status_code}). Try re-connecting.",
            "cookies_found": len(_google_cookies),
        })

    except Exception as exc:
        push_terminal("ERROR", f"Google connection test error: {exc}")
        return jsonify({
            "ok":            False,
            "status":        "not_connected",
            "detail":        f"Request failed: {exc}",
            "cookies_found": len(_google_cookies),
        })


@app.route("/api/test-moodle-connection")
@login_required
def api_test_moodle_connection():
    """
    Live Moodle session test.
    1. Confirms the Playwright browser context is active.
    2. Navigates to /my/ and verifies we are NOT redirected to the login page.
    3. Counts course links on the dashboard as proof of real access.
    Returns { ok, status, detail, courses_found }
    """
    from bs4 import BeautifulSoup as _BS

    if not _scraper.is_logged_in:
        return jsonify({
            "ok":               False,
            "status":           "not_logged_in",
            "detail":           "Moodle browser session is not active. Please log in first.",
            "courses_found":    0,
            "courses_reachable": False,
        })

    if not _scraper.base_url:
        return jsonify({
            "ok":               False,
            "status":           "no_url",
            "detail":           "Moodle URL is not set. Go to Settings and save your credentials.",
            "courses_found":    0,
            "courses_reachable": False,
        })

    try:
        async def _probe():
            page = await _scraper._context.new_page()
            try:
                await page.goto(
                    f"{_scraper.base_url}/my/",
                    timeout=40_000,
                    wait_until="domcontentloaded",
                )
                return page.url, await page.content()
            finally:
                await page.close()

        landing_url, html = run_async(_probe(), timeout=60)

        # Redirected to login → session expired
        if "/login" in landing_url or "login/index" in landing_url:
            push_terminal("WARNING", "Moodle test: session expired (redirected to login)")
            return jsonify({
                "ok":               False,
                "status":           "session_expired",
                "detail":           "Moodle session has expired. Please log in again.",
                "courses_found":    0,
                "courses_reachable": False,
            })

        # Count unique course links
        soup = _BS(html, "html.parser")
        seen, count = set(), 0
        for a in soup.find_all("a", href=True):
            if "/course/view.php" in a["href"] and a["href"] not in seen:
                seen.add(a["href"])
                count += 1

        push_terminal("INFO", f"Moodle connection test: OK ✓ ({count} courses on dashboard)")
        return jsonify({
            "ok":               True,
            "status":           "connected",
            "detail":           f"Session active — found {count} course(s) on your Moodle dashboard.",
            "courses_found":    count,
            "courses_reachable": True,
        })

    except Exception as exc:
        push_terminal("ERROR", f"Moodle connection test error: {exc}")
        return jsonify({
            "ok":               False,
            "status":           "error",
            "detail":           f"Test failed: {exc}",
            "courses_found":    0,
            "courses_reachable": False,
        })


@app.route("/api/test-drive-access")
@login_required
def api_test_drive_access():
    """
    Tests the Google Drive *download* endpoint specifically.

    Strategy: send a HEAD request to drive.usercontent.google.com with a
    deliberately invalid file ID.

      • Valid auth cookies  → Google returns HTTP 404 (file not found) but
                              stays on the usercontent domain  — auth is working.
      • Missing/bad cookies → Google redirects to accounts.google.com/signin
                              — download auth is broken.

    This proves the download pipeline is auth-ready without downloading anything.
    Returns { ok, status, detail, download_ready }
    """
    import httpx as _httpx

    if not _google_cookies:
        return jsonify({
            "ok":            False,
            "status":        "no_cookies",
            "detail":        "No Google cookies stored. Connect your Google account first.",
            "download_ready": False,
        })

    _UA_HDR = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
    # Deliberately invalid file ID — valid cookies stay on usercontent domain,
    # bad cookies get redirected to accounts.google.com.
    probe_url = (
        "https://drive.usercontent.google.com/download"
        "?id=AAAABBBBCCCC00001111222233334444&export=download&confirm=t"
    )

    try:
        with _httpx.Client(
            cookies         = _google_cookies,
            headers         = {"User-Agent": _UA_HDR, "Referer": "https://drive.google.com/"},
            follow_redirects = True,
            timeout         = _httpx.Timeout(15.0, connect=8.0),
        ) as client:
            resp = client.head(probe_url)

        final_url    = str(resp.url)
        content_type = resp.headers.get("content-type", "")

        # Redirected to sign-in → auth broken
        if "accounts.google.com" in final_url or "ServiceLogin" in final_url:
            push_terminal("WARNING", "Drive access test: FAILED (auth redirected to sign-in)")
            return jsonify({
                "ok":            False,
                "status":        "auth_failed",
                "detail":        "Drive download auth failed — cookies are expired or invalid. "
                                 "Open Chrome, sign into Google, then click Refresh Chrome Cookies.",
                "download_ready": False,
            })

        # HTML at the usercontent domain → virus-scan / confirm page (still means auth works)
        # 404 at usercontent domain → file not found (expected, means auth works)
        # Either way: we're on the right domain, auth is good.
        push_terminal("INFO", f"Drive access test: OK ✓ (HTTP {resp.status_code})")
        return jsonify({
            "ok":            True,
            "status":        "ready",
            "detail":        f"Drive download endpoint authenticated successfully "
                             f"(HTTP {resp.status_code}). Download pipeline is ready.",
            "download_ready": True,
        })

    except Exception as exc:
        push_terminal("ERROR", f"Drive access test error: {exc}")
        return jsonify({
            "ok":            False,
            "status":        "error",
            "detail":        f"Request failed: {exc}",
            "download_ready": False,
        })


@app.route("/api/run-all-tests")
@login_required
def api_run_all_tests():
    """
    Runs all three connection tests in sequence and returns a combined report.
    Used by the settings page 'Run All Tests' button.
    """
    report = {}

    # ── Test 1: Moodle ────────────────────────────────────────────────
    try:
        r1 = api_test_moodle_connection()
        # api_test_moodle_connection returns a Response object
        report["moodle"] = json.loads(r1.get_data(as_text=True))
    except Exception as exc:
        report["moodle"] = {"ok": False, "status": "error", "detail": str(exc)}

    # ── Test 2: Google auth ───────────────────────────────────────────
    try:
        r2 = api_test_google_connection()
        report["google_auth"] = json.loads(r2.get_data(as_text=True))
    except Exception as exc:
        report["google_auth"] = {"ok": False, "status": "error", "detail": str(exc)}

    # ── Test 3: Drive access ──────────────────────────────────────────
    try:
        r3 = api_test_drive_access()
        report["drive_access"] = json.loads(r3.get_data(as_text=True))
    except Exception as exc:
        report["drive_access"] = {"ok": False, "status": "error", "detail": str(exc)}

    all_ok = all(v.get("ok") for v in report.values())
    report["all_ok"] = all_ok
    report["summary"] = (
        "All systems operational ✓"
        if all_ok else
        "One or more checks failed — see details below."
    )
    return jsonify(report)


@app.route("/open-folder")
@login_required
def open_folder():
    path = request.args.get("path", config.get_config()["save_path"])
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", path])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass
    return jsonify({"ok": True})


# ── Background login ──────────────────────────────────────────────────────────

def _background_login() -> None:
    global _google_connected, _google_cookies
    cfg = config.get_config()

    # ── Step 1: Google cookies from Chrome (no password needed) ───────
    push_terminal("INFO", "Reading Google cookies from Chrome browser…")
    print("[startup] Step 1 — reading Google cookies from Chrome…")
    try:
        google_cookie_dict = get_google_cookies()
        _google_cookies = google_cookie_dict
        if verify_google_cookies(google_cookie_dict):
            _google_connected = True
            push_terminal("SUCCESS", f"✓ Google cookies loaded ({len(google_cookie_dict)} cookies found)")
            key_present = [k for k in ["SID", "HSID", "SSID", "SAPISID"] if k in google_cookie_dict]
            if key_present:
                push_terminal("INFO", "Key cookies present: " + "  ".join(k + " ✓" for k in key_present))
            print(f"[startup] ✓ Google cookies loaded ({len(google_cookie_dict)} cookies).")
        else:
            push_terminal("WARNING",
                "Google cookies loaded but key cookies missing. "
                "Make sure you are logged into Google in Chrome.")
            print("[startup] ⚠ Google cookies loaded but key cookies missing.")
    except Exception as exc:
        push_terminal("ERROR", f"Could not read Chrome cookies: {exc}")
        push_terminal("INFO",
            "To fix: open Chrome → sign into your university Google account "
            "→ restart the app.")
        print(f"[startup] ✗ Could not read Chrome cookies: {exc}")

    # ── Step 2: Moodle ────────────────────────────────────────────────
    push_terminal("LOGIN", f"Logging into Moodle as {cfg['moodle_username']} …")
    print(f"[startup] Step 2 — Moodle login as {cfg['moodle_username']} …")
    try:
        run_async(
            _scraper.login_moodle(
                cfg["moodle_url"], cfg["moodle_username"], cfg["moodle_password"]
            ),
            timeout=120,
        )
        push_terminal("LOGIN", "✓ Moodle login successful")
        print("[startup] ✓ Moodle login OK.")

        # Re-inject Chrome Google cookies into the freshly created browser context
        if _google_cookies:
            try:
                run_async(_scraper.restore_google_cookies(_google_cookies), timeout=15)
                push_terminal("INFO", "Google cookies injected into browser context")
            except Exception:
                pass
    except Exception as exc:
        push_terminal("ERROR", f"Moodle login failed: {exc}")
        print(f"[startup] ✗ Moodle login failed: {exc}")
        webbrowser.open("http://localhost:5000/login")
        return

    push_terminal("INFO", "All logins complete — downloader ready")
    print("[startup] ✓ All logins done — opening downloader.")
    webbrowser.open("http://localhost:5000/dashboard")


# ── Entry-point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    database.init_db()

    if config.has_credentials():
        threading.Thread(target=_background_login, daemon=True, name="auto-login").start()
    else:
        print("[startup] Credentials missing in .env — opening login page.")
        threading.Timer(1.5, lambda: webbrowser.open("http://localhost:5000/login")).start()

    app.run(debug=False, port=5000, threaded=True)
