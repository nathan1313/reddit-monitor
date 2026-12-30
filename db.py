"""
Schema and DB helpers for the reddit-monitor web app.

Tables:
  projects       — top-level Reddit strategy for one product
  scan_results   — threads found across scans (deduped by post_id)
  drafts         — LLM-generated reply text per scan_result
  posted_log     — what the user actually posted (for analytics + dedupe)

Single SQLite file at ~/.reddit-monitor/app.db (override with REDDIT_MONITOR_DB).
"""
from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB_DIR = Path(os.environ.get("REDDIT_MONITOR_DATA_DIR", str(Path.home() / ".reddit-monitor")))
DB_PATH = Path(os.environ.get("REDDIT_MONITOR_DB", str(DB_DIR / "app.db")))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    persona TEXT NOT NULL DEFAULT '',
    voice_notes TEXT NOT NULL DEFAULT '',
    product_url TEXT NOT NULL DEFAULT '',
    -- Posting mode:
    --   'credibility' (default) — never mention the product URL.
    --   'advertise'   — ~20% of drafts include the product URL.
    -- Even in advertise mode we keep the product mention rare to avoid
    -- getting flagged as spam by sub moderators. The 20% rate is
    -- enforced at draft-generation time (see llm.py).
    mode TEXT NOT NULL DEFAULT 'credibility',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS project_subs (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    subreddit TEXT NOT NULL,
    PRIMARY KEY (project_id, subreddit)
);

CREATE TABLE IF NOT EXISTS project_keywords (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    keyword TEXT NOT NULL,
    weight INTEGER NOT NULL DEFAULT 5,
    UNIQUE (project_id, keyword)
);

CREATE TABLE IF NOT EXISTS scan_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    post_id TEXT NOT NULL,
    subreddit TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    snippet TEXT NOT NULL DEFAULT '',
    score INTEGER NOT NULL DEFAULT 0,
    num_comments INTEGER NOT NULL DEFAULT 0,
    upvotes INTEGER NOT NULL DEFAULT 0,
    age_hours REAL NOT NULL DEFAULT 0,
    matched_keywords TEXT NOT NULL DEFAULT '',
    found_at REAL NOT NULL,
    dismissed INTEGER NOT NULL DEFAULT 0,
    UNIQUE (project_id, post_id)
);

CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_result_id INTEGER NOT NULL REFERENCES scan_results(id) ON DELETE CASCADE,
    body TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    regenerated_count INTEGER NOT NULL DEFAULT 0,
    generated_at REAL NOT NULL,
    UNIQUE (scan_result_id)
);

CREATE TABLE IF NOT EXISTS posted_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_result_id INTEGER NOT NULL REFERENCES scan_results(id) ON DELETE CASCADE,
    posted_at REAL NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    UNIQUE (scan_result_id)
);

CREATE TABLE IF NOT EXISTS project_secrets (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (project_id, key)
);
CREATE INDEX IF NOT EXISTS idx_scan_project_score
    ON scan_results (project_id, score DESC, found_at DESC);
CREATE INDEX IF NOT EXISTS idx_scan_pending
    ON scan_results (project_id, dismissed)
    WHERE dismissed = 0;

-- Per-subreddit "since last seen" cursor. Reddit's new.json endpoint
-- supports `?after=<id>` to fetch only posts newer than the given ID.
-- We update last_seen_id after each successful fetch so the next scan
-- only retrieves new posts — no re-scanning the same hits.
CREATE TABLE IF NOT EXISTS scanned_subs (
    subreddit TEXT PRIMARY KEY,
    last_seen_id TEXT NOT NULL DEFAULT '',
    last_scanned_at REAL NOT NULL,
    posts_seen_total INTEGER NOT NULL DEFAULT 0
);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_conn():
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Schema bootstrap + idempotent migrations.

    CREATE TABLE IF NOT EXISTS only handles new tables, not new columns
    on existing ones. For each migration we add a try/except pattern
    that no-ops if the column already exists.
    """
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        # Migrations live here. Each block is idempotent: introspection
        # checks for the column before adding it, so re-running is safe.
        # Add `mode` to projects.
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(projects)").fetchall()
        }
        if "mode" not in cols:
            conn.execute(
                "ALTER TABLE projects ADD COLUMN mode TEXT NOT NULL DEFAULT 'credibility'"
            )
        # Add `post_id` to posted_log. Required for the dedup to work
        # even when the parent scan_results row is deleted.
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(posted_log)").fetchall()
        }
        if "post_id" not in cols:
            conn.execute(
                "ALTER TABLE posted_log ADD COLUMN post_id TEXT NOT NULL DEFAULT ''"
            )
        conn.commit()


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


# ─── Project CRUD ──────────────────────────────────────────────────────


def list_projects() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT p.*,
                (SELECT COUNT(*) FROM scan_results sr
                 WHERE sr.project_id = p.id AND sr.dismissed = 0
                 AND NOT EXISTS (SELECT 1 FROM posted_log pl
                                 WHERE pl.scan_result_id = sr.id)
                ) AS pending_count
            FROM projects p
            ORDER BY p.created_at DESC
            """
        ).fetchall()
        out: list[dict] = []
        for r in rows:
            d = row_to_dict(r)
            if d is not None:
                out.append(d)
        return out


