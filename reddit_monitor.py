#!/usr/bin/env python3
"""
Reddit keyword monitor (CLI engine).

Polls a list of subreddits for new threads matching weighted intent
keywords, ranks them by recency and engagement, persists state in
SQLite so duplicates are suppressed across runs, and prints a ranked
digest.

Usage:
    python reddit_monitor.py                    # one-shot scan
    python reddit_monitor.py --watch            # loop every N seconds
    python reddit_monitor.py --reset            # clear seen-posts state

Reddit requires OAuth or a session cookie for reliable .json polling.
You can configure:
    REDDIT_COOKIE        (Cookie header from a logged-in session)
  or OAuth credentials:
    REDDIT_CLIENT_ID     (from https://www.reddit.com/prefs/apps)
    REDDIT_CLIENT_SECRET
    REDDIT_REFRESH_TOKEN (run auth_setup.py once to obtain)
    REDDIT_USER_AGENT    (any descriptive string)
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR = Path(os.environ.get("REDDIT_MONITOR_DATA_DIR", str(Path.home() / ".reddit-monitor")))
STATE_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = STATE_DIR / "seen.db"

# Default CLI subreddit list (example: developer tools & SaaS monitoring).
# When using the web app or scan_cron.py, subreddits are loaded from
# targets.txt / per-project DB config (POST /api/projects/{id}/subs).
SUBREDDITS = [
    "selfhosted",
    "devops",
    "webdev",
    "SideProject",
    "SaaS",
    "homelab",
    "sysadmin",
    "docker",
    "kubernetes",
    "programming",
    "IndieHackers",
    "startups",
    "Python",
    "javascript",
    "typescript",
]

# Default CLI keywords ranked by intent weight (1-10). Higher score =
# stronger signal that the poster is asking for recommendations or help.
# When using the web app, keywords are stored per project in SQLite
# (POST /api/projects/{id}/keywords) and seeded from keywords.txt.
KEYWORDS = {
    "looking for a tool": 10,
    "best alternative to": 10,
    "recommendations for": 10,
    "what tool do you use": 10,
    "anyone recommend a tool": 10,
    "how do you monitor": 10,
    "open source alternative": 9,
    "self-hosted alternative": 9,
    "any recommendations for": 9,
    "looking for recommendations": 9,
    "how do you track": 9,
    "best tool for": 9,
    "alternative to": 9,
    "switching from": 9,
    "migrating away from": 9,
    "keyword monitoring": 8,
    "uptime monitoring": 8,
    "status page": 8,
    "log aggregation": 8,
    "alert fatigue": 8,
    "webhook notifications": 8,
    "workflow automation": 8,
    "ci/cd pipeline": 8,
    "automated alerts": 8,
    "incident management": 8,
    "observability stack": 8,
    "error tracking": 8,
    "developer tools": 7,
    "self-hosting": 7,
    "docker compose": 7,
    "deployment workflow": 7,
    "monitoring stack": 7,
    "saas stack": 7,
    "side project": 7,
    "micro saas": 7,
    "solo founder": 7,
    "indie hacker": 7,
    "reverse proxy": 7,
    "rate limiting": 7,
    "how do you handle": 6,
    "best way to automate": 6,
    "too expensive": 6,
    "pricing increase": 6,
    "vendor lock-in": 6,
    "simple lightweight tool": 6,
    "cron job monitoring": 6,
    "sqlite in production": 6,
    "fastapi deployment": 6,
    "homelab stack": 5,
    "worth self-hosting": 5,
    "favorite cli tool": 5,
    "tech stack advice": 5,
    "build vs buy": 5,
}

# Posts older than this on first sighting are too stale to comment on.
MAX_AGE_HOURS = 18


# ─── Reddit OAuth helpers ──────────────────────────────────────────────


def get_cookie_header(project_id: int | None = None) -> str | None:
    """Return the Cookie header value to use for Reddit API requests,
    or None if not configured.

    The scanner accepts a single cookie blob (the literal Cookie header
    value) so the user can paste whatever they copied from the browser
    dev tools — typically `reddit_session=...; token_v2=...` or the
    full `cookie:` value from the network tab.

    Resolution order:
      1. project_secrets.REDDIT_COOKIE (per-project)
      2. REDDIT_COOKIE env var (global / CLI fallback)
    """
    if project_id is not None:
        try:
            import db as _db
            secrets = _db.get_project_secrets(project_id)
            cookie = secrets.get("REDDIT_COOKIE", "")
            if cookie:
                return cookie
        except Exception:
            pass
    return os.environ.get("REDDIT_COOKIE") or None


# ─── Rate-limit state ──────────────────────────────────────────────
# Reddit's cookie tier allows ~100 requests per ~10 minutes. Tracking
# the remaining-budget headers lets us bail out before we hit a hard
# 429 instead of racking up rejections. The state is module-level so
# it persists across the scan loop without a global; one process,
# one budget.

# Thresholds:
#   PAUSE_THRESHOLD: stop when remaining <= this value. Below 10 we
#     are close to getting 429'd; stop and let the user see partial
#     results rather than burning requests on 429s.
#   COOLDOWN_SECONDS: when Reddit returns 429, wait this long
#     before retrying. Default 600s (10 min) so we don't hammer.
import json as _json
import threading as _threading

class _RateLimitState:
    def __init__(self):
        self.remaining: int | None = None
        self.used: int | None = None
        self.reset_at: int | None = None  # unix seconds
        self.last_429_at: float = 0.0
        self.lock = _threading.RLock()  # re-entrant: snapshot()
                       # calls cooldown_remaining() inside the lock

    def update_from_response(self, headers) -> None:
        """Pull x-ratelimit-* headers from a successful response.

        Note: x-ratelimit-reset is a DELTA in MINUTES until reset,
        not a Unix timestamp. We convert to an absolute timestamp
        so the cooldown math is consistent across reads.
        """
        with self.lock:
            try:
                self.remaining = float(headers.get("x-ratelimit-remaining", self.remaining))
                self.used = float(headers.get("x-ratelimit-used", self.used))
            except (TypeError, ValueError):
                pass
            try:
                # Reddit OAuth and cookie tiers both return reset
                # in minutes (delta). Multiply by 60 to get seconds.
                # The window resets when the SHORTEST delta expires,
                # so only overwrite if the new absolute value is
                # earlier (smaller) than what we already have.
                reset_delta_min = headers.get("x-ratelimit-reset")
                if reset_delta_min is not None:
                    candidate = time.time() + float(reset_delta_min) * 60
                    if self.reset_at is None or candidate < self.reset_at:
                        self.reset_at = candidate
            except (TypeError, ValueError):
                pass

    def record_429(self) -> None:
        with self.lock:
            self.last_429_at = time.time()

    def should_pause(self) -> bool:
        """Return True if we have less than PAUSE_THRESHOLD cheap
        requests left in the current ~10-minute window."""
        with self.lock:
            if self.remaining is None:
                return False  # no info, keep going
            return self.remaining <= 10

    def cooldown_remaining(self) -> float:
        """How many seconds before the rate limit resets, if we know."""
        with self.lock:
            if self.reset_at is None:
                return 0.0
            return max(0.0, self.reset_at - time.time())

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "remaining": self.remaining,
                "used": self.used,
                "reset_at": self.reset_at,
                "cooldown_remaining_s": round(self.cooldown_remaining(), 1),
                "last_429_at": self.last_429_at,
            }


_rate_limit = _RateLimitState()


def fetch_subreddit_new(
    subreddit: str, cookie_header: str | None, limit: int = 25,
) -> list[dict]:
    """Fetch new posts for a subreddit. Returns normalized list of
    {id, title, url, author, created_utc, score, num_comments, selftext}.

    Uses cookie auth (the user pastes a Cookie header value). Hits
    the public www.reddit.com endpoint, NOT oauth.reddit.com — that's
    the OAuth bearer path which requires app registration. Cookie auth
    works against the same /r/{sub}/new.json endpoint with a literal
    Cookie header.

    Rate-limit handling: if Reddit returns 429 or 503, we honor the
    Retry-After header (default 2s) and retry once. If we still get
    throttled, we bail and return [] — better to scan fewer subs than
    to get the account flagged.

    Note: Reddit's `?after=` cursor is ignored on the JSON endpoint
    in 2026 — same posts come back whether or not you pass it. The
    scanner instead dedupes by post_id at the DB level.
    
    """
    ua = os.environ.get(
        "REDDIT_USER_AGENT",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    )
    headers = {"User-Agent": ua}
    if cookie_header:
        headers["Cookie"] = cookie_header
    url = f"https://www.reddit.com/r/{subreddit}/new.json?limit={limit}"
    last_err = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                _rate_limit.update_from_response(resp.headers)
                data = json.loads(resp.read())
            return _normalize_posts(data, subreddit)
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                _rate_limit.record_429()
                # Honor Retry-After (Reddit returns seconds; on cookie
                # tier it's typically 60-600). Cap at 30s so the scan
                # can bail out and return a partial result rather
                # than block the user for the full reset window.
                retry_after = e.headers.get("Retry-After")
                try:
                    wait = int(retry_after) if retry_after else 30
                except ValueError:
                    wait = 30
                wait = min(wait, 30)
                # Update headers if present
                _rate_limit.update_from_response(e.headers)
                if attempt == 0:
                    time.sleep(wait)
                    continue
            elif e.code in (500, 502, 503, 504):
                retry_after = e.headers.get("Retry-After")
                wait = int(retry_after) if (retry_after and retry_after.isdigit()) else 5
                if attempt == 0:
                    time.sleep(wait)
                    continue
            elif e.code in (404, 403):
                # Sub banned / quarantined / private. Permanent — skip.
                break
            break
        except Exception as e:
            last_err = e
            break
    print(f"  fetch r/{subreddit}: HTTP {last_err.code if last_err else '?'}", file=sys.stderr)
    return []


def _normalize_posts(data: dict, subreddit: str) -> list[dict]:
    """Convert Reddit's JSON shape into the flat dict the scanner uses."""
    out = []
    for child in data.get("data", {}).get("children", []):
        d = child.get("data", {})
        out.append(
            {
                "id": d.get("id"),
                "subreddit": d.get("subreddit"),
                "title": d.get("title", ""),
                "url": "https://reddit.com" + d.get("permalink", ""),
                "author": d.get("author"),
                "created_utc": d.get("created_utc"),
                "score": d.get("score", 0),
                "num_comments": d.get("num_comments", 0),
                "selftext": (d.get("selftext") or "")[:500],
            }
        )
    return out


