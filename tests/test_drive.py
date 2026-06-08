"""
Standalone test: log into Moodle, then open a Google Drive file URL and
print every network request the browser makes.

Run:
    python tests/test_drive.py

The browser is NON-headless so you can watch what happens and complete any
2FA prompt if Google asks for it.
"""

import asyncio
import sys
from pathlib import Path

# ── Config ────────────────────────────────────────────────────────────────────

MOODLE_URL      = "https://lms.appliedit.sltc.ac.lk"
MOODLE_USERNAME = "23da2-0473"
MOODLE_PASSWORD = "ICST@6010"

DRIVE_URL = (
    "https://drive.google.com/file/d/"
    "1sJiOdv__HfNqWMafhIuJDuMomNgC_Fu3/view"
)

# ── User-agent ────────────────────────────────────────────────────────────────

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# ── Helpers ───────────────────────────────────────────────────────────────────

def sep(title: str = "") -> None:
    width = 72
    if title:
        pad = (width - len(title) - 2) // 2
        print(f"\n{'─' * pad} {title} {'─' * pad}\n")
    else:
        print("─" * width)


# ── Main ──────────────────────────────────────────────────────────────────────

async def main() -> None:
    from playwright.async_api import async_playwright, TimeoutError as PWTimeout

    async with async_playwright() as pw:
        # ── Launch real Chrome (visible) ──────────────────────────────────────
        try:
            browser = await pw.chromium.launch(
                headless=False,
                channel="chrome",
                args=["--start-maximized"],
            )
        except Exception:
            # Fall back to Playwright's bundled Chromium
            browser = await pw.chromium.launch(
                headless=False,
                args=["--start-maximized"],
            )

        context = await browser.new_context(
            user_agent=UA,
            viewport=None,          # use the maximised window size
        )

        # ── Collect ALL network requests ──────────────────────────────────────
        requests_log: list[dict] = []

        def on_request(req) -> None:
            requests_log.append({
                "method":   req.method,
                "url":      req.url,
                "resource": req.resource_type,
            })

        context.on("request", on_request)

        # ── Step 1: Moodle login ──────────────────────────────────────────────
        sep("STEP 1 — Moodle login")
        page = await context.new_page()

        print(f"Navigating to {MOODLE_URL}/login/index.php …")
        await page.goto(
            f"{MOODLE_URL}/login/index.php",
            timeout=60_000,
            wait_until="domcontentloaded",
        )

        await page.fill("#username", MOODLE_USERNAME)
        await page.fill("#password", MOODLE_PASSWORD)
        await page.click("#loginbtn")

        try:
            await page.wait_for_selector(
                "[data-key='logout'], a[href*='logout'], .usermenu, "
                "#user-menu-toggle, .userbutton",
                timeout=30_000,
            )
            print("✓ Moodle login successful")
        except PWTimeout:
            print("✗ Moodle login timed out — continuing anyway")

        # Print Moodle cookies
        moodle_cookies = await context.cookies()
        print(f"  Moodle cookies captured: {len(moodle_cookies)}")
        for c in moodle_cookies:
            print(f"    {c['domain']:40s}  {c['name']}")

        # ── Step 2: Open Google Drive file ────────────────────────────────────
        sep("STEP 2 — Open Google Drive file")

        # Clear the request log so we only see Drive-related requests
        requests_log.clear()

        print(f"Navigating to:\n  {DRIVE_URL}\n")
        drive_page = await context.new_page()

        try:
            await drive_page.goto(
                DRIVE_URL,
                timeout=60_000,
                wait_until="domcontentloaded",
            )
        except Exception as exc:
            print(f"Navigation error (non-fatal): {exc}")

        # Wait a few seconds for any async requests to fire
        print("Waiting 5 s for async requests …")
        await asyncio.sleep(5)

        final_url = drive_page.url
        print(f"\nFinal URL after navigation:\n  {final_url}")

        # ── Step 3: Print all captured requests ───────────────────────────────
        sep("NETWORK REQUESTS (Drive page)")

        if not requests_log:
            print("  (no requests captured)")
        else:
            # Group by resource type
            by_type: dict[str, list] = {}
            for r in requests_log:
                by_type.setdefault(r["resource"], []).append(r)

            for rtype, reqs in sorted(by_type.items()):
                print(f"\n[{rtype.upper()}]  ({len(reqs)} requests)")
                for r in reqs:
                    print(f"  {r['method']:6s}  {r['url'][:120]}")

        sep("SUMMARY")
        print(f"Total requests captured : {len(requests_log)}")

        # Highlight Google / Drive domains
        google_reqs = [
            r for r in requests_log
            if any(d in r["url"] for d in (
                "google.com", "googleapis.com",
                "usercontent.google", "gstatic.com",
            ))
        ]
        print(f"Google-domain requests  : {len(google_reqs)}")

        # Show cookies the browser now holds for Drive domains
        drive_cookies = await context.cookies([
            "https://google.com",
            "https://drive.google.com",
            "https://drive.usercontent.google.com",
            "https://accounts.google.com",
        ])
        print(f"\nGoogle/Drive cookies in browser: {len(drive_cookies)}")
        for c in drive_cookies:
            print(f"    {c['domain']:45s}  {c['name']}")

        sep()
        print("Browser left open — close it manually when done.")
        print("Press Ctrl+C to exit the script.\n")

        # Keep the browser open so you can inspect the page
        try:
            await asyncio.Event().wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass

        await browser.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)
