"""
Letterboxd Watchlist Cross-Checker — stdlib-only backend.

Finds:
  - Mutual Watchlist:       (WA ∩ WB) \\ (HA ∪ HB)
  - A's recs to B:          (HA ∩ WB) \\ HB        (with A's star rating)
  - B's recs to A:          (HB ∩ WA) \\ HA        (with B's star rating)

Data sources (no login, no API key):
  - Watchlists (full, paginated):  letterboxd.com/{user}/watchlist/page/N/
  - Watch history (recent only):   letterboxd.com/{user}/rss/
      (The /films/ and /diary/ pages are gated by a Cloudflare JS
       challenge, so RSS is our only available source for watched films.
       It typically contains the user's most recent ~50 logged entries.
       This means the "already-watched" filter is best-effort for users
       with older watches.)
  - Posters: parsed from each /film/{slug}/ page on demand, cached.

Run with:  python3 server.py
Then open http://localhost:8000
"""

from __future__ import annotations

import base64
import hmac
import html as html_lib
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://letterboxd.com"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
PUBLIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public")
PORT = int(os.environ.get("PORT", "8000"))
# Bind 127.0.0.1 locally; 0.0.0.0 inside a container / when HOST is set.
HOST = os.environ.get("HOST", "127.0.0.1")
# If APP_PASSWORD is set, all requests must supply Basic Auth with this
# password (any username). Leaving it unset disables the gate — useful for
# local development.
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
AUTH_REALM = "Watchlist Cross-Checker"

# ---------- Cache ----------
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_LOCK = threading.Lock()
USER_TTL = 24 * 60 * 60       # 24h for user lists
POSTER_TTL = 7 * 24 * 60 * 60  # 7d for posters


def cache_get(key: str):
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if not entry:
            return None
        expires, value = entry
        if time.time() > expires:
            _CACHE.pop(key, None)
            return None
        return value


def cache_set(key: str, value, ttl: int):
    with _CACHE_LOCK:
        _CACHE[key] = (time.time() + ttl, value)


