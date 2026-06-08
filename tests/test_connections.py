"""
Moodle Downloader — Connection Test Suite
==========================================
Tests every layer of the tool: imports, config, database,
Moodle session, Google auth, and Google Drive download access.

Run while the app is already running on localhost:5000:

    # plain Python (no extra deps)
    python tests/test_connections.py

    # with pytest (pretty output, --tb=short for tracebacks)
    pytest tests/test_connections.py -v

All HTTP tests require the app to be running AND logged in.
Module-level tests (sections 1-4) work offline without the server.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

# ── Make sure we can import the project modules ───────────────────────────────
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BASE_URL = "http://localhost:5000"

# ── Colour helpers ────────────────────────────────────────────────────────────
_GREEN  = "\033[92m"
_RED    = "\033[91m"
_YELLOW = "\033[93m"
_CYAN   = "\033[96m"
_RESET  = "\033[0m"
_BOLD   = "\033[1m"

PASS = f"{_GREEN}[PASS]{_RESET}"
FAIL = f"{_RED}[FAIL]{_RESET}"
SKIP = f"{_YELLOW}[SKIP]{_RESET}"
WARN = f"{_YELLOW}[WARN]{_RESET}"

_results: list[tuple[str, bool]] = []


def _check(name: str, ok: bool, detail: str = "") -> bool:
    icon = PASS if ok else FAIL
    print(f"  {icon}  {name}")
    if detail:
        colour = _GREEN if ok else _RED
        print(f"         {colour}{detail}{_RESET}")
    _results.append((name, ok))
    return ok


_LINE = "-" * 62

def _section(title: str) -> None:
    print(f"\n{_BOLD}{_CYAN}{_LINE}{_RESET}")
    print(f"{_BOLD}{_CYAN}  {title}{_RESET}")
    print(f"{_BOLD}{_CYAN}{_LINE}{_RESET}")


# ══════════════════════════════════════════════════════════════════════════════
#  SECTION 1 — Module imports
# ══════════════════════════════════════════════════════════════════════════════

def test_imports() -> bool:
    _section("1 . Required package imports")
    all_ok = True
    packages = [
        ("flask",      "Flask web framework"),
        ("playwright", "Browser automation"),
        ("bs4",        "BeautifulSoup HTML parser"),
        ("httpx",      "Async HTTP client"),
        ("dotenv",     "python-dotenv .env loader"),
    ]
    for pkg, desc in packages:
        try:
            __import__(pkg)
            _check(f"{pkg}  ({desc})", True)
        except ImportError as exc:
            _check(f"{pkg}  ({desc})", False, str(exc))
            all_ok = False
    return all_ok


# pytest wrapper
def test_imports_pytest():
    assert test_imports(), "One or more required imports failed — run: pip install -r requirements.txt"


# ══════════════════════════════════════════════════════════════════════════════
#  SECTION 2 — Config / .env
# ══════════════════════════════════════════════════════════════════════════════

def test_config() -> bool:
    _section("2 . Config / .env file")
    try:
        import config
        cfg = config.get_config()
    except Exception as exc:
        _check("config module loads", False, str(exc))
        return False

    _check("config module loads", True)

    fields = [
        ("moodle_url",      "MOODLE_URL"),
        ("moodle_username", "MOODLE_USERNAME"),
        ("moodle_password", "MOODLE_PASSWORD"),
        ("google_email",    "GOOGLE_EMAIL"),
        ("save_path",       "SAVE_PATH"),
    ]
    all_ok = True
    for key, env in fields:
        val = cfg.get(key, "")
        # Mask passwords in output
        display = "***" if "password" in key and val else (val or "(empty)")
        ok = bool(val)
        _check(f"{env} is set", ok, display)
        if not ok:
            all_ok = False

    has_creds = config.has_credentials()
    _check("All credentials present (has_credentials())", has_creds)
    return all_ok and has_creds


def test_config_pytest():
    assert test_config(), "Config missing or incomplete — check your .env file"


# ══════════════════════════════════════════════════════════════════════════════
#  SECTION 3 — Database
# ══════════════════════════════════════════════════════════════════════════════

def test_database() -> bool:
    _section("3 . SQLite database")
    try:
        import database
        database.init_db()
        _check("database.init_db() runs without error", True)

        history = database.get_history()
        _check("database.get_history() returns a list", isinstance(history, list),
               f"{len(history)} record(s) in history")

        # Smoke-test upsert + status round-trip
        test_url = "__test_url_smoke_test__"
        database.upsert_file("TestCourse", "TestSection", "test.pdf", test_url, "PDF")
        status = database.get_status(test_url)
        _check("upsert + get_status round-trip", status == "pending",
               f"status = '{status}'")
        return True

    except Exception as exc:
        _check("database operations", False, str(exc))
        return False


def test_database_pytest():
    assert test_database()


# ══════════════════════════════════════════════════════════════════════════════
#  SECTION 4 — Core class instantiation
# ══════════════════════════════════════════════════════════════════════════════

def test_classes() -> bool:
    _section("4 . Core class instantiation")
    ok = True

    try:
        from scraper import MoodleScraper
        s = MoodleScraper()
        _check("MoodleScraper instantiates", True)
        _check("is_logged_in starts as False", s.is_logged_in is False)
        _check("base_url starts as empty string", s.base_url == "")
    except Exception as exc:
        _check("MoodleScraper", False, str(exc))
        ok = False

    try:
        from downloader import FileDownloader, _sanitize, _gdrive_file_id
        d = FileDownloader()
        _check("FileDownloader instantiates", True)
        _check("max_concurrent default = 3", d.max_concurrent == 3)
        _check("_cancelled starts False", d._cancelled is False)

        # Sanity-check helper functions
        clean = _sanitize('bad:name<with>chars"test')
        _check("_sanitize removes illegal chars", ":" not in clean and "<" not in clean,
               f"result: '{clean}'")

        file_id = _gdrive_file_id(
            "https://drive.google.com/file/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms/view"
        )
        _check("_gdrive_file_id extracts ID from /file/d/ URL",
               file_id == "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms",
               f"extracted: '{file_id}'")

        file_id2 = _gdrive_file_id(
            "https://drive.google.com/open?id=ABCD1234abcd5678EFGH"
        )
        _check("_gdrive_file_id extracts ID from ?id= URL",
               file_id2 == "ABCD1234abcd5678EFGH",
               f"extracted: '{file_id2}'")

    except Exception as exc:
        _check("FileDownloader", False, str(exc))
        ok = False

    return ok


def test_classes_pytest():
    assert test_classes()


# ══════════════════════════════════════════════════════════════════════════════
#  HTTP tests — require the app running on localhost:5000 and logged in
# ══════════════════════════════════════════════════════════════════════════════

def _require_requests():
    try:
        import requests
        return requests
    except ImportError:
        return None


def _get(session, path: str, timeout: int = 60):
    return session.get(f"{BASE_URL}{path}", timeout=timeout, allow_redirects=True)


def test_server_reachable() -> bool | None:
    _section("5 . Server reachability  (requires app running)")
    requests = _require_requests()
    if not requests:
        print(f"  {SKIP}  'requests' not installed — skipping all HTTP tests")
        print(f"         Install with:  pip install requests")
        return None

    try:
        r = requests.get(f"{BASE_URL}/", timeout=5, allow_redirects=True)
        _check("App responds on http://localhost:5000",
               r.status_code in (200, 302), f"HTTP {r.status_code}")
        return True
    except Exception:
        _check("App responds on http://localhost:5000", False,
               "Connection refused - app is not running")
        print(f"\n  {WARN}  >> Start the app first:  python app.py")
        return False


def test_moodle_connection(sess) -> bool:
    _section("6 . Moodle connection  (live test)")
    t0 = time.time()
    try:
        r = _get(sess, "/api/test-moodle-connection", timeout=60)
        elapsed = round(time.time() - t0, 1)
        if r.status_code != 200:
            _check("endpoint responds", False, f"HTTP {r.status_code}")
            return False

        d = r.json()
        _check("Moodle session active",
               d.get("ok"), d.get("detail", ""))
        _check("Moodle dashboard reachable",
               d.get("courses_reachable", False),
               f"{d.get('courses_found', 0)} course(s) found  [{elapsed}s]")
        return bool(d.get("ok"))

    except Exception as exc:
        _check("test-moodle-connection", False, str(exc))
        return False


def test_google_auth(sess) -> bool:
    _section("7 . Google account auth  (live test)")
    try:
        r = _get(sess, "/api/test-google-connection", timeout=20)
        if r.status_code != 200:
            _check("endpoint responds", False, f"HTTP {r.status_code}")
            return False

        d = r.json()
        _check("Google cookies valid",
               d.get("ok"), d.get("detail", ""))
        _check("Sufficient cookies captured",
               d.get("cookies_found", 0) >= 3,
               f"{d.get('cookies_found', 0)} cookie(s) stored")
        return bool(d.get("ok"))

    except Exception as exc:
        _check("test-google-connection", False, str(exc))
        return False


def test_drive_access(sess) -> bool:
    _section("8 . Google Drive download access  (live test)")
    try:
        r = _get(sess, "/api/test-drive-access", timeout=20)
        if r.status_code != 200:
            _check("endpoint responds", False, f"HTTP {r.status_code}")
            return False

        d = r.json()
        _check("Drive download endpoint authenticated",
               d.get("ok"), d.get("detail", ""))
        _check("Download pipeline ready",
               d.get("download_ready", False))
        return bool(d.get("ok"))

    except Exception as exc:
        _check("test-drive-access", False, str(exc))
        return False


def test_course_list(sess) -> bool:
    _section("9 . Course list API  (live test)")
    t0 = time.time()
    try:
        r = _get(sess, "/api/courses", timeout=60)
        elapsed = round(time.time() - t0, 1)
        if r.status_code != 200:
            _check("endpoint responds", False, f"HTTP {r.status_code}")
            return False

        d = r.json()
        courses = d.get("courses", [])
        _check("/api/courses responds without error",
               not d.get("error"), d.get("error", ""))
        _check("At least one course returned",
               len(courses) > 0,
               f"{len(courses)} course(s)  [{elapsed}s]")

        if courses:
            first = courses[0]
            _check("Course has 'name' field",  bool(first.get("name")),  first.get("name", "(empty)"))
            _check("Course has 'url' field",   bool(first.get("url")),   first.get("url",  "(empty)"))
        return len(courses) > 0

    except Exception as exc:
        _check("courses endpoint", False, str(exc))
        return False


def test_run_all_report(sess) -> bool:
    _section("10 . Run-all-tests combined report")
    try:
        r = _get(sess, "/api/run-all-tests", timeout=120)
        if r.status_code != 200:
            _check("endpoint responds", False, f"HTTP {r.status_code}")
            return False

        d = r.json()
        _check("All tests passed (all_ok)",
               d.get("all_ok"), d.get("summary", ""))

        for key in ("moodle", "google_auth", "drive_access"):
            sub = d.get(key, {})
            _check(f"  sub-test: {key}",
                   sub.get("ok", False), sub.get("detail", ""))
        return bool(d.get("all_ok"))

    except Exception as exc:
        _check("run-all-tests", False, str(exc))
        return False


# ══════════════════════════════════════════════════════════════════════════════
#  pytest wrappers for HTTP sections
# ══════════════════════════════════════════════════════════════════════════════

def _get_authed_session():
    requests = _require_requests()
    if not requests:
        import pytest
        pytest.skip("requests not installed")
    sess = requests.Session()
    try:
        r = sess.get(f"{BASE_URL}/api/auth-status", timeout=5)
        data = r.json()
        if not data.get("logged_in"):
            import pytest
            pytest.skip("App not running or not logged in")
    except Exception:
        import pytest
        pytest.skip("App not reachable on localhost:5000")
    return sess


def test_moodle_pytest():
    """pytest: Moodle session is active and dashboard is reachable."""
    assert test_moodle_connection(_get_authed_session())


def test_google_auth_pytest():
    """pytest: Google auth cookies are valid."""
    assert test_google_auth(_get_authed_session())


def test_drive_access_pytest():
    """pytest: Google Drive download endpoint accepts our auth."""
    assert test_drive_access(_get_authed_session())


def test_course_list_pytest():
    """pytest: Course list API returns at least one course."""
    assert test_course_list(_get_authed_session())


# ══════════════════════════════════════════════════════════════════════════════
#  Direct-run entry-point
# ══════════════════════════════════════════════════════════════════════════════

_DLINE = "=" * 62

def _run_all():
    print(f"\n{_BOLD}{_DLINE}")
    print(f"  Moodle Downloader -- Connection Test Suite")
    print(f"{_DLINE}{_RESET}")
    print(f"  Project root : {ROOT}")
    print(f"  Server URL   : {BASE_URL}")

    # ── Offline tests ─────────────────────────────────────────────────
    test_imports()
    test_config()
    test_database()
    test_classes()

    # ── HTTP tests ────────────────────────────────────────────────────
    requests = _require_requests()
    if requests:
        server_ok = test_server_reachable()
        if server_ok:
            # Check auth
            try:
                sess = requests.Session()
                auth = sess.get(f"{BASE_URL}/api/auth-status", timeout=5).json()
                logged_in = auth.get("logged_in", False)
            except Exception:
                logged_in = False

            if logged_in:
                test_moodle_connection(sess)
                test_google_auth(sess)
                test_drive_access(sess)
                test_course_list(sess)
                test_run_all_report(sess)
            else:
                _section("HTTP tests skipped")
                print(f"  {WARN}  App is running but not logged in.")
                print(f"         Open http://localhost:5000 and log in, then re-run.")

    # ── Summary ───────────────────────────────────────────────────────
    total  = len(_results)
    passed = sum(1 for _, ok in _results if ok)
    failed = total - passed

    print(f"\n{_BOLD}{_DLINE}")
    print(f"  Results: {_GREEN}{passed}{_RESET}{_BOLD} passed", end="")
    if failed:
        print(f"  .  {_RED}{failed} FAILED{_RESET}{_BOLD}  <-- see details above")
    else:
        print(f"  .  All {_GREEN}passed OK{_RESET}")
    print(f"{_BOLD}{_DLINE}{_RESET}\n")

    return failed


if __name__ == "__main__":
    sys.exit(0 if _run_all() == 0 else 1)
