from __future__ import annotations

import asyncio
import json
import queue
import subprocess
import sys
import threading
import webbrowser
from functools import wraps
from pathlib import Path

from flask import (
    Flask, Response, jsonify, redirect, render_template,
    request, session, stream_with_context, url_for,
)

import config
import database
from downloader import FileDownloader
from scraper import MoodleScraper

app = Flask(__name__)
app.secret_key = "moodle-dl-flask-secret-2024"

# ── Persistent async event loop ───────────────────────────────────────────────
_async_loop = asyncio.new_event_loop()
threading.Thread(target=_async_loop.run_forever, daemon=True).start()


def run_async(coro, timeout: int = 120):
    """Submit a coroutine to the persistent loop and block until result."""
    future = asyncio.run_coroutine_threadsafe(coro, _async_loop)
    return future.result(timeout=timeout)


# ── Singletons ────────────────────────────────────────────────────────────────
_scraper          = MoodleScraper()
_downloader       = FileDownloader()
_progress_q: queue.Queue = queue.Queue()
_dl_running       = False   # guard against concurrent download starts
_google_connected = False   # module-level flag (survives across requests)
_google_cookies:  dict = {} # Google auth cookies captured after Drive login


# ── Auto-session sync ─────────────────────────────────────────────────────────

@app.before_request
def _sync_session():
    """Populate Flask session when Playwright is already logged in (e.g. auto-login)."""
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
            # Persist to .env so next startup can auto-login
            config.save_config({
                "MOODLE_URL":      moodle_url,
                "MOODLE_USERNAME": username,
                "MOODLE_PASSWORD": password,
            })
            session["logged_in"] = True
            session["username"]  = username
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
                "GOOGLE_EMAIL":             request.form.get("google_email",    cfg["google_email"]).strip(),
                "GOOGLE_PASSWORD":          request.form.get("google_password", cfg["google_password"]),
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
    """Polled by the login page to detect when background auto-login finishes."""
    logged_in = bool(_scraper.is_logged_in)
    if logged_in and not session.get("logged_in"):
        cfg = config.get_config()
        session["logged_in"] = True
        session["username"]  = cfg.get("moodle_username", "")
    if _google_connected and not session.get("google_connected"):
        session["google_connected"] = True
    return jsonify({
        "logged_in":       logged_in,
        "google_connected": _google_connected,
    })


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
    try:
        sections = run_async(_scraper.scan_course(url), timeout=60)
        for sec in sections:
            for f in sec["files"]:
                f["status"] = database.get_status(f["url"])
                database.upsert_file(
                    course_name,
                    sec["section_name"],
                    f["name"],
                    f["url"],
                    f.get("file_type", "FILE"),
                )
        return jsonify({"sections": sections})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/connect-google", methods=["POST"])
@login_required
def api_connect_google():
    global _google_connected, _google_cookies
    cfg      = config.get_config()
    data     = request.get_json(silent=True) or {}
    email    = data.get("email", "").strip()    or cfg.get("google_email", "")
    password = data.get("password", "").strip() or cfg.get("google_password", "")

    if not email or not password:
        return jsonify({"success": False, "error": "Google credentials not found in .env"}), 400

    try:
        google_cookie_dict          = run_async(_scraper.login_google(email, password), timeout=90)
        _google_connected           = True
        _google_cookies             = google_cookie_dict
        session["google_connected"] = True
        return jsonify({"success": True, "cookies_captured": len(_google_cookies)})
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


# ── Download routes ───────────────────────────────────────────────────────────

