from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

SUPPORTED_EXTENSIONS = {
    ".pdf", ".pptx", ".ppt", ".docx", ".doc", ".xlsx", ".xls",
    ".mp4", ".mp3", ".avi", ".mov", ".mkv", ".zip", ".rar",
    ".png", ".jpg", ".jpeg", ".gif", ".txt", ".csv",
}

FILE_TYPE_LABELS = {
    ".pdf": "PDF",  ".pptx": "PPTX", ".ppt": "PPT",
    ".docx": "DOCX", ".doc": "DOC",  ".xlsx": "XLSX", ".xls": "XLS",
    ".mp4": "MP4",  ".mp3": "MP3",  ".avi": "AVI",  ".mov": "MOV",
    ".mkv": "MKV",  ".zip": "ZIP",  ".rar": "RAR",
    ".png": "PNG",  ".jpg": "JPG",  ".jpeg": "JPG", ".gif": "GIF",
    ".txt": "TXT",  ".csv": "CSV",
}

_RECORDING_KEYWORDS = re.compile(
    r"record|lecture|session|class\s*video|meeting|zoom|teams|stream|replay|lec\s*\d",
    re.I,
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def _ext(url_or_name: str) -> str:
    path = urlparse(url_or_name).path
    dot = path.rfind(".")
    if dot == -1:
        return ""
    return path[dot:].lower().split("?")[0]


class MoodleScraper:
    """
    Uses Playwright chromium (always headless) for login and page scraping.
    All methods are async coroutines — run them via the persistent event loop
    in app.py using run_async().
    """

    def __init__(self) -> None:
        self._playwright = None
        self._browser = None
        self._context = None
        self.base_url = ""

    # ── Lifecycle ──────────────────────────────────────────────────────

    @property
    def is_logged_in(self) -> bool:
        return self._context is not None

    async def _ensure_started(self) -> None:
        if self._context is not None:
            return
        from playwright.async_api import async_playwright
        self._playwright = await async_playwright().start()
        # Prefer installed Chrome (no Playwright download needed).
        # Fall back to Playwright's own Chromium if Chrome is not found.
        try:
            self._browser = await self._playwright.chromium.launch(
                headless=True, channel="chrome"
            )
        except Exception:
            try:
                self._browser = await self._playwright.chromium.launch(headless=True)
            except Exception as exc:
                raise RuntimeError(
                    "No usable browser found. Install Google Chrome "
                    "or run: playwright install chromium"
                ) from exc
        self._context = await self._browser.new_context(user_agent=_UA)

    async def close(self) -> None:
        try:
            if self._context:
                await self._context.close()
                self._context = None
            if self._browser:
                await self._browser.close()
                self._browser = None
            if self._playwright:
                await self._playwright.stop()
                self._playwright = None
        except Exception:
            pass

    # ── Moodle login ───────────────────────────────────────────────────

    async def login_moodle(self, moodle_url: str, username: str, password: str) -> dict:
        parsed = urlparse(moodle_url.rstrip("/"))
        self.base_url = f"{parsed.scheme}://{parsed.netloc}"

        # Close and reopen the browser for a clean Moodle session.
        # IMPORTANT: caller is responsible for re-injecting Google cookies
        # afterwards if needed (see restore_google_cookies in app.py).
        await self.close()
        await self._ensure_started()

        page = await self._context.new_page()
        try:
            # Use domcontentloaded (not "load") so we don't wait for every
            # image/script/font on slow university networks.
            # Timeout raised to 60 s for poor connections.
            await page.goto(
                f"{self.base_url}/login/index.php",
                timeout=60_000,
                wait_until="domcontentloaded",
            )
            await page.fill("#username", username)
            await page.fill("#password", password)
            await page.click("#loginbtn")

            # Wait for a logged-in indicator
            try:
                await page.wait_for_selector(
                    "[data-key='logout'], a[href*='logout'], .usermenu, "
                    "#user-menu-toggle, .userbutton",
                    timeout=35_000,
                )
            except Exception:
                if "login" in page.url:
                    raise ValueError("Login failed — check your username and password.")

            if "/login/index" in page.url:
                raise ValueError("Login failed — check your username and password.")

            cookies_list = await self._context.cookies()
            return {c["name"]: c["value"] for c in cookies_list}
        finally:
            await page.close()

    # ── Re-inject cookies into the current browser context ────────────
    # Call this after login_moodle when you want to restore a Google
    # session that was wiped by the close() inside login_moodle.

    async def restore_google_cookies(self, google_cookie_dict: dict) -> None:
        """
        Re-add Google auth cookies to the current Playwright context so that
        download_gdrive_via_browser() can use the authenticated session.
        Called by app.py after every login_moodle() that resets the context.
        """
        if not google_cookie_dict or not self._context:
            return
        from playwright.async_api import Error as _PWError
        domains = [
            "google.com", "drive.google.com",
            "drive.usercontent.google.com", "accounts.google.com",
        ]
        cookies_to_add = []
        for name, value in google_cookie_dict.items():
            for domain in domains:
                cookies_to_add.append({
                    "name":   name,
                    "value":  value,
                    "domain": f".{domain}",
                    "path":   "/",
                })
        try:
            await self._context.add_cookies(cookies_to_add)
        except _PWError:
            pass  # non-fatal — browser fallback may still work partially

    # ── Courses ────────────────────────────────────────────────────────

    async def get_courses(self) -> list[dict]:
        await self._ensure_started()
        page = await self._context.new_page()
        try:
            # BUG FIX #7: raised from 30 s — slow university networks need more
            await page.goto(f"{self.base_url}/my/", timeout=60_000,
                            wait_until="domcontentloaded")
            await page.wait_for_load_state("domcontentloaded")
            content = await page.content()
        finally:
            await page.close()

        soup = BeautifulSoup(content, "html.parser")
        courses: list[dict] = []
        seen: set[str] = set()

        for a in soup.find_all("a", href=True):
            href: str = a["href"]
            if "/course/view.php" not in href:
                continue
            full = href if href.startswith("http") else urljoin(self.base_url, href)
            if full in seen:
                continue
            seen.add(full)
            name = a.get_text(strip=True)
            if not name:
                continue
            m = re.search(r"id=(\d+)", full)
            courses.append({
                "name": name,
                "url": full,
                "id": m.group(1) if m else "",
            })

        return courses

    # ── Course scan ────────────────────────────────────────────────────

    async def scan_course(self, course_url: str) -> list[dict]:
        await self._ensure_started()
        page = await self._context.new_page()
        try:
            # BUG FIX #7: raised from 30 s
            await page.goto(course_url, timeout=60_000, wait_until="domcontentloaded")
            await page.wait_for_load_state("domcontentloaded")
            content = await page.content()
        finally:
            await page.close()

        soup = BeautifulSoup(content, "html.parser")
        sections: list[dict] = []

        section_tags = (
            soup.find_all("li", class_=re.compile(r"\bsection\b"))
            or soup.find_all("div", class_=re.compile(r"\bsection\b"))
        )
        if not section_tags:
            section_tags = [soup]

        for sec in section_tags:
            sec_name = _extract_section_name(sec)
            files = _extract_files(sec, self.base_url)
            if files:
                sections.append({"section_name": sec_name, "files": files})

        return sections

    # ── URL resource resolution (mod/url → real external URL) ─────────

    async def resolve_url_resource(self, page_url: str) -> str:
        """
        Follow a Moodle mod/url page and return the real external URL.
        Uses Playwright to follow redirects and parse HTML.

        Strategy (in order):
          1. Navigate with wait_until="load" so the DOM + sync scripts are done.
          2. Wait up to 4 s more for any JS-delayed redirect (setTimeout, etc.).
          3. If still on Moodle, parse HTML for the external URL using several patterns.
          4. If still not found, try clicking the first visible "continue" / external
             link so JS-driven redirect buttons are handled.
          5. Wait 3 s after click for the redirect to complete.
        """
        await self._ensure_started()
        page = await self._context.new_page()
        try:
            # ── Step 1: full page load ────────────────────────────────────
            try:
                await page.goto(page_url, timeout=25_000, wait_until="load")
            except Exception:
                pass  # timeout or navigation error — keep going with whatever loaded

            def _is_external(url: str) -> bool:
                if not url or not url.startswith("http"):
                    return False
                bad = ("logout", "/login", "profile.php", "message.php", "javascript:")
                if any(s in url for s in bad):
                    return False
                return not self.base_url or not url.startswith(self.base_url)

            # ── Step 2: wait for JS-delayed redirect (up to 4 s) ─────────
            # Many Moodle mod/url pages use setTimeout(redirect, 1000-3000 ms)
            try:
                await page.wait_for_url(
                    lambda u: bool(self.base_url) and not u.startswith(self.base_url),
                    timeout=4_000,
                )
            except Exception:
                pass  # still on Moodle — continue to HTML parsing

            current_url = page.url
            if self.base_url and not current_url.startswith(self.base_url):
                return current_url

            # ── Step 3: HTML parsing ──────────────────────────────────────
            content = await page.content()
            soup = BeautifulSoup(content, "html.parser")

            # 3a. urlworkaround / urldisplay / urlexternal Moodle containers
            for tag in soup.find_all(
                class_=re.compile(r"\burl(workaround|display|external|link|box)\b", re.I)
            ):
                targets = tag.find_all("a", href=True) if tag.name != "a" else [tag]
                for a in targets:
                    href = a.get("href", "")
                    if _is_external(href):
                        return href

            # 3b. meta http-equiv refresh
            for meta in soup.find_all("meta"):
                if meta.get("http-equiv", "").lower() == "refresh":
                    m = re.search(r"url=([^\s;\"']+)", meta.get("content", ""), re.I)
                    if m:
                        u = m.group(1).strip("'\"")
                        return u if u.startswith("http") else urljoin(self.base_url, u)

            # 3c. window.location / window.location.href JS redirect
            for script in soup.find_all("script"):
                text = script.get_text()
                # assignment patterns: window.location = '...' or window.location.href = '...'
                m = re.search(
                    r'window\.location(?:\.href)?\s*=\s*["\']([^"\']+)["\']', text
                )
                if m and _is_external(m.group(1)):
                    return m.group(1)
                # location.replace('...') / location.assign('...')
                m = re.search(
                    r'location\.(?:replace|assign)\s*\(\s*["\']([^"\']+)["\']', text
                )
                if m and _is_external(m.group(1)):
                    return m.group(1)

            # 3d. iframe / object / embed
            for tag in soup.find_all(["iframe", "object", "embed"]):
                src = tag.get("src") or tag.get("data") or ""
                if _is_external(src):
                    return src

            # 3e. Any external anchor (last resort)
            for a in soup.find_all("a", href=True):
                if _is_external(a["href"]):
                    return a["href"]

            # ── Step 4: click the continue / go-to-URL button ─────────────
            # Moodle mod/url sometimes renders a confirmation page with a button
            # that JS-navigates to the real URL when clicked.
            _CLICK_SELECTORS = [
                ".urlworkaround a",
                ".urllinkbutton",
                "a.btn[href]",
                "input[type=button][onclick]",
                "button[onclick]",
            ]
            clicked = False
            for sel in _CLICK_SELECTORS:
                try:
                    loc = page.locator(sel).first
                    if await loc.count() > 0:
                        href = await loc.get_attribute("href") or ""
                        if _is_external(href):
                            return href   # href is already the answer — no click needed
                        # Needs a real click to trigger JS navigation
                        await loc.click(timeout=5_000)
                        clicked = True
                        break
                except Exception:
                    continue

            if clicked:
                # ── Step 5: wait for the post-click redirect ──────────────
                try:
                    await page.wait_for_url(
                        lambda u: bool(self.base_url) and not u.startswith(self.base_url),
                        timeout=5_000,
                    )
                except Exception:
                    pass
                current_url = page.url
                if self.base_url and not current_url.startswith(self.base_url):
                    return current_url

                # Re-parse HTML after click in case it revealed the external URL
                content = await page.content()
                soup = BeautifulSoup(content, "html.parser")
                for a in soup.find_all("a", href=True):
                    if _is_external(a["href"]):
                        return a["href"]

            return current_url
        finally:
            await page.close()

    # ── Google Drive download via authenticated browser ───────────────

    async def download_gdrive_via_browser(self, file_id: str, save_path) -> object:
        """
        Download a Google Drive file using the already-authenticated Playwright
        browser context.

        Three-stage strategy that handles every page Google can show:

          Stage 1 — Direct download (most files <25 MB)
            Navigate inside expect_download with a SHORT timeout (8 s).
            If the server sends Content-Disposition:attachment the event fires
            immediately and we're done.

          Stage 2 — Virus-scan / large-file warning page
            Google shows an HTML confirmation page for files it cannot scan
            (lecture recordings are always large).  The page contains a
            "Download anyway" link.  We find it, click it, and then capture
            the download event with a LONG timeout (120 s).

          Stage 3 — Sign-in redirect
            If the browser ended up on accounts.google.com we raise a clear
            error immediately instead of hanging.
        """
        from pathlib import Path as _Path
        save_path = _Path(save_path)
        save_path.parent.mkdir(parents=True, exist_ok=True)

        await self._ensure_started()

        download_url = (
            f"https://drive.usercontent.google.com/download"
            f"?id={file_id}&export=download&authuser=0&confirm=t"
        )

        page = await self._context.new_page()
        try:
            # ── Stage 1: try direct download (short window) ───────────────
            # For files served straight as binary the browser fires the
            # download event within a second or two of the first byte.
            direct_download = None
            try:
                async with page.expect_download(timeout=8_000) as dl_info:
                    await page.goto(
                        download_url, timeout=20_000, wait_until="commit"
                    )
                direct_download = await dl_info.value
            except Exception:
                pass  # landed on an HTML page — move to Stage 2

            if direct_download:
                return await self._save_playwright_download(
                    direct_download, save_path
                )

            # ── Stage 2 / 3: inspect the landing page ────────────────────
            current_url = page.url

            # Stage 3 — sign-in redirect → fail fast
            if any(
                x in current_url
                for x in ("accounts.google.com", "ServiceLogin", "/signin")
            ):
                raise ValueError(
                    "Google Drive download: browser session has no Google cookies. "
                    "Open Settings → click Refresh Chrome Cookies, then retry."
                )

            # Stage 2 — virus-scan / large-file warning page.
            # Google's confirmation page has an anchor whose href contains
            # 'confirm=' or whose id is 'uc-download-link'.
            # We also try the download form action directly.
            _CONFIRM_SELECTORS = [
                "a#uc-download-link",
                "a[href*='confirm=']",
                "form#downloadForm a",
                "#download-form a",
                "a[href*='&confirm=t']",
                "a[href*='export=download']",
            ]

            clicked_download = None
            for sel in _CONFIRM_SELECTORS:
                try:
                    loc = page.locator(sel).first
                    if await loc.count() > 0:
                        # Found the confirm link — click it and wait for download
                        async with page.expect_download(timeout=120_000) as dl_info2:
                            await loc.click()
                        clicked_download = await dl_info2.value
                        break
                except Exception:
                    continue

            if clicked_download:
                return await self._save_playwright_download(
                    clicked_download, save_path
                )

            # Last resort: navigate to the /uc export URL which sometimes
            # bypasses the confirmation page entirely.
            try:
                uc_url = (
                    f"https://drive.google.com/uc"
                    f"?id={file_id}&export=download&confirm=t"
                )
                async with page.expect_download(timeout=60_000) as dl_info3:
                    await page.goto(uc_url, timeout=20_000, wait_until="commit")
                last_dl = await dl_info3.value
                return await self._save_playwright_download(last_dl, save_path)
            except Exception as exc_uc:
                raise ValueError(
                    f"Google Drive browser download failed on all strategies. "
                    f"Last URL: {page.url}. "
                    f"Hint: the file may require re-authentication. "
                    f"Go to Settings → click Refresh Chrome Cookies and retry. "
                    f"(Internal: {exc_uc})"
                )

        finally:
            await page.close()

    async def _save_playwright_download(self, download, save_path) -> object:
        """Save a Playwright Download object to disk, honouring the
        server-suggested filename when our path has no extension."""
        from pathlib import Path as _Path
        save_path = _Path(save_path)
        suggested = download.suggested_filename
        if suggested and "." in suggested and "." not in save_path.name:
            save_path = save_path.parent / suggested
        save_path.parent.mkdir(parents=True, exist_ok=True)
        await download.save_as(str(save_path))
        return save_path

    # ── All cookies (for httpx downloader) ────────────────────────────

    async def get_cookies_dict(self) -> dict:
        if not self._context:
            return {}
        cookies_list = await self._context.cookies()
        return {c["name"]: c["value"] for c in cookies_list}

    async def get_drive_cookies_dict(self) -> dict:
        """
        Return the CURRENT cookies the browser holds for Google Drive domains.
        This is fresher than the _google_cookies dict captured at login time
        and includes any cookies added by subsequent Google navigations.
        Used to give httpx the most up-to-date auth before falling back to
        the full browser download.
        """
        if not self._context:
            return {}
        cookies_list = await self._context.cookies([
            "https://google.com",
            "https://drive.google.com",
            "https://drive.usercontent.google.com",
            "https://accounts.google.com",
        ])
        return {c["name"]: c["value"] for c in cookies_list}


# ── HTML parsing helpers ─────────────────────────────────────────────────────


def _extract_section_name(tag) -> str:
    for cls in ("sectionname", "section-title", "content"):
        el = tag.find(class_=cls)
        if el:
            txt = el.get_text(strip=True)
            if txt:
                return txt
    h = tag.find(re.compile(r"^h[1-6]$"))
    if h:
        return h.get_text(strip=True)
    return "General"


def _extract_files(tag, base_url: str) -> list[dict]:
    files: list[dict] = []
    seen: set[str] = set()

    for a in tag.find_all("a", href=True):
        href: str = a["href"]
        ext = _ext(href)
        name = a.get_text(strip=True)

        is_resource  = "/mod/resource/view.php" in href
        is_url_mod   = "/mod/url/view.php" in href
        is_direct    = ext in SUPPORTED_EXTENSIONS

        if not (is_resource or is_url_mod or is_direct):
            continue

        full = href if href.startswith("http") else urljoin(base_url, href)
        if full in seen:
            continue
        seen.add(full)

        name = name or full.split("/")[-1]

        if is_url_mod:
            file_type = "REC" if _RECORDING_KEYWORDS.search(name) else "LINK"
            ext = ".mp4" if file_type == "REC" else ""
        else:
            file_type = FILE_TYPE_LABELS.get(ext, "FILE") if ext else "FILE"

        parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
        size_m = re.search(r"(\d+(?:\.\d+)?\s*(?:KB|MB|GB))", parent_text, re.I)

        files.append({
            "name": name,
            "url": full,
            "file_type": file_type,
            "ext": ext,
            "size_estimate": size_m.group(1) if size_m else "",
        })

    return files
