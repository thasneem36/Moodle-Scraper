from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

import httpx

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# Content-type prefixes that indicate a real downloadable file (not an HTML page)
_BINARY_CT_PREFIXES = (
    "video/", "audio/", "application/octet-stream", "application/pdf",
    "application/zip", "application/x-rar", "application/vnd.",
    "image/", "text/csv", "text/plain",
)

# URL extensions that guarantee a direct video/media file
_DIRECT_VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v", ".flv", ".wmv"}


def _sanitize(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.strip(". ")
    return name or "unnamed"


def _cd_filename(cd: str) -> str:
    if not cd:
        return ""
    m = re.search(r"filename\*=(?:UTF-8'')?([^\s;]+)", cd, re.I)
    if m:
        return unquote(m.group(1).strip('"\''))
    m = re.search(r'filename=["\']?([^"\';\r\n]+)["\']?', cd, re.I)
    if m:
        return m.group(1).strip()
    return ""


def _gdrive_file_id(url: str) -> str:
    """Extract a Google Drive file ID from any GDrive URL format."""
    patterns = [
        r"/file/d/([a-zA-Z0-9_-]{20,})",
        r"/d/([a-zA-Z0-9_-]{20,})",
        r"id=([a-zA-Z0-9_-]{20,})",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return ""


def _url_has_video_ext(url: str) -> bool:
    """True when the URL path clearly ends in a video extension."""
    path = url.split("?")[0].split("#")[0].lower()
    return any(path.endswith(ext) for ext in _DIRECT_VIDEO_EXTS)


def _is_downloadable_ct(content_type: str) -> bool:
    """True when a Content-Type header indicates a binary/downloadable file."""
    ct = content_type.lower().split(";")[0].strip()
    return any(ct.startswith(p) for p in _BINARY_CT_PREFIXES)


class FileDownloader:
    def __init__(self, max_concurrent: int = 3) -> None:
        self.max_concurrent = max_concurrent
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def reset(self) -> None:
        self._cancelled = False

    # ── Public queue entry-point ───────────────────────────────────────

    async def download_queue(
        self,
        file_list: list[dict[str, Any]],
        base_save_path: str,
        cookies: dict[str, str],
        google_cookies: dict[str, str],
        on_file_progress: Callable | None = None,
        on_file_complete: Callable | None = None,
        on_terminal: Callable | None = None,
        gdrive_browser_fn: Callable | None = None,
    ) -> None:
        """
        gdrive_browser_fn — optional async callable(file_id: str, save_path: Path) -> Path
        Used as fallback when the httpx-based Google Drive download receives an
        HTML response (expired / missing cookies).  Typically wired to
        MoodleScraper.download_gdrive_via_browser in app.py.

        BUG FIX #3: return_exceptions=True so one failed download does NOT
        cancel every other in-flight download.
        """
        sem = asyncio.Semaphore(self.max_concurrent)
        base = Path(base_save_path)
        tasks = [
            self._bounded_download(
                sem, info, base, cookies, google_cookies,
                on_file_progress, on_file_complete, on_terminal,
                gdrive_browser_fn,
            )
            for info in file_list
        ]
        # return_exceptions=True: one task raising does not cancel the others
        await asyncio.gather(*tasks, return_exceptions=True)

    # ── Per-file bounded download ──────────────────────────────────────

    async def _bounded_download(
        self,
        sem: asyncio.Semaphore,
        info: dict[str, Any],
        base: Path,
        cookies: dict[str, str],
        google_cookies: dict[str, str],
        on_progress: Callable | None,
        on_complete: Callable | None,
        on_terminal: Callable | None = None,
        gdrive_browser_fn: Callable | None = None,
    ) -> None:
        def _term(type_: str, msg: str):
            if on_terminal:
                on_terminal(type_, msg)

        async with sem:
            if self._cancelled:
                if on_complete:
                    on_complete(info["name"], info["url"], False, "Cancelled", "")
                return

            course   = _sanitize(info.get("course_name", "Unknown Course"))
            section  = _sanitize(info.get("section_name", "General"))
            filename = _sanitize(info.get("real_filename") or info["name"])
            ext      = info.get("ext", "")
            if ext and not filename.lower().endswith(ext):
                filename += ext

            save_path = base / course / section / filename
            file_type = info.get("file_type", "FILE")
            _start    = [time.monotonic()]

            # Notify if the file already exists on disk
            if save_path.exists() and save_path.stat().st_size > 0:
                _term("EXISTS", f"{info['name']} — file already exists on disk, re-downloading")

            _term("DOWNLOAD", f"Starting: {info['name']}")

            def _prog(dl: int, total: int) -> None:
                if not on_progress:
                    return
                pct     = (dl / total * 100) if total else 50.0
                elapsed = max(time.monotonic() - _start[0], 0.001)
                speed   = dl / elapsed / (1024 * 1024) if dl else 0.0
                on_progress(info["name"], info["url"], pct, speed)

            success    = False
            error_msg  = ""
            saved_path = ""

            # ── LINK: external link → .url shortcut ───────────────────────
            if file_type == "LINK":
                try:
                    link_file = save_path.parent / f"{_sanitize(info['name'])}.url"
                    link_file.parent.mkdir(parents=True, exist_ok=True)
                    link_file.write_text(
                        f"[InternetShortcut]\nURL={info['url']}\n", encoding="utf-8"
                    )
                    success    = True
                    saved_path = str(link_file)
                    error_msg  = "saved_link"
                except Exception as exc:
                    error_msg = str(exc)

            # ── REC: recording ─────────────────────────────────────────────
            elif file_type == "REC":
                resolved_url = info["url"]
                file_id      = _gdrive_file_id(resolved_url)

                if file_id:
                    # ── Google Drive: try httpx first, then Playwright fallback ──
                    try:
                        result = await self._download_gdrive(
                            file_id, save_path, google_cookies, _prog
                        )
                        if result:
                            success    = True
                            saved_path = str(result)
                    except Exception as exc:
                        httpx_error = str(exc)
                        # If cookies were bad/missing, try the authenticated
                        # Playwright browser which already holds the live session.
                        if gdrive_browser_fn and (
                            "html" in httpx_error.lower()
                            or "cookie" in httpx_error.lower()
                            or "403" in httpx_error
                            or "401" in httpx_error
                        ):
                            _term("WARNING",
                                  f"httpx GDrive failed ({httpx_error[:80]}) "
                                  f"— retrying via browser for: {info['name']}")
                            try:
                                result = await gdrive_browser_fn(file_id, save_path)
                                if result:
                                    success    = True
                                    saved_path = str(result)
                                    error_msg  = ""
                            except Exception as exc2:
                                error_msg = f"browser fallback also failed: {exc2}"
                        else:
                            error_msg = httpx_error

                else:
                    # ── Non-GDrive URL: probe → direct download → .url fallback ──
                    ct = await self._probe_content_type(resolved_url, cookies)
                    if ct and _is_downloadable_ct(ct):
                        try:
                            result = await self._download_httpx(
                                resolved_url, save_path, cookies, _prog
                            )
                            if result:
                                success    = True
                                saved_path = str(result)
                                error_msg  = ""
                        except Exception as exc:
                            error_msg = str(exc)
                    elif not ct and _url_has_video_ext(resolved_url):
                        try:
                            result = await self._download_httpx(
                                resolved_url, save_path, cookies, _prog
                            )
                            if result:
                                success    = True
                                saved_path = str(result)
                                error_msg  = ""
                        except Exception as exc:
                            error_msg = str(exc)

                    # .url shortcut fallback only for non-GDrive
                    if not success:
                        try:
                            link_file = save_path.parent / f"{_sanitize(info['name'])}.url"
                            link_file.parent.mkdir(parents=True, exist_ok=True)
                            link_file.write_text(
                                f"[InternetShortcut]\nURL={resolved_url}\n", encoding="utf-8"
                            )
                            success    = True
                            saved_path = str(link_file)
                            error_msg  = f"saved_link:{error_msg}" if error_msg else "saved_link"
                        except Exception as exc2:
                            error_msg = error_msg or str(exc2)

            # ── Regular file → httpx streaming ────────────────────────────
            else:
                try:
                    result = await self._download_httpx(info["url"], save_path, cookies, _prog)
                    if result:
                        success    = True
                        saved_path = str(result)
                except Exception as exc:
                    error_msg = str(exc)

            # Terminal result notification
            is_saved_link = error_msg.startswith("saved_link") if error_msg else False
            if success and not is_saved_link:
                size_str = ""
                try:
                    if saved_path and Path(saved_path).exists():
                        b = Path(saved_path).stat().st_size
                        size_str = f" ({b/1048576:.1f} MB)" if b >= 1048576 else f" ({b//1024} KB)"
                except Exception:
                    pass
                _term("SUCCESS", f"✓ Downloaded: {info['name']}{size_str}")
            elif error_msg and not is_saved_link:
                _term("ERROR", f"Failed: {info['name']} — {error_msg}")

            if on_complete:
                on_complete(info["name"], info["url"], success, error_msg, saved_path)

    # ── Content-type probe (HEAD request) ─────────────────────────────

    async def _probe_content_type(self, url: str, cookies: dict[str, str]) -> str:
        """
        Quick HEAD request to check what a URL serves before committing to a
        full download.  Returns the Content-Type string or "" on failure.
        Some servers refuse HEAD — that's fine, the caller handles the "" case.
        """
        try:
            async with httpx.AsyncClient(
                cookies=cookies,
                follow_redirects=True,
                timeout=httpx.Timeout(15.0, connect=8.0),
                headers={"User-Agent": _UA},
            ) as client:
                resp = await client.head(url)
                return resp.headers.get("content-type", "")
        except Exception:
            return ""

    # ── httpx streaming download ───────────────────────────────────────

    async def _download_httpx(
        self,
        url: str,
        save_path: Path,
        cookies: dict[str, str],
        progress_callback: Callable | None,
        retries: int = 3,
    ) -> Path | None:
        for attempt in range(retries):
            if self._cancelled:
                return None
            try:
                async with httpx.AsyncClient(
                    cookies=cookies,
                    follow_redirects=True,
                    timeout=httpx.Timeout(300.0, connect=15.0),
                    headers={"User-Agent": _UA},
                ) as client:
                    async with client.stream("GET", url) as resp:
                        resp.raise_for_status()

                        ct = resp.headers.get("content-type", "")
                        if "text/html" in ct:
                            raise ValueError(
                                f"Server returned HTML instead of a file "
                                f"(content-type: {ct}). URL may require a browser."
                            )

                        total      = int(resp.headers.get("content-length", 0))
                        downloaded = 0

                        real_name = _cd_filename(resp.headers.get("content-disposition", ""))
                        if real_name:
                            save_path = save_path.parent / _sanitize(real_name)

                        save_path.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            with open(save_path, "wb") as fh:
                                async for chunk in resp.aiter_bytes(8192):
                                    if self._cancelled:
                                        # BUG FIX #1: return None (not save_path) so
                                        # the caller does NOT mark this as success.
                                        # The partial file is cleaned up below.
                                        fh.close()
                                        try:
                                            save_path.unlink(missing_ok=True)
                                        except Exception:
                                            pass
                                        return None
                                    fh.write(chunk)
                                    downloaded += len(chunk)
                                    if progress_callback:
                                        progress_callback(downloaded, total)
                        except Exception:
                            try:
                                save_path.unlink(missing_ok=True)
                            except Exception:
                                pass
                            raise
                        return save_path
            except OSError:
                raise
            except ValueError:
                raise
            except (httpx.HTTPStatusError, httpx.RequestError):
                if attempt == retries - 1:
                    raise
                await asyncio.sleep(2 ** attempt)
        return None

    # ── Google Drive download ──────────────────────────────────────────

    async def _download_gdrive(
        self,
        file_id: str,
        save_path: Path,
        google_cookies: dict[str, str],
        progress_callback: Callable | None,
        retries: int = 3,
    ) -> Path | None:
        """
        Download a Google Drive file using the usercontent.google.com endpoint.
        BUG FIX #9: added retry loop (was 0 retries — any transient error = failure).
        """
        save_path.parent.mkdir(parents=True, exist_ok=True)

        download_url = (
            f"https://drive.usercontent.google.com/download"
            f"?id={file_id}&export=download&authuser=0&confirm=t"
        )
        headers = {
            "User-Agent": _UA,
            "Referer":    "https://drive.google.com/",
        }

        for attempt in range(retries):
            if self._cancelled:
                return None
            try:
                async with httpx.AsyncClient(
                    cookies=google_cookies,
                    headers=headers,
                    follow_redirects=True,
                    timeout=httpx.Timeout(300.0, connect=30.0),
                ) as client:
                    async with client.stream("GET", download_url) as resp:
                        if resp.status_code != 200:
                            raise ValueError(
                                f"Google Drive returned HTTP {resp.status_code} "
                                f"for file ID {file_id}"
                            )

                        content_type = resp.headers.get("content-type", "")
                        if "text/html" in content_type:
                            # Not retriable — this is an auth failure, not a transient error
                            raise ValueError(
                                "Google Drive returned an HTML page instead of the file. "
                                "Google cookies may be missing or expired — go to Settings "
                                "and click 'Refresh Chrome Cookies' to reload them."
                            )

                        return await self._stream_to_file(resp, save_path, progress_callback)
            except ValueError:
                raise   # auth / HTML errors are not retriable
            except OSError:
                raise   # disk errors are not retriable
            except Exception:
                if attempt == retries - 1:
                    raise
                await asyncio.sleep(2 ** attempt)
        return None

    # ── Stream open response to file ───────────────────────────────────

    async def _stream_to_file(
        self,
        resp: httpx.Response,
        save_path: Path,
        progress_callback: Callable | None,
    ) -> Path | None:
        """
        BUG FIX #2: return None (not save_path) when cancelled mid-stream,
        so the caller does not treat a partial/deleted file as success.
        """
        resp.raise_for_status()
        total      = int(resp.headers.get("content-length", 0))
        downloaded = 0

        real_name = _cd_filename(resp.headers.get("content-disposition", ""))
        if real_name:
            save_path = save_path.parent / _sanitize(real_name)

        save_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(save_path, "wb") as fh:
                async for chunk in resp.aiter_bytes(8192):
                    if self._cancelled:
                        fh.close()
                        try:
                            save_path.unlink(missing_ok=True)
                        except Exception:
                            pass
                        return None   # ← was: return save_path (wrong)
                    fh.write(chunk)
                    downloaded += len(chunk)
                    if progress_callback:
                        progress_callback(downloaded, total)
        except Exception:
            try:
                save_path.unlink(missing_ok=True)
            except Exception:
                pass
            raise
        return save_path
