"""
Scanner — bridges the CLI's reddit_monitor.py scan engine to the
web app's per-project configuration.

Why import from reddit_monitor.py rather than duplicate?
  - One place to fix OAuth bugs, rate limit handling, RSS fallback
  - The CLI tool stays a usable standalone script
  - The web app inherits any improvements

The CLI's module-level SUBREDDITS and KEYWORDS are ignored here —
the scanner reads them from the project's DB config instead.
"""
from __future__ import annotations

import random
from pathlib import Path
from typing import Iterable

import reddit_monitor


def parse_targets_file(path: str = "targets.txt") -> tuple[list[str], list[str], list[str]]:
    """Parse targets.txt into (core, long_tail, warmup).

    The file format:
      # comments start with #
      === TIER 1: CORE ===       <- everything below is core until
                                    the next marker
      === TIER 2: LONG TAIL ===  <- everything below is long tail
      === TIER 3: WARMUP ===     <- everything below is warmup

    Returns (core, long_tail, warmup). Missing tier → empty list.
    """
    p = Path(path)
    if not p.exists():
        return ([], [], [])
    core: list[str] = []
    long_tail: list[str] = []
    warmup: list[str] = []
    current = core
    # Tier markers can be either:
    #   - explicit: "=== TIER 1: CORE ===" or "=== TIER 2: LONG TAIL ==="
    #   - mixed with comments: "# === TIER 1: CORE ==="
    # We require the "#" / "===" prefix AND a digit immediately
    # after "TIER", so descriptive prose like "TIER 1 — Core:"
    # in the header doesn't trigger an early switch.
    def is_tier_marker(s_upper: str) -> str | None:
        # Strip leading "#" and "=== " decoration
        cleaned = s_upper.lstrip("#").strip().strip("=").strip()
        for digit in ("1", "2", "3"):
            if cleaned.startswith(f"TIER {digit}") or cleaned.startswith(f"TIER{digit}"):
                return {"1": "core", "2": "long_tail", "3": "warmup"}[digit]
        return None

    for line in p.read_text().splitlines():
        s = line.strip()
        if not s:
            continue
        # Regular comment or non-tier-marker line: skip
        if s.startswith("#") and is_tier_marker(s.upper()) is None:
            continue
        # Strip leading "#" for tier detection
        upper = s.lstrip("#").strip()
        marker = is_tier_marker(upper)
        if marker is not None:
            current = {"core": core, "long_tail": long_tail, "warmup": warmup}[marker]
            continue
        if s.startswith("#"):
            # Other comment: skip
            continue
        current.append(s)
    return (core, long_tail, warmup)


def build_scan_subs(
    core_subs: list[str],
    long_tail_subs: list[str],
    warmup_subs: list[str] | None = None,
    long_tail_sample: int = 25,
    include_warmup: bool = False,
    seed: int | None = None,
) -> list[str]:
    """Combine core + sampled long tail (+ optional warmup) into the
    subs to scan.

    The core list is always scanned first (high-yield). Then a
    random sample of the long tail is appended (default 25). When
    include_warmup=True, the warmup subs are appended last — these
    are scanned separately for the "account warmup" feature so
    the regular project doesn't burn budget on lower-value subs.

    Pass seed for deterministic sampling (cron-specific).
    """
    rng = random.Random(seed)
    sample = long_tail_subs[:]
    if long_tail_sample and len(sample) > long_tail_sample:
        sample = rng.sample(sample, long_tail_sample)
    out = core_subs + sample
    if include_warmup and warmup_subs:
        out += warmup_subs
    return out
from reddit_monitor import (
    MAX_AGE_HOURS,
    age_hours,
    fetch_subreddit_new,
    fetch_with_pacing,
    get_cookie_header,
)