@app.route("/api/download/start", methods=["POST"])
@login_required
def api_download_start():
    global _dl_running
    if _dl_running:
        return jsonify({"error": "A download is already running"}), 409

    data  = request.get_json(silent=True) or {}
    files = data.get("files", [])
    if not files:
        return jsonify({"error": "No files selected"}), 400

    cfg       = config.get_config()
    save_path = cfg.get("save_path", str(Path.home() / "Downloads" / "MoodleFiles"))

    while not _progress_q.empty():
        try:
            _progress_q.get_nowait()
        except queue.Empty:
            break

    _downloader.reset()
    _dl_running = True

    def run_downloads():
        global _dl_running
        try:
            # Step 1: Resolve external URLs for REC/LINK items
            resolved = []
            for f in files:
                f = dict(f)
                if f.get("file_type") in ("REC", "LINK"):
                    _progress_q.put({"type": "resolving", "filename": f["name"]})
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

            # Step 2: Grab fresh Moodle cookies + snapshot Google cookies
            try:
                cookies_future = asyncio.run_coroutine_threadsafe(
                    _scraper.get_cookies_dict(), _async_loop
                )
                cookies = cookies_future.result(timeout=15)
            except Exception:
                cookies = {}
            google_cookies_snap = dict(_google_cookies)  # snapshot at download start

            # Step 3: Progress / complete callbacks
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

            # Step 4: Run the download queue
            dl_future = asyncio.run_coroutine_threadsafe(
                _downloader.download_queue(
                    resolved, save_path, cookies, google_cookies_snap,
                    on_progress, on_complete
                ),
                _async_loop,
            )
            dl_future.result(timeout=7200)

        except Exception as exc:
            _progress_q.put({"type": "error", "error": str(exc)})
        finally:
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
    return jsonify({"cancelled": True})


@app.route("/api/test-google-cookies")
@login_required
def test_google_cookies():
    """Debug endpoint — visit to verify Google cookies were captured."""
    key_cookies = ["SID", "HSID", "SSID", "APISID", "SAPISID",
                   "NID", "__Secure-1PSID", "__Secure-3PSID"]
    present = {k: "✓" if k in _google_cookies else "✗" for k in key_cookies}
    return jsonify({
        "total_cookies":    len(_google_cookies),
        "google_connected": _google_connected,
        "key_cookies":      present,
    })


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


# ── Background login (runs in daemon thread so Flask starts immediately) ──────

def _background_login() -> None:
    """
    Login order: Google first → Moodle second → open browser.
    Browser only opens after both logins succeed so the user lands
    straight on the dashboard with everything ready.
    """
    global _google_connected, _google_cookies
    cfg = config.get_config()

    # ── Step 1: Google ────────────────────────────────────────────────────────
    print(f"[startup] Step 1 — Logging in to Google as {cfg['google_email']} …")
    try:
        google_cookie_dict = run_async(
            _scraper.login_google(cfg["google_email"], cfg["google_password"]),
            timeout=90,
        )
        _google_connected = True
        _google_cookies   = google_cookie_dict
        print(f"[startup] ✓ Google login successful ({len(_google_cookies)} cookies captured).")
    except Exception as exc:
        print(f"[startup] ✗ Google login failed: {exc}")
        print("[startup]   Recordings (REC) may not download. Continuing…")
        # Don't abort — Moodle-only downloads still work.

    # ── Step 2: Moodle ────────────────────────────────────────────────────────
    print(f"[startup] Step 2 — Logging in to Moodle as {cfg['moodle_username']} @ {cfg['moodle_url']} …")
    try:
        run_async(
            _scraper.login_moodle(
                cfg["moodle_url"], cfg["moodle_username"], cfg["moodle_password"]
            ),
            timeout=90,
        )
        print("[startup] ✓ Moodle login successful.")
    except Exception as exc:
        print(f"[startup] ✗ Moodle login failed: {exc}")
        print("[startup]   Opening login page for manual sign-in.")
        webbrowser.open("http://localhost:5000/login")
        return

    # ── Step 3: Open browser now that everything is ready ─────────────────────
    print("[startup] ✓ All logins done — opening downloader.")
    webbrowser.open("http://localhost:5000/dashboard")


# ── Entry-point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    database.init_db()

    if config.has_credentials():
        # Both logins run in background; browser opens only after they succeed.
        threading.Thread(target=_background_login, daemon=True, name="auto-login").start()
    else:
        # No credentials — open the login page straight away.
        print("[startup] Credentials missing in .env — opening login page.")
        threading.Timer(1.5, lambda: webbrowser.open("http://localhost:5000/login")).start()

    app.run(debug=False, port=5000, threaded=True)
