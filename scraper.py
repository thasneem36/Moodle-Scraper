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

        await self.close()          # fresh browser for each login
        await self._ensure_started()

        page = await self._context.new_page()
        try:
            await page.goto(f"{self.base_url}/login/index.php", timeout=30_000)
            await page.fill("#username", username)
            await page.fill("#password", password)
            await page.click("#loginbtn")

            # Wait for a logged-in indicator
            try:
                await page.wait_for_selector(
                    "[data-key='logout'], a[href*='logout'], .usermenu, "
                    "#user-menu-toggle, .userbutton",
                    timeout=25_000,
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

    # ── Google login (same browser context as Moodle) ─────────────────

    async def login_google(self, email: str, password: str) -> dict:
        await self._ensure_started()
        page = await self._context.new_page()
        try:
            await page.goto(
                "https://accounts.google.com/signin/v2/identifier",
                timeout=30_000,
            )
            await page.fill('input[type="email"]', email)
            # click Next
            await page.click(
                "#identifierNext button, [data-primary-action-label] button, "
                "button:has-text('Next')"
            )
            await page.wait_for_timeout(2_000)

            await page.fill('input[type="password"], input[name="Passwd"]', password)
            await page.click(
                "#passwordNext button, [data-primary-action-label] button, "
                "button:has-text('Next')"
            )
            await page.wait_for_timeout(4_000)

            # Extract cookies from every Google domain that Drive needs
            cookies_list = await self._context.cookies([
                "https://google.com",
                "https://drive.google.com",
                "https://drive.usercontent.google.com",
                "https://accounts.google.com",
            ])
            google_cookie_dict = {c["name"]: c["value"] for c in cookies_list}

            # Verify that real auth cookies landed
            if "SID" not in google_cookie_dict and "SAPISID" not in google_cookie_dict:
                raise Exception(
                    "Google auth cookies not found — login may have failed. "
                    "Check your Google credentials in Settings."
                )

            return google_cookie_dict
        finally:
            await page.close()

    # ── Courses ────────────────────────────────────────────────────────

    async def get_courses(self) -> list[dict]:
        await self._ensure_started()
        page = await self._context.new_page()
        try:
            await page.goto(f"{self.base_url}/my/", timeout=30_000)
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
            await page.goto(course_url, timeout=30_000)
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

    # ── All cookies (for httpx downloader) ────────────────────────────

    async def get_cookies_dict(self) -> dict:
        if not self._context:
            return {}
        cookies_list = await self._context.cookies()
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