# Warmup keywords — broader than product-specific keywords.
# Used for the warmup tier so general Q&A / builder communities
# (AskProgramming, NoStupidQuestions, etc.) yield a small handful of
# threads where the persona can genuinely help without any pitching.
WARMUP_KEYWORDS = {
    # Advice & troubleshooting
    "how do you handle": 5, "how do you deal with": 5,
    "looking for advice": 5, "advice for": 4,
    "best practices": 5, "recommended setup": 5,
    "what stack": 5, "tech stack": 5,
    "worth learning": 4, "where to start": 4,
    # Developer workflow & tooling
    "debugging": 4, "code review": 4,
    "side project": 5, "first time deploying": 6,
    "self-hosted": 5, "self-hosting": 5,
    "docker": 4, "automation": 4,
    "monitoring": 4, "open source": 4,
    "build vs buy": 5, "performance issue": 5,
    # Career & team questions
    "career advice": 5, "junior developer": 5,
    "senior engineer": 4, "burnout": 5,
    "burned out": 5, "imposter syndrome": 5,
    "first dev job": 6, "technical interview": 5,
    "switching careers": 5, "remote work": 4,
}


def score_post_with_keywords(
    post: dict, keywords: dict[str, int], warmup: bool = False,
    min_score: int = 0,
) -> tuple[int, list[str]]:
    """Same scoring logic as reddit_monitor.score_post, but with
    caller-supplied keyword weights instead of the module constant."""
    haystack = (post["title"] + " " + post.get("selftext", "")).lower()
    matches: list[str] = []
    total = 0
    for kw, weight in keywords.items():
        if kw.lower() in haystack:
            matches.append(kw)
            total += weight
    if matches:
        if post.get("num_comments", 0) >= 3:
            total += 2
        if post.get("score", 0) >= 5:
            total += 1
    if total < min_score:
        return 0, []
    return total, matches