def fetch_with_pacing(subreddit: str, cookie_header: str | None, limit: int = 25) -> list[dict]:
    """Same as fetch_subreddit_new but with a global rate-limiter.

    Reddit's rate limit is roughly 60 RPM for unauthenticated and 100+
    RPM with cookies. We default to ~50 RPM (1.2s between requests) so
    we stay under the threshold even on noisy networks. Failed requests
    already backoff via Retry-After, so this is the floor — not the
    ceiling.
    """
    PACING = 1.2  # seconds between requests
    last = fetch_with_pacing._last_call
    if last is not None:
        elapsed = time.time() - last
        if elapsed < PACING:
            time.sleep(PACING - elapsed)
    result = fetch_subreddit_new(subreddit, cookie_header, limit)
    fetch_with_pacing._last_call = time.time()
    return result
fetch_with_pacing._last_call = None


def fetch_via_rss_bridge(subreddit: str, limit: int) -> list[dict]:
    """Fallback when OAuth isn't set up. Hits an unofficial RSS bridge.
    Limited to ~25 posts, no body text, no engagement metrics."""
    bridges = [
        f"https://www.reddit.com/r/{subreddit}/new.rss",
        f"https://nitter.net/{subreddit}/rss",  # unlikely to work for reddit
    ]
    return []  # bridges are unreliable in 2026; just return empty
    # Implementation would parse RSS XML here. Left as TODO if
    # user wants to wire a specific bridge like fetchrss.com.