def get_project(project_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if not row:
            return None
        proj = row_to_dict(row)
        if proj is None:
            return None
        proj["subreddits"] = [
            r["subreddit"]
            for r in conn.execute(
                "SELECT subreddit FROM project_subs WHERE project_id = ? ORDER BY subreddit",
                (project_id,),
            ).fetchall()
        ]
        proj["keywords"] = []
        for r in conn.execute(
            "SELECT keyword, weight FROM project_keywords WHERE project_id = ? ORDER BY weight DESC, keyword",
            (project_id,),
        ).fetchall():
            proj["keywords"].append({"keyword": r["keyword"], "weight": r["weight"]})
        return proj


def create_project(
    name: str,
    persona: str = "",
    voice_notes: str = "",
    product_url: str = "",
    mode: str = "credibility",
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO projects(name, persona, voice_notes, product_url, mode, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (name, persona, voice_notes, product_url, mode, time.time()),
        )
        conn.commit()
        return cur.lastrowid


def update_project(project_id: int, **fields) -> bool:
    allowed = {"name", "persona", "voice_notes", "product_url", "mode"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            vals.append(v)
    if not sets:
        return False
    vals.append(project_id)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", vals
        )
        conn.commit()
        return cur.rowcount > 0


def delete_project(project_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()
        return cur.rowcount > 0


def set_project_subs(project_id: int, subs: list[str]) -> None:
    # Dedupe by the post-normalized form (lowercase, no leading r/).
    # The list seen by the API uses friendly mixed-case like "r/SelfHosted",
    # but the PRIMARY KEY (project_id, subreddit) is case-sensitive, so two
    # entries that normalize to the same value (e.g. "r/DevOps" and
    # "r/devops") would collide and executemany would 500.
    seen: set[str] = set()
    normalized: list[str] = []
    for s in subs:
        n = s.strip().lower().lstrip("r/")
        if n and n not in seen:
            seen.add(n)
            normalized.append(n)
    with get_conn() as conn:
        conn.execute("DELETE FROM project_subs WHERE project_id = ?", (project_id,))
        conn.executemany(
            "INSERT INTO project_subs(project_id, subreddit) VALUES (?, ?)",
            [(project_id, n) for n in normalized],
        )
        conn.commit()


def set_project_keywords(
    project_id: int, keywords: list[tuple[str, int]]
) -> None:
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM project_keywords WHERE project_id = ?", (project_id,)
        )
        conn.executemany(
            "INSERT INTO project_keywords(project_id, keyword, weight) VALUES (?, ?, ?)",
            [
                (project_id, k.strip().lower(), w)
                for k, w in keywords
                if k.strip()
            ],
        )
        conn.commit()


# ─── Project secrets (per-project credentials) ─────────────────────────
# Why a separate table instead of columns on `projects`:
#   - Credentials never go back to the client (we only return a
#     "configured" boolean). A separate table makes that explicit —
#     the project endpoint's SELECT * won't accidentally leak them.
#   - Different projects may use different OAuth apps in the future.
#   - Easier to audit (one row per key = you can diff "when did this
#     change" without copying the whole project row).
#
# Keys we support: REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET,
# REDDIT_REFRESH_TOKEN, REDDIT_USER_AGENT. Unknown keys are ignored.


PROJECT_SECRET_KEYS = (
    "REDDIT_CLIENT_ID",
    "REDDIT_CLIENT_SECRET",
    "REDDIT_REFRESH_TOKEN",
    "REDDIT_USER_AGENT",
    "REDDIT_COOKIE",
)


def get_project_secrets(project_id: int) -> dict[str, str]:
    """Return the project's stored secrets as a {key: value} dict.
    Only includes rows that have a non-empty value. Keys with empty
    values are omitted so callers can fall back to env vars."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT key, value FROM project_secrets WHERE project_id = ? AND value != ''",
            (project_id,),
        ).fetchall()
    return {r["key"]: r["value"] for r in rows}


def get_project_secrets_status(project_id: int) -> dict[str, bool]:
    """Return a {key: bool} map indicating which project secrets are
    configured. Safe to return to the client — no secret values."""
    out = {k: False for k in PROJECT_SECRET_KEYS}
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT key FROM project_secrets WHERE project_id = ? AND value != ''",
            (project_id,),
        ).fetchall()
    for r in rows:
        if r["key"] in out:
            out[r["key"]] = True
    return out


def set_project_secrets(project_id: int, secrets: dict[str, str]) -> None:
    """Upsert each provided secret. Empty values are stored as-is
    (the caller can clear a key by passing an empty string). Unknown
    keys are silently ignored."""
    import time as _t
    ts = _t.time()
    with get_conn() as conn:
        for key, value in secrets.items():
            if key not in PROJECT_SECRET_KEYS:
                continue
            conn.execute(
                "INSERT INTO project_secrets(project_id, key, value, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(project_id, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (project_id, key, value, ts),
            )
        conn.commit()


def clear_project_secret(project_id: int, key: str) -> None:
    """Remove a single secret. Used when the user clears a field."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM project_secrets WHERE project_id = ? AND key = ?",
            (project_id, key),
        )
        conn.commit()


# ─── Scan results + drafts ─────────────────────────────────────────────


def upsert_scan_result(
    project_id: int,
    post_id: str,
    subreddit: str,
    title: str,
    url: str,
    snippet: str,
    score: int,
    num_comments: int,
    upvotes: int,
    age_hours: float,
    matched: list[str],
) -> int | None:
    """Insert a new scan result, or update score/snippet on the existing one.
    Returns the row id, or None if it was already dismissed."""
    matched_str = ",".join(matched)
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id, dismissed FROM scan_results WHERE project_id = ? AND post_id = ?",
            (project_id, post_id),
        ).fetchone()
        if existing and existing["dismissed"]:
            return None
        if existing:
            conn.execute(
                """
                UPDATE scan_results
                SET score = ?, snippet = ?, num_comments = ?, upvotes = ?,
                    age_hours = ?, matched_keywords = ?, found_at = ?
                WHERE id = ?
                """,
                (
                    score,
                    snippet,
                    num_comments,
                    upvotes,
                    age_hours,
                    matched_str,
                    time.time(),
                    existing["id"],
                ),
            )
            conn.commit()
            return int(existing["id"])
        cur = conn.execute(
            """
            INSERT INTO scan_results(
                project_id, post_id, subreddit, title, url, snippet,
                score, num_comments, upvotes, age_hours, matched_keywords, found_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                post_id,
                subreddit,
                title,
                url,
                snippet,
                score,
                num_comments,
                upvotes,
                age_hours,
                matched_str,
                time.time(),
            ),
        )
        conn.commit()
        last = cur.lastrowid
        return int(last) if last is not None else None


# ─── Scanned-subs counter (per-subreddit "since last seen") ───────
#
# Each successful fetch updates the cursor. The next scan reads this
# to skip posts we've already processed. Without this, every scan
# walks the same 25-post list and finds the same matches.


def get_last_seen_id(subreddit: str) -> str:
    """Return the highest post id last seen for this sub, or '' if
    we have no record yet (in which case the fetch returns the
    default fresh-window list)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT last_seen_id FROM scanned_subs WHERE subreddit = ?",
            (subreddit,),
        ).fetchone()
    return row["last_seen_id"] if row else ""


