#!/usr/bin/env python3
"""
Cron entry point for the reddit-monitor scan.

Runs every 6 hours via crontab. Reads the targets.txt file for the
core + long-tail sub lists, picks a fresh sample of the long tail
(seeded by the date so each run covers different subs), and runs
scan_for_project. New matches are persisted via db.py.

Logs go to /var/log/reddit-monitor-cron.log (or stdout if you run
it interactively). The script is idempotent — re-running on the
same day will skip posts that are already in scan_results.

Usage:
    .venv/bin/python scan_cron.py

Cron entry:
    0 */6 * * * /path/to/reddit-monitor/.venv/bin/python \
        /path/to/reddit-monitor/scan_cron.py \
        >> /var/log/reddit-monitor-cron.log 2>&1
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

# Make sibling modules importable
sys.path.insert(0, str(Path(__file__).parent))

import db
import scanner

# Config
TARGETS_FILE = str(Path(__file__).parent / "targets.txt")
LONG_TAIL_SAMPLE = 25  # combined with core subs per scan
PROJECT_ID = 1  # default project ID (override with --project-id)
POSTS_PER_SUB = 25  # /r/<sub>/new.json?limit=


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Run scan but don't persist drafts")
    parser.add_argument("--project-id", type=int, default=PROJECT_ID)
    parser.add_argument("--long-tail-sample", type=int, default=LONG_TAIL_SAMPLE)
    parser.add_argument(
        "--no-warmup",
        action="store_true",
        help="Skip the warmup tier even on regular scans. Useful for testing or for the user who has enough karma already.",
    )
    args = parser.parse_args()

    # Use the date as the seed so each cron cycle covers different
    # subs. The day-of-year rotation means we cycle through the full
    # long tail in ~4 days at 6h cadence.
    day_of_year = datetime.now().timetuple().tm_yday
    hour_slot = datetime.now().hour // 6
    seed = day_of_year * 4 + hour_slot

    print(f"[{datetime.now().isoformat()}] starting scan (seed={seed})")

    # Pull the project's keywords from the DB
    proj = db.get_project(args.project_id)
    if not proj:
        print(f"  project {args.project_id} not found", file=sys.stderr)
        return 1
    keywords = {k["keyword"]: k["weight"] for k in proj["keywords"]}
    persona = proj["persona"]
    voice_notes = proj["voice_notes"]
    product_url = proj["product_url"]
    mode = proj.get("mode", "credibility")

    # Build the subs list
    core, long_tail, warmup = scanner.parse_targets_file(TARGETS_FILE)
    # Build the main scan subs list (core + sampled long tail)
    target_subs = scanner.build_scan_subs(
        core,
        long_tail,
        long_tail_sample=args.long_tail_sample,
        seed=seed,
    )
    # Run the main scan first
    print(
        f"  Main scan: {len(target_subs)} subs "
        f"(core={len(core)}, long_tail_sample={min(len(long_tail), args.long_tail_sample)})"
    )
    matches = scanner.scan_for_project(target_subs, keywords, project_id=args.project_id)
    print(f"  Main matches: {len(matches)}")

    if args.dry_run:
        # Run the warmup scan in dry-run too so the user sees
        # both phases. Persist=False in dry-run, no DB writes.
        if not args.no_warmup and warmup:
            print(f"  Warmup scan: {len(warmup)} subs")
            warmup_matches = scanner.scan_for_project(
                warmup, keywords, project_id=args.project_id, warmup=True,
            )
            print(f"  Warmup matches: {len(warmup_matches)}")
            for m in warmup_matches[:5]:
                print(f"    - r/{m['subreddit']}: {m['title'][:60]!r} score={m['_score']}")
        for m in matches[:5]:
            print(f"    - r/{m['subreddit']}: {m['title'][:60]!r} score={m['_score']}")
        return 0

    # Persist + generate drafts
    # Warmup scan: separate from the main scan because the
    # WARMUP_KEYWORDS (broader, persona-friendly) are different
    # from the project-specific keywords. The warmup tier only
    # matches if --no-warmup wasn't passed.
    if not args.no_warmup and warmup:
        print(f"  Warmup scan: {len(warmup)} subs")
        warmup_matches = scanner.scan_for_project(
            warmup, keywords, project_id=args.project_id, warmup=True,
        )
        print(f"  Warmup matches: {len(warmup_matches)}")
        matches = matches + warmup_matches

    new_results = 0
    for post in matches:
        rid = db.upsert_scan_result(
            project_id=args.project_id,
            post_id=post["id"],
            subreddit=post["subreddit"],
            title=post["title"],
            url=post["url"],
            snippet=(post.get("selftext") or "")[:500],
            score=post["_score"],
            num_comments=post.get("num_comments", 0),
            upvotes=post.get("score", 0),
            age_hours=post["_age_hours"],
            matched=post["_matches"],
        )
        if rid is None:
            continue
        new_results += 1
        if db.get_draft(rid):
            continue
        from llm import generate_draft
        body, model = generate_draft(
            post, persona, voice_notes, product_url, mode
        )
        db.upsert_draft(rid, body, model)

    # Snapshot rate-limit state for the log
    diag = scanner.get_scan_diagnostics()
    print(f"  new_results: {new_results}")
    print(f"  rate_limit: {diag}")
    print(f"[{datetime.now().isoformat()}] done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