# ---------- HTTP ----------
def fetch(url: str, timeout: int = 20) -> tuple[int, str | None]:
    """Return (status_code, text). status_code 0 for network errors."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            enc = resp.headers.get_content_charset() or "utf-8"
            return resp.status, data.decode(enc, errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


def _throttle():
    time.sleep(0.25 + random.random() * 0.4)  # 250–650ms jitter


# ---------- Watchlist parser (current Letterboxd markup, 2024+) ----------
# Posters live in <li class="griditem"> with an inner
# <div class="react-component" data-component-class="LazyPoster"
#      data-item-slug="..." data-item-name="Title (YYYY)"
#      data-item-link="/film/.../" ...>
_GRID_LI_RE = re.compile(r'<li\b[^>]*class="[^"]*\bgriditem\b[^"]*"[^>]*>(.*?)</li>', re.S)
# Fallback for older "poster-container" markup (just in case)
_OLD_LI_RE = re.compile(r'<li\b[^>]*class="[^"]*poster-container[^"]*"[^>]*>(.*?)</li>', re.S)
_LAZY_POSTER_RE = re.compile(
    r'<div\b[^>]*data-component-class="LazyPoster"[^>]*>', re.S,
)
_OLD_POSTER_RE = re.compile(
    r'<div\b[^>]*class="[^"]*film-poster[^"]*"[^>]*>', re.S,
)
_ATTR_RE = re.compile(r'([a-zA-Z0-9\-]+)="([^"]*)"')
_RATING_RE = re.compile(r'class="[^"]*\brated-(\d+)\b[^"]*"')
_YEAR_SUFFIX_RE = re.compile(r"\s*\((\d{4})\)\s*$")


def _parse_name_year(raw_name: str) -> tuple[str, str]:
    m = _YEAR_SUFFIX_RE.search(raw_name)
    if m:
        return raw_name[: m.start()].strip(), m.group(1)
    return raw_name.strip(), ""


def parse_griditem_html(html: str) -> list[dict]:
    """Parse current Letterboxd <li class="griditem"> rows.
    Returns [{slug, name, year, rating}] — rating is None unless the page
    includes a rated-N class (e.g. /films/ pages).
    """
    films: list[dict] = []
    seen: set[str] = set()

    for li_m in _GRID_LI_RE.finditer(html):
        li = li_m.group(1)
        p = _LAZY_POSTER_RE.search(li)
        if not p:
            continue
        attrs = dict(_ATTR_RE.findall(p.group(0)))
        slug = attrs.get("data-item-slug") or ""
        if not slug:
            link = attrs.get("data-item-link", "")
            m = re.match(r"/film/([^/]+)/?", link)
            if m:
                slug = m.group(1)
        if not slug or slug in seen:
            continue
        raw_name = html_lib.unescape(attrs.get("data-item-name") or slug)
        name, year = _parse_name_year(raw_name)

        rating: int | None = None
        r = _RATING_RE.search(li)
        if r:
            try:
                rating = int(r.group(1))
            except ValueError:
                rating = None

        seen.add(slug)
        films.append({"slug": slug, "name": name, "year": year, "rating": rating})

    if films:
        return films

    # Legacy-markup fallback (older Letterboxd HTML).
    for li_m in _OLD_LI_RE.finditer(html):
        li = li_m.group(1)
        p = _OLD_POSTER_RE.search(li)
        if not p:
            continue
        attrs = dict(_ATTR_RE.findall(p.group(0)))
        slug = attrs.get("data-film-slug") or ""
        if not slug or slug in seen:
            continue
        raw_name = html_lib.unescape(
            attrs.get("data-film-name") or attrs.get("data-item-name") or slug
        )
        name, year = _parse_name_year(raw_name)
        year = attrs.get("data-film-release-year") or year

        rating: int | None = None
        r = _RATING_RE.search(li)
        if r:
            try:
                rating = int(r.group(1))
            except ValueError:
                rating = None

        seen.add(slug)
        films.append({"slug": slug, "name": name, "year": year, "rating": rating})

    return films


# Back-compat alias — watchlist scraper uses the same parser.
parse_watchlist_html = parse_griditem_html


# ---------- Scrape watchlist (paginated) ----------
class UserNotFound(Exception):
    pass


class Blocked(Exception):
    pass


def scrape_watchlist(username: str) -> list[dict]:
    cache_key = f"wl:{username.lower()}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    out: list[dict] = []
    seen: set[str] = set()
    page = 1
    max_pages = 60  # safety cap
    while page <= max_pages:
        url = f"{BASE}/{urllib.parse.quote(username)}/watchlist/page/{page}/"
        status, html = fetch(url)
        if status == 404:
            if page == 1:
                raise UserNotFound(username)
            break
        if status == 403:
            if page == 1:
                raise Blocked("watchlist")
            break
        if not html:
            break
        films = parse_watchlist_html(html)
        if not films:
            break
        new = 0
        for f in films:
            if f["slug"] in seen:
                continue
            seen.add(f["slug"])
            out.append(f)
            new += 1
        if len(films) < 28 or new == 0:
            break
        page += 1
        _throttle()

    cache_set(cache_key, out, USER_TTL)
    return out


# ---------- Watch-history via RSS ----------
# RSS items look like:
#   <item>
#     <title>Pizza Man, 2011 - ★½</title>
#     <link>https://letterboxd.com/schaffrillas/film/pizza-man-2011/</link>
#     <letterboxd:filmTitle>Pizza Man</letterboxd:filmTitle>
#     <letterboxd:filmYear>2011</letterboxd:filmYear>
#     <letterboxd:memberRating>1.5</letterboxd:memberRating>
#     <description><![CDATA[ <p><img src="https://a.ltrbxd.com/.../poster.jpg"/></p> ...
#   </item>
# Some items are "list" or "review" posts — we only keep film-watch items
# (detected by presence of letterboxd:filmTitle or a /film/<slug>/ link).

_ITEM_RE = re.compile(r"<item>(.*?)</item>", re.S)
_LINK_RE = re.compile(r"<link>([^<]+)</link>")
_FILMTITLE_RE = re.compile(r"<letterboxd:filmTitle>([^<]*)</letterboxd:filmTitle>")
_FILMYEAR_RE = re.compile(r"<letterboxd:filmYear>([^<]*)</letterboxd:filmYear>")
_MEMBERRATING_RE = re.compile(r"<letterboxd:memberRating>([^<]*)</letterboxd:memberRating>")
_DESC_IMG_RE = re.compile(
    r"<img\s+src=\"([^\"]+)\"", re.I
)
_DESC_CDATA_RE = re.compile(r"<description>\s*<!\[CDATA\[(.*?)\]\]>\s*</description>", re.S)
_FILM_PATH_RE = re.compile(r"/(?:[^/]+/)?film/([a-z0-9][a-z0-9\-]*)/?")


def parse_rss_history(xml: str) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for m in _ITEM_RE.finditer(xml):
        body = m.group(1)
        link_m = _LINK_RE.search(body)
        if not link_m:
            continue
        link = link_m.group(1)
        path = urllib.parse.urlparse(link).path  # e.g. /user/film/pizza-man-2011/
        slug_m = _FILM_PATH_RE.search(path)
        if not slug_m:
            continue
        slug = slug_m.group(1)
        if slug in seen:
            continue
        ft = _FILMTITLE_RE.search(body)
        fy = _FILMYEAR_RE.search(body)
        mr = _MEMBERRATING_RE.search(body)
        name = html_lib.unescape(ft.group(1)) if ft else slug
        year = fy.group(1) if fy else ""
        rating_half: int | None = None
        if mr and mr.group(1).strip():
            try:
                rating_half = int(round(float(mr.group(1)) * 2))
                if rating_half <= 0:
                    rating_half = None
            except ValueError:
                rating_half = None
        poster = None
        dm = _DESC_CDATA_RE.search(body)
        if dm:
            im = _DESC_IMG_RE.search(dm.group(1))
            if im:
                poster = im.group(1)
        seen.add(slug)
        out.append(
            {
                "slug": slug,
                "name": name,
                "year": year,
                "rating": rating_half,
                "poster": poster,
            }
        )
    return out


def scrape_history(username: str) -> list[dict]:
    cache_key = f"hist:{username.lower()}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    url = f"{BASE}/{urllib.parse.quote(username)}/rss/"
    status, xml = fetch(url, timeout=25)
    if status == 404:
        raise UserNotFound(username)
    if status == 403 or not xml:
        # RSS blocked — return empty; caller will flag limitation.
        cache_set(cache_key, [], USER_TTL // 4)  # shorter TTL on failure
        return []
    items = parse_rss_history(xml)
    cache_set(cache_key, items, USER_TTL)
    return items


# ---------- Poster extraction from a /film/{slug}/ page ----------
_OG_IMAGE_RE = re.compile(r'<meta\s+property="og:image"\s+content="([^"]+)"', re.I)
_RESIZED_POSTER_RE = re.compile(
    r'https://a\.ltrbxd\.com/resized/film-poster/[^"\'\s]+?\.(?:jpg|png|webp)(?:\?[^"\'\s]*)?',
    re.I,
)


def fetch_poster(slug: str) -> str | None:
    cache_key = f"poster:{slug}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    url = f"{BASE}/film/{urllib.parse.quote(slug)}/"
    status, html = fetch(url, timeout=15)
    poster_url: str | None = None
    if html:
        m = _RESIZED_POSTER_RE.search(html)
        if m:
            poster_url = m.group(0)
        else:
            m = _OG_IMAGE_RE.search(html)
            if m:
                poster_url = m.group(1)
    cache_set(cache_key, poster_url, POSTER_TTL)
    return poster_url


def fill_posters(films: list[dict]) -> None:
    """Fill film['poster'] for entries missing a poster, in parallel."""
    need = [f for f in films if not f.get("poster")]
    if not need:
        return
    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = {ex.submit(fetch_poster, f["slug"]): f for f in need}
        for fut in as_completed(futures):
            f = futures[fut]
            try:
                f["poster"] = fut.result()
            except Exception:
                f["poster"] = None


# ---------- Comparison ----------
def index_by_slug(films: list[dict]) -> dict[str, dict]:
    return {f["slug"]: f for f in films}


def compare(user_a: str, user_b: str, deep: bool = False) -> dict:
    errors: dict[str, str] = {}
    results: dict[str, list[dict]] = {}

    # Watchlists always come from the fast HTML scrape.
    wl_jobs = {
        "WA": (scrape_watchlist, user_a),
        "WB": (scrape_watchlist, user_b),
    }
    # History: RSS for fast mode; Playwright for deep mode (later below).
    if not deep:
        hist_jobs = {
            "HA": (scrape_history, user_a),
            "HB": (scrape_history, user_b),
        }
    else:
        hist_jobs = {}  # handled separately after watchlists

    jobs = {**wl_jobs, **hist_jobs}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fn, u): name for name, (fn, u) in jobs.items()}
        for fut in as_completed(futs):
            name = futs[fut]
            try:
                results[name] = fut.result()
            except UserNotFound as e:
                errors[name] = f"user_not_found:{e}"
            except Blocked as e:
                errors[name] = f"blocked:{e}"
            except Exception as e:
                errors[name] = f"error:{type(e).__name__}"

    if deep:
        try:
            # Import lazily so the app still runs without playwright installed.
            from deep_scraper import deep_scrape_users
            deep_results = deep_scrape_users([user_a, user_b])
            results["HA"] = deep_results.get(user_a, [])
            results["HB"] = deep_results.get(user_b, [])
        except ImportError:
            errors["HA"] = "deep_unavailable:playwright_not_installed"
            errors["HB"] = "deep_unavailable:playwright_not_installed"
        except Exception as e:
            # Fall back to RSS on deep-scrape failure.
            errors["deep"] = f"deep_failed:{type(e).__name__}:{e}"
            try:
                results["HA"] = scrape_history(user_a)
                results["HB"] = scrape_history(user_b)
            except Exception:
                results.setdefault("HA", [])
                results.setdefault("HB", [])

    # If a user is wholly missing, raise UserNotFound.
    if "user_not_found" in errors.get("WA", "") and "user_not_found" in errors.get("HA", ""):
        raise UserNotFound(user_a)
    if "user_not_found" in errors.get("WB", "") and "user_not_found" in errors.get("HB", ""):
        raise UserNotFound(user_b)

    # If a user's watchlist is blocked, raise a friendly error.
    if errors.get("WA", "").startswith(("blocked", "user_not_found")):
        if errors["WA"].startswith("user_not_found"):
            raise UserNotFound(user_a)
        raise Blocked(f"{user_a}'s watchlist is blocked by Letterboxd right now.")
    if errors.get("WB", "").startswith(("blocked", "user_not_found")):
        if errors["WB"].startswith("user_not_found"):
            raise UserNotFound(user_b)
        raise Blocked(f"{user_b}'s watchlist is blocked by Letterboxd right now.")

    for name in ("WA", "HA", "WB", "HB"):
        results.setdefault(name, [])

    WA = index_by_slug(results["WA"])
    HA = index_by_slug(results["HA"])
    WB = index_by_slug(results["WB"])
    HB = index_by_slug(results["HB"])

    wa, ha, wb, hb = set(WA), set(HA), set(WB), set(HB)

    mutual_slugs = sorted((wa & wb) - (ha | hb))
    a_to_b_slugs = sorted((ha & wb) - hb)
    b_to_a_slugs = sorted((hb & wa) - ha)

    def build(slug: str, primary: dict, rating: int | None = None) -> dict:
        return {
            "slug": slug,
            "name": primary.get("name", slug),
            "year": primary.get("year", ""),
            "rating": rating,  # 1..10 half-stars or None
            "poster": primary.get("poster"),
            "letterboxd_url": f"{BASE}/film/{slug}/",
        }

    mutual = [build(s, WA.get(s) or WB.get(s) or {}) for s in mutual_slugs]
    a_to_b = [
        build(s, HA.get(s, {}) or WB.get(s, {}), (HA.get(s) or {}).get("rating"))
        for s in a_to_b_slugs
    ]
    b_to_a = [
        build(s, HB.get(s, {}) or WA.get(s, {}), (HB.get(s) or {}).get("rating"))
        for s in b_to_a_slugs
    ]

    # Fill posters for anything missing (watchlist-only films).
    fill_posters(mutual + a_to_b + b_to_a)

    def sort_key(f):
        r = f.get("rating")
        return (-(r if r is not None else -1), f.get("name", "").lower())

    a_to_b.sort(key=sort_key)
    b_to_a.sort(key=sort_key)
    mutual.sort(key=lambda f: f.get("name", "").lower())

    # Surface data-strategy limitations.
    notes: list[str] = []
    if deep and "deep" not in errors:
        notes.append(
            "Deep scan: watch history pulled from each user's full /films/ "
            "page via a headless browser — complete history, with ratings."
        )
    else:
        notes.append(
            "Watch history is read from each user's public RSS feed "
            "(Letterboxd blocks scraping of the full /films/ page), so "
            "only the most recent ~50 logged films are known. Older "
            "watches won't be filtered out of the Mutual Watchlist. "
            "Try Deep Scan for full history."
        )
    if "deep" in errors:
        notes.append(
            "Deep scan failed, so we fell back to the RSS feed. "
            f"({errors['deep']})"
        )
    if not results["HA"]:
        notes.append(f"No watched films found for {user_a}.")
    if not results["HB"]:
        notes.append(f"No watched films found for {user_b}.")

    return {
        "user_a": user_a,
        "user_b": user_b,
        "counts": {
            "watchlist_a": len(wa),
            "history_a": len(ha),
            "watchlist_b": len(wb),
            "history_b": len(hb),
        },
        "mutual": mutual,
        "a_to_b": a_to_b,
        "b_to_a": b_to_a,
        "notes": notes,
    }


# ---------- HTTP handler ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "LbxdCrossCheck/1.0"

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}")

    def _send_json(self, status: int, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        if not APP_PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:].strip()).decode("utf-8", "replace")
        except Exception:
            return False
        # Accept any username; only the password is checked.
        _, _, supplied = raw.partition(":")
        return hmac.compare_digest(supplied, APP_PASSWORD)

    def _send_auth_required(self):
        body = b"Authentication required."
        self.send_response(401)
        self.send_header("WWW-Authenticate", f'Basic realm="{AUTH_REALM}"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: str):
        if not os.path.isfile(path):
            self.send_error(404, "Not Found")
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(os.path.splitext(path)[1], "application/octet-stream")
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._check_auth():
            return self._send_auth_required()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/compare":
            qs = urllib.parse.parse_qs(parsed.query)
            a = (qs.get("a", [""])[0] or "").strip().lower()
            b = (qs.get("b", [""])[0] or "").strip().lower()
            deep = (qs.get("deep", ["0"])[0] or "0") in ("1", "true", "yes")
            if not a or not b:
                return self._send_json(400, {"error": "Please provide two usernames."})
            if not re.fullmatch(r"[a-z0-9_]{1,30}", a) or not re.fullmatch(r"[a-z0-9_]{1,30}", b):
                return self._send_json(
                    400, {"error": "Usernames can only contain letters, numbers, and underscores."}
                )
            try:
                t0 = time.time()
                result = compare(a, b, deep=deep)
                result["deep"] = deep
                result["elapsed_seconds"] = round(time.time() - t0, 2)
                return self._send_json(200, result)
            except UserNotFound as e:
                return self._send_json(404, {"error": f"Couldn’t find Letterboxd user “{e}”."})
            except Blocked as e:
                return self._send_json(502, {"error": str(e)})
            except Exception as e:
                return self._send_json(500, {"error": f"Something went wrong: {type(e).__name__}."})

        if path == "/" or path == "":
            return self._send_file(os.path.join(PUBLIC_DIR, "index.html"))
        safe = os.path.normpath(path).lstrip(os.sep)
        candidate = os.path.join(PUBLIC_DIR, safe)
        if not candidate.startswith(PUBLIC_DIR):
            self.send_error(403, "Forbidden")
            return
        self._send_file(candidate)


def main():
    bind_label = "localhost" if HOST == "127.0.0.1" else HOST
    print(f"Letterboxd Cross-Checker running at http://{bind_label}:{PORT}")
    if APP_PASSWORD:
        print(f"Password gate is ON (realm: {AUTH_REALM!r}).")
    else:
        print("Password gate is OFF — set APP_PASSWORD env var to enable.")
    print("Press Ctrl+C to stop.")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.shutdown()


if __name__ == "__main__":
    main()