def record_scanned_sub(subreddit: str, last_seen_id: str, posts_seen: int) -> None:
    """Update the per-sub cursor. Called after each successful fetch.
    last_seen_id is the highest post id seen in this scan (we use
    the 'id' field which is Reddit's base-36 chronological sort).
    """
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO scanned_subs(subreddit, last_seen_id, last_scanned_at, posts_seen_total)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(subreddit) DO UPDATE SET
                last_seen_id = excluded.last_seen_id,
                last_scanned_at = excluded.last_scanned_at,
                posts_seen_total = posts_seen_total + excluded.posts_seen_total
            """,
            (subreddit, last_seen_id, time.time(), max(0, posts_seen)),
        )
        conn.commit()


def get_subs_cursor_summary() -> list[dict]:
    """Return all sub cursors for the diagnostics UI."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT subreddit, last_seen_id, last_scanned_at, posts_seen_total "
            "FROM scanned_subs ORDER BY subreddit"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("last_scanned_at"):
            from datetime import datetime, timezone
            d["last_scanned_at_iso"] = datetime.fromtimestamp(
                d["last_scanned_at"], tz=timezone.utc
            ).isoformat()
        out.append(d)
    return out


def reset_sub_cursor(subreddit: str) -> None:
    """Clear the cursor for a sub so the next scan starts fresh.
    Useful if the user thinks the scanner is 'stuck' on old posts."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM scanned_subs WHERE subreddit = ?",
            (subreddit,),
        )
        conn.commit()


def list_pending_feed(project_id: int | None = None, limit: int = 50) -> list[dict]:
    """Threads with drafts that haven't been posted or dismissed.
    Newest + highest score first."""
    sql = """
        SELECT sr.*, p.name AS project_name, d.body AS draft_body,
               d.id AS draft_id, d.model AS draft_model,
               (sr.id IN (SELECT scan_result_id FROM posted_log)) AS already_posted
        FROM scan_results sr
        JOIN projects p ON p.id = sr.project_id
        LEFT JOIN drafts d ON d.scan_result_id = sr.id
        WHERE sr.dismissed = 0
          AND NOT EXISTS (SELECT 1 FROM posted_log pl WHERE pl.scan_result_id = sr.id)
    """
    args: list = []
    if project_id is not None:
        sql += " AND sr.project_id = ?"
        args.append(project_id)
    sql += " ORDER BY sr.score DESC, sr.found_at DESC LIMIT ?"
    args.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
        out: list[dict] = []
        for r in rows:
            d = row_to_dict(r)
            if d is not None:
                out.append(d)
        return out


def get_draft(scan_result_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM drafts WHERE scan_result_id = ?", (scan_result_id,)
        ).fetchone()
        return row_to_dict(row)


def upsert_draft(scan_result_id: int, body: str, model: str = "") -> int:
    """Insert or replace the draft for this scan result."""
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id, regenerated_count FROM drafts WHERE scan_result_id = ?",
            (scan_result_id,),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE drafts
                SET body = ?, model = ?, regenerated_count = regenerated_count + 1,
                    generated_at = ?
                WHERE id = ?
                """,
                (body, model, time.time(), existing["id"]),
            )
            conn.commit()
            return int(existing["id"])
        cur = conn.execute(
            """
            INSERT INTO drafts(scan_result_id, body, model, regenerated_count, generated_at)
            VALUES (?, ?, ?, 0, ?)
            """,
            (scan_result_id, body, model, time.time()),
        )
        conn.commit()
        last = cur.lastrowid
        return int(last) if last is not None else 0


def mark_posted(scan_result_id: int, notes: str = "") -> bool:
    with get_conn() as conn:
        # Look up the post_id so we can persist it alongside the
        # scan_result_id. This makes the dedup robust even if the
        # parent scan_results row is deleted manually.
        row = conn.execute(
            "SELECT post_id FROM scan_results WHERE id = ?",
            (scan_result_id,),
        ).fetchone()
        post_id = row["post_id"] if row else ""
        try:
            conn.execute(
                "INSERT INTO posted_log(scan_result_id, post_id, posted_at, notes) VALUES (?, ?, ?, ?)",
                (scan_result_id, post_id, time.time(), notes),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False


def dismiss(scan_result_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE scan_results SET dismissed = 1 WHERE id = ?",
            (scan_result_id,),
        )
        conn.commit()
        return cur.rowcount > 0
