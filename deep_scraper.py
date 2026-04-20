"""
Playwright-backed scraper for Letterboxd /films/ (full watch history).

Needed because /films/ and /diary/ are served behind a Cloudflare JS
challenge that stdlib urllib can't pass. Playwright runs a real Chromium
browser which executes the challenge script and returns the real page.

Exposes one function:
    deep_scrape_users(usernames, user_agent) -> dict[username, list[film]]
where film = {slug, name, year, rating}.
"""
from __future__ import annotations

import time
from typing import Callable, Optional

from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

import server  # re-use parse_griditem_html + cache helpers

BASE = "https://letterboxd.com"
CHROME_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)
MAX_PAGES = 80           # ~5760 films — Letterboxd caps film grids at 72/page
HARD_TIMEOUT_MS = 45000  # per page
GRID_WAIT_MS = 40000     # CF challenge can take 10–20s to auto-solve; give it room
CACHE_TTL = 24 * 60 * 60  # 24h, same as RSS cache


def _fetch_page(browser, url: str) -> str:
    """Fetch one /films/ page in a fresh browser context. Letterboxd's
    Cloudflare re-challenges subsequent requests in the same session, but
    first-time requests from a new session pass quickly. Trading ~1.5s of
    context-startup per page for reliable pagination."""
    ctx = browser.new_context(
        user_agent=CHROME_UA,
        viewport={"width": 1280, "height": 900},
        locale="en-US",
        timezone_id="America/Los_Angeles",
    )
    try:
        page = ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=HARD_TIMEOUT_MS)

        # Wait out any Cloudflare interstitial.
        if "Just a moment" in (page.title() or ""):
            try:
                page.wait_for_function(
                    "() => !document.title.includes('Just a moment')",
                    timeout=GRID_WAIT_MS,
                )
            except PWTimeout:
                pass

        try:
            page.wait_for_selector(
                "li.griditem, section.empty-text, .empty-text",
                state="attached",
                timeout=15000,
            )
        except PWTimeout:
            pass

        return page.content()
    finally:
        try:
            ctx.close()
        except PWError:
            pass


def _scrape_user(browser, username: str, progress: Optional[Callable[[str], None]]) -> list[dict]:
    """Walk /films/ pagination, using a fresh browser context per page."""
    out: list[dict] = []
    seen: set[str] = set()

    for page_num in range(1, MAX_PAGES + 1):
        url = f"{BASE}/{username}/films/page/{page_num}/"
        if progress:
            progress(f"{username}: loading films page {page_num}…")
        try:
            html = _fetch_page(browser, url)
        except PWTimeout:
            if page_num == 1:
                raise RuntimeError(f"Timed out loading /films/ for {username}")
            break

        films = server.parse_griditem_html(html)
        if not films:
            if page_num == 1:
                # Either private profile, no films, or CF blocked us hard.
                if "Just a moment" in html:
                    raise RuntimeError(
                        f"Cloudflare blocked headless access to {username}'s /films/."
                    )
                # Treat as empty watch history.
                return []
            break

        new = 0
        for f in films:
            if f["slug"] in seen:
                continue
            seen.add(f["slug"])
            out.append(f)
            new += 1

        if len(films) < 72 or new == 0:
            break

        # Polite pacing between pages.
        time.sleep(0.6)

    return out


def deep_scrape_users(
    usernames: list[str],
    progress: Optional[Callable[[str], None]] = None,
) -> dict[str, list[dict]]:
    """Scrape /films/ for each username, returning slug-level dicts per user.

    Results are cached per-user under key 'hist-deep:{username}' with 24h TTL.
    """
    result: dict[str, list[dict]] = {}
    to_scrape: list[str] = []
    for u in usernames:
        cached = server.cache_get(f"hist-deep:{u.lower()}")
        if cached is not None:
            if progress:
                progress(f"{u}: cached.")
            result[u] = cached
        else:
            to_scrape.append(u)

    if not to_scrape:
        return result

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
            ],
        )
        try:
            for u in to_scrape:
                films = _scrape_user(browser, u, progress)
                server.cache_set(f"hist-deep:{u.lower()}", films, CACHE_TTL)
                result[u] = films
        finally:
            browser.close()

    return result