# ─── Matching & scoring ────────────────────────────────────────────────


def score_post(post: dict) -> tuple[int, list[str]]:
    """Return (score, matched_keywords) for a post."""
    haystack = (post["title"] + " " + post.get("selftext", "")).lower()
    matches: list[str] = []
    total = 0
    for kw, weight in KEYWORDS.items():
        if kw.lower() in haystack:
            matches.append(kw)
            total += weight
    # Engagement bonus only when keywords matched — keeps the signal
    # clean (an active off-topic thread without keyword matches stays at 0).
    if matches:
        if post.get("num_comments", 0) >= 3:
            total += 2
        if post.get("score", 0) >= 5:
            total += 1
    return total, matches


def age_hours(post: dict) -> float:
    created = post.get("created_utc")
    if not created:
        return 999.0
    return (
        datetime.now(timezone.utc).timestamp() - float(created)
    ) / 3600


# ─── State (SQLite) ────────────────────────────────────────────────────


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen (
            post_id TEXT PRIMARY KEY,
            first_seen_at REAL NOT NULL,
            score INTEGER,
            comment_posted INTEGER DEFAULT 0
        )
        """
    )
    conn.commit()
    return conn


def already_seen(conn: sqlite3.Connection, post_id: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM seen WHERE post_id = ?", (post_id,)
    )
    return cur.fetchone() is not None


def mark_seen(
    conn: sqlite3.Connection,
    post_id: str,
    score: int,
    comment_posted: bool = False,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO seen(post_id, first_seen_at, score, comment_posted) VALUES (?, ?, ?, ?)",
        (post_id, time.time(), score, int(comment_posted)),
    )
    conn.commit()


def mark_commented(conn: sqlite3.Connection, post_id: str) -> None:
    conn.execute(
        "UPDATE seen SET comment_posted = 1 WHERE post_id = ?",
        (post_id,),
    )
    conn.commit()


# ─── Main loop ─────────────────────────────────────────────────────────


def scan_once(verbose: bool = True) -> list[dict]:
    cookie = get_cookie_header()
    if not cookie and verbose:
        print(
            "  note: REDDIT_COOKIE not set — see README to wire cookie auth.\n"
            "        Until then, no posts will be fetched.",
            file=sys.stderr,
        )

    conn = db()
    cookie = get_cookie_header()
    results: list[dict] = []
    for sub in SUBREDDITS:
        posts = fetch_subreddit_new(sub, cookie)
        for p in posts:
            if already_seen(conn, p["id"]):
                continue
            s, matches = score_post(p)
            if s <= 0:
                mark_seen(conn, p["id"], 0)
                continue
            age = age_hours(p)
            if age > MAX_AGE_HOURS:
                mark_seen(conn, p["id"], 0)
                continue
            p["_score"] = s
            p["_matches"] = matches
            p["_age_hours"] = age
            mark_seen(conn, p["id"], s)
            results.append(p)
    conn.close()
    results.sort(key=lambda x: (x["_score"], -x["_age_hours"]), reverse=True)
    return results


def print_digest(results: list[dict]) -> None:
    if not results:
        print("\n  no new matching posts in this scan.\n")
        return
    print(f"\n  {len(results)} new matching post(s):\n")
    for i, p in enumerate(results, 1):
        age = f"{p['_age_hours']:.1f}h"
        eng = f"{p['score']}pts/{p['num_comments']}c"
        kw = ",".join(p["_matches"][:3])
        print(f"  [{i}] r/{p['subreddit']}  {age}  {eng}  score={p['_score']}")
        print(f"      {p['title']}")
        print(f"      {p['url']}")
        if p.get("selftext"):
            snippet = p["selftext"][:140].replace("\n", " ")
            print(f"      > {snippet}…")
        print(f"      matched: {kw}")
        print()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--watch", action="store_true", help="loop every N seconds")
    parser.add_argument("--interval", type=int, default=1800, help="watch interval (s)")
    parser.add_argument("--reset", action="store_true", help="clear seen-posts state")
    args = parser.parse_args()

    if args.reset:
        if DB_PATH.exists():
            DB_PATH.unlink()
            print(f"  cleared {DB_PATH}")
        return 0

    if args.watch:
        print(
            f"  watching subreddits={SUBREDDITS} every {args.interval}s. ctrl-c to stop."
        )
        while True:
            print(f"\n  scan @ {datetime.now().strftime('%H:%M:%S')}")
            results = scan_once(verbose=False)
            print_digest(results)
            time.sleep(args.interval)
    else:
        results = scan_once(verbose=True)
        print_digest(results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
