# Letterboxd Watchlist Cross-Checker

A zero-dependency web app that compares two Letterboxd profiles and finds the
perfect movie for them to watch together.

## Run it

```
python3 server.py
```

Then open http://localhost:8000.

No `pip install`, no Node, no API key — Python 3.9+ standard library only.

## What it does

Enter two public Letterboxd usernames and you get:

- **Mutual Watchlist** — films both have on their watchlist, neither has seen.
- **A → B** — films A has logged (with their star rating) that B wants to see.
- **B → A** — the mirror case.

Each card shows the poster, title, year, and (for one-sided picks) the watcher's
star rating, and links out to Letterboxd.

## How it scrapes

Letterboxd's public API is in closed beta so the app uses the public web:

| Data | Source | Notes |
|---|---|---|
| Watchlist | `letterboxd.com/{user}/watchlist/page/N/` | Full list, paginated, server-rendered HTML |
| Watch history | `letterboxd.com/{user}/rss/` | Recent ~50 entries with ratings and posters inline |
| Posters | `letterboxd.com/film/{slug}/` | Fetched only for films shown in results, cached 7d |

**Why RSS for watch history?** Letterboxd's `/films/` and `/diary/` pages are
served behind a Cloudflare JS challenge that stdlib scrapers can't pass. The
public RSS feed isn't gated, so we use it — but it's capped at the user's most
recent ~50 logged films. The upside: it includes `letterboxd:memberRating` and
poster image URLs, so the data we do get is richer than the HTML pages. The
downside: older watches won't be filtered out of the Mutual Watchlist. The UI
surfaces this caveat on every run.

### Polite scraping

- Realistic `User-Agent` (no "python-urllib/3.9").
- 250–650ms randomized jitter between paginated watchlist requests.
- All results cached in-memory for 24h per user, posters for 7d.
- No browser automation — all work done with stdlib `urllib` + `re`.

## Project layout

```
server.py               # HTTP server + scraper + cache + comparison
public/
  index.html
  styles.css
  app.js
```

## What's there vs. the brief

MVP ✅
- Username input form
- Watchlist scrape with pagination
- Mutual-unseen intersection `(WA ∩ WB) \ (HA ∪ HB)`
- Poster UI with slug-based cross-reference (not title strings)

Stretch ✅
- One-sided watches: `(HA ∩ WB) \ HB` and mirror, with star ratings
- Sorted by rating desc (then title)
- Cached per user + per poster

Not done (would require more scope / auth)
- TMDb integration (not needed — Letterboxd's own poster URLs are in the RSS
  and film pages, and crops are 2:3 like the Letterboxd app).
- Full watch-history scraping — gated by Cloudflare. A paid proxy or headless
  browser would be required to lift this constraint.
- Runtime / release-date sort controls (the data isn't in the RSS feed we
  already fetch; would need another per-film request).

## Stack

Python stdlib only:
`http.server`, `urllib.request`, `re`, `html`, `concurrent.futures`, `json`.