def scan_for_project(
    subreddits: Iterable[str],
    keywords: dict[str, int],
    max_age_hours: float = MAX_AGE_HOURS,
    project_id: int | None = None,
    shuffle: bool = True,
    use_cursor: bool = True,
    warmup: bool = False,
    ignore_rate_limit: bool = False,
) -> list[dict]:
    """Fetch + score + filter posts for one project's config.

    Returns a list of normalized posts with these extra keys:
      _score, _matches, _age_hours
    Posts older than max_age_hours or with score 0 are dropped.

    If project_id is given, the OAuth token is read from the project's
    per-project secrets (DB). Otherwise the global env-var config is
    used (CLI fallback).

    Rate-limit aware: we watch the global rate-limit state and stop
    early when remaining budget drops below threshold. We also
    shuffle the sub order so an early-stop still hits a variety of
    subs rather than all small ones first.

    If use_cursor=True (default), post_ids that are already in
    scan_results are filtered out before scoring. This is the
    "we don't find them again" dedup. Reddit's JSON endpoint
    doesn't honor `?after=` since 2026, so we can't rely on the
    API cursor — we maintain the dedup at the DB level instead.

    The `scanned_subs` table also tracks the last_seen_id per sub
    purely for the UI diagnostics (so the user can see when each
    sub was last scanned).
    """
    cookie = get_cookie_header(project_id)
    # Lazy import: the scanner module is loaded by the server and
    # the cron; both have db.py available. We import here so the
    # CLI (reddit_monitor.py --scan) can use scan_from_targets_file
    # without pulling in db at import time.
    import db as _db
    sub_list = [s.strip().lstrip("r/") for s in subreddits if s.strip()]
    if shuffle:
        import random
        random.shuffle(sub_list)
    out: list[dict] = []
    rate_limit = reddit_monitor._rate_limit
    # Dedup: skip posts we've already processed.
    #
    # Reddit's JSON endpoint doesn't honor `?after=` cursors in 2026,
    # so we dedupe at the DB level. By default we look at ALL
    # projects' scan_results — if any project has handled a post,
    # we don't re-suggest it. A single Reddit account replying to
    # the same thread twice across two projects is the obvious
    # thing to avoid.
    #
    # Pass use_cursor=False to fully bypass dedup (e.g. "force
    # refresh" — show me everything again).
    seen_ids: set[str] = set()
    if use_cursor:
        try:
            with _db.get_conn() as conn:
                # Cross-project dedup: the same post_id is the same
                # Reddit thread. Pull from BOTH scan_results AND
                # posted_log so the dedup is robust even if a
                # scan_results row is deleted manually.
                #   SELECT 1: scan_results (covers dismissed + posted + pending)
                for r in conn.execute(
                    "SELECT DISTINCT post_id FROM scan_results"
                ):
                    if r["post_id"]:
                        seen_ids.add(r["post_id"])
                #   SELECT 2: posted_log.post_id (the cached column)
                # — robust to scan_results being deleted, since the
                # post_id is stored on the log row itself.
                for r in conn.execute(
                    "SELECT post_id FROM posted_log WHERE post_id != ''"
                ):
                    if r["post_id"]:
                        seen_ids.add(r["post_id"])
        except Exception:
            seen_ids = set()
    # Budget per scan: we trust Reddit's authoritative remaining count
    # on each successful response. After each fetch, refresh from
    # the rate-limit state and bail when remaining drops below 10.
    # If we have no data yet, give the scan a 60-request budget to
    # make sure we don't blow up the very first run; the state will
    # be updated on the first successful fetch.
    if rate_limit.remaining is None:
        budget = 60
    else:
        budget = max(0, int(rate_limit.remaining) - 10)
    for sub in sub_list:
        # Re-check the rate-limit state after each request — Reddit
        # tells us when we're close to the wall. Skip the bail-out
        # if the user has explicitly opted to ignore the limit.
        current = rate_limit.remaining
        if not ignore_rate_limit and current is not None and current <= 10:
            print(f"  scan: budget exhausted (remaining={current}), stopping at {len(out)} matches", file=__import__("sys").stderr)
            break
        posts = reddit_monitor.fetch_with_pacing(sub, cookie)
        # Track this fetch so the UI can show 'last scanned' per sub.
        # Reddit's `?after=` cursor is ignored on the JSON endpoint
        # in 2026 (same posts come back regardless), so we dedupe
        # at the application level via seen_ids instead.
        if use_cursor and posts:
            try:
                max_id = max((p.get("id") or "").strip() for p in posts if p.get("id"))
                if max_id:
                    _db.record_scanned_sub(sub, max_id, len(posts))
            except Exception:
                pass
        budget -= 1
        for p in posts:
            # Skip posts we've already seen in this project.
            if use_cursor and p.get("id") in seen_ids:
                continue
            # Use warmup keywords when scanning warmup subs; the
            # project-specific keywords are too narrow for general
            # Q&A posts. Warmup requires a higher match score
            # so we don't score on incidental common words.
            kw = WARMUP_KEYWORDS if warmup else keywords
            # Higher threshold for warmup so we get 3-5 high-quality
            # matches per run, not 50+ on broad keywords.
            # min_score=4 yields the right balance: ~3-5 high-quality
            # matches per warmup scan, with concise 50-word drafts.
            # Higher thresholds filter out useful posts; lower yields
            # too much noise.
            min_score = 4 if warmup else 0
            s, matches = score_post_with_keywords(p, kw, warmup=warmup, min_score=min_score)
            if s <= 0:
                continue
            age = age_hours(p)
            if age > max_age_hours:
                continue
            p["_score"] = s
            p["_matches"] = matches
            p["_age_hours"] = age
            out.append(p)
            if p.get("id"):
                seen_ids.add(p["id"])
    out.sort(key=lambda x: (x["_score"], -x["_age_hours"]), reverse=True)
    return out


def get_scan_diagnostics() -> dict:
    """Return the current rate-limit state for the API to surface."""
    return reddit_monitor._rate_limit.snapshot()


def scan_from_targets_file(
    keywords: dict[str, int],
    targets_path: str = "targets.txt",
    long_tail_sample: int = 25,
    include_warmup: bool = False,
    max_age_hours: float = MAX_AGE_HOURS,
    seed: int | None = None,
) -> list[dict]:
    """CLI/cron entry point. Reads targets.txt, builds the scan
    subs, and runs scan_for_project. Useful for a cron that runs
    every 6h on a different seed (date-based).

    include_warmup=True adds the warmup subs to the scan. The
    warmup subs are easy-to-post places — use this for "account
    warmup" runs that build karma before posting to higher-value
    subs.
    """
    core, long_tail, warmup = parse_targets_file(targets_path)
    subs = build_scan_subs(
        core, long_tail, warmup,
        long_tail_sample=long_tail_sample,
        include_warmup=include_warmup,
        seed=seed,
    )
    return scan_for_project(subs, keywords, max_age_hours=max_age_hours)
