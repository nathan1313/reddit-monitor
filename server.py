"""
FastAPI server for the reddit-monitor web app.

Run:
    .venv/bin/python server.py          # http://localhost:8420

Endpoints:
  GET    /                          static UI
  GET    /api/health                liveness
  GET    /api/projects              list projects (with pending_count)
  POST   /api/projects              create
  GET    /api/projects/{id}         detail (subreddits, keywords, persona)
  PATCH  /api/projects/{id}         update
  DELETE /api/projects/{id}         delete
  POST   /api/projects/{id}/subs    set subreddit list
  POST   /api/projects/{id}/keywords  set keyword list
  POST   /api/projects/{id}/scan    run scan now, return matches w/ drafts
  POST   /api/drafts/{result_id}/regenerate  new draft for existing result
  GET    /api/feed                  list pending drafts across all projects
  POST   /api/posted                mark scan_result as posted
  POST   /api/dismiss               dismiss scan_result (won't reappear)

Static UI served from ./static/ at GET /.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _load_dotenv() -> None:
    """Load a local .env file next to server.py if present so LLM and
    Reddit credentials are available without requiring the operator to
    manually `source` it before running the server.

    Only sets variables that are not already in os.environ so explicit
    shell / cron environment variables always win.
    """
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv()

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db
import llm
import time
from scanner import (
    scan_for_project,
    get_scan_diagnostics,
    parse_targets_file,
    build_scan_subs,
)


STATIC_DIR = Path(__file__).parent / "static"


app = FastAPI(title="reddit-monitor", version="0.1.0")


# ─── Pydantic request models ───────────────────────────────────────────


class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    persona: str = ""
    voice_notes: str = ""
    product_url: str = ""
    mode: str = "credibility"


class ProjectUpdate(BaseModel):
    name: str | None = None
    persona: str | None = None
    voice_notes: str | None = None
    product_url: str | None = None
    mode: str | None = None


class SubscriptionsUpdate(BaseModel):
    subreddits: list[str]


class KeywordsUpdate(BaseModel):
    keywords: list[dict[str, Any]]  # [{"keyword": "...", "weight": 10}]


class SecretsUpdate(BaseModel):
    # Accept any subset of the supported keys. Empty string is a valid
    # update (caller can clear an existing value by sending ""). Server-side
    # helper ignores unknown keys.
    REDDIT_CLIENT_ID: str = ""
    REDDIT_CLIENT_SECRET: str = ""
    REDDIT_REFRESH_TOKEN: str = ""
    REDDIT_USER_AGENT: str = ""
    # Cookie auth path: the literal Cookie header value to send with
    # each Reddit request. Either paste the whole `Cookie:` header
    # from dev tools, or just the `key=value; key=value` pairs. The
    # scanner passes this verbatim.
    REDDIT_COOKIE: str = ""


class PostedRequest(BaseModel):
    scan_result_id: int
    notes: str = ""


class DismissRequest(BaseModel):
    scan_result_id: int


# ─── Routes ─────────────────────────────────────────────────────────────


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "llm_provider": os.environ.get("LLM_PROVIDER", "stub"),
        "rate_limit": get_scan_diagnostics(),
    }


@app.get("/api/scan-subs")
def get_scan_subs() -> dict:
    """Return the parsed core + long-tail + warmup sub lists. The
    UI can show what's queued per tier."""
    core, long_tail, warmup = parse_targets_file()
    return {
        "core": core,
        "long_tail": long_tail,
        "warmup": warmup,
        "core_count": len(core),
        "long_tail_count": len(long_tail),
        "warmup_count": len(warmup),
    }


@app.post("/api/projects/{project_id}/warmup-scan")
def warmup_scan(project_id: int, ignore_rate_limit: bool = False) -> dict:
    """Run a scan that includes the warmup tier. The draft feed
    shows suggested replies to low-barrier subs — meant for
    manual review to build karma and credibility on a new
    Reddit account. Pass ignore_rate_limit=True to skip the
    rate-limit bail-out."""
    proj = db.get_project(project_id)
    if not proj:
        raise HTTPException(404, "project not found")
    if not proj["keywords"]:
        raise HTTPException(400, "project has no keywords configured")
    kw_map = {k["keyword"]: k["weight"] for k in proj["keywords"]}
    core, long_tail, warmup = parse_targets_file()
    subs = build_scan_subs(
        core, long_tail, warmup,
        include_warmup=True,
        seed=int(time.time()) // 3600,  # vary by hour
    )
    matches = scan_for_project(
        subs, kw_map,
        project_id=project_id, warmup=True,
        ignore_rate_limit=ignore_rate_limit,
    )
    new_results = 0
    for post in matches:
        rid = db.upsert_scan_result(
            project_id=project_id,
            post_id=post["id"],
            subreddit=post["subreddit"],
            title=post["title"],
            url=post["url"],
            snippet=(post.get("selftext") or ""),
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
        body, model = llm.generate_draft(
            post,
            proj["persona"],
            proj["voice_notes"],
            proj["product_url"],
            proj.get("mode", "credibility"),
            warmup=True,
        )
        db.upsert_draft(rid, body, model)
    feed = db.list_pending_feed(project_id=project_id)
    return {
        "scanned": len(matches),
        "new_results": new_results,
        "feed": feed,
        "warmup_subs_queued": len(warmup),
        "diagnostics": get_scan_diagnostics(),
    }


@app.get("/api/cursors")
def get_cursors() -> dict:
    """Return the per-subreddit 'since last seen' cursors. The UI
    uses this to show when each sub was last scanned and how many
    posts we've seen on it. Users can also clear a cursor to
    force a fresh scan if they think it's stuck."""
    return {"cursors": db.get_subs_cursor_summary()}


@app.post("/api/cursors/{subreddit}/reset")
def reset_cursor(subreddit: str) -> dict:
    """Clear the cursor for a single sub so the next scan fetches
    fresh posts. Useful when the cursor advances past a real
    match (e.g. if Reddit's id sort goes sideways)."""
    db.reset_sub_cursor(subreddit)
    return {"reset": subreddit}


@app.get("/api/projects")
def list_projects() -> list[dict]:
    return db.list_projects()


@app.post("/api/projects", status_code=201)
def create_project(body: ProjectCreate) -> dict:
    if body.mode not in ("credibility", "advertise"):
        raise HTTPException(400, "mode must be 'credibility' or 'advertise'")
    try:
        pid = db.create_project(
            body.name, body.persona, body.voice_notes, body.product_url, body.mode
        )
    except Exception as e:
        raise HTTPException(409, f"could not create: {e}")
    return db.get_project(pid) or {"id": pid}


@app.get("/api/projects/{project_id}")
def get_project(project_id: int) -> dict:
    proj = db.get_project(project_id)
    if not proj:
        raise HTTPException(404, "project not found")
    return proj


@app.patch("/api/projects/{project_id}")
def update_project(project_id: int, body: ProjectUpdate) -> dict:
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(400, "no fields to update")
    if "mode" in fields and fields["mode"] not in ("credibility", "advertise"):
        raise HTTPException(400, "mode must be 'credibility' or 'advertise'")
    ok = db.update_project(project_id, **fields)
    if not ok:
        raise HTTPException(404, "project not found")
    return db.get_project(project_id) or {}


@app.delete("/api/projects/{project_id}", status_code=204)
def delete_project(project_id: int) -> None:
    ok = db.delete_project(project_id)
    if not ok:
        raise HTTPException(404, "project not found")


@app.post("/api/projects/{project_id}/subs")
def set_subs(project_id: int, body: SubscriptionsUpdate) -> dict:
    proj = db.get_project(project_id)
    if not proj:
        raise HTTPException(404, "project not found")
    db.set_project_subs(project_id, body.subreddits)
    return {"subreddits": body.subreddits}


@app.post("/api/projects/{project_id}/keywords")
def set_keywords(project_id: int, body: KeywordsUpdate) -> dict:
    proj = db.get_project(project_id)
    if not proj:
        raise HTTPException(404, "project not found")
    pairs = []
    for k in body.keywords:
        kw = str(k.get("keyword", "")).strip()
        wt = int(k.get("weight", 5))
        if kw:
            pairs.append((kw, max(1, min(20, wt))))
    db.set_project_keywords(project_id, pairs)
    return {"keywords": [{"keyword": k, "weight": w} for k, w in pairs]}


@app.get("/api/projects/{project_id}/secrets")
def get_secrets(project_id: int) -> dict:
    """Return which secret keys are configured for this project.

    Returns booleans only — never the secret values. The UI uses this
    to show "configured" / "not configured" badges next to each field.
    """
    proj = db.get_project(project_id)
    if not proj:
        raise HTTPException(404, "project not found")
    return {"secrets": db.get_project_secrets_status(project_id)}


@app.put("/api/projects/{project_id}/secrets")
def put_secrets(project_id: int, body: SecretsUpdate) -> dict:
    """Upsert the project's Reddit API credentials. Empty strings clear
    the existing value. The response is the new status (booleans only).

    To get a refresh token, run auth_setup.py once; paste the resulting
    CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, USER_AGENT into this form.
    """
    proj = db.get_project(project_id)
    if not proj:
        raise HTTPException(404, "project not found")
    payload = {
        "REDDIT_CLIENT_ID": body.REDDIT_CLIENT_ID,
        "REDDIT_CLIENT_SECRET": body.REDDIT_CLIENT_SECRET,
        "REDDIT_REFRESH_TOKEN": body.REDDIT_REFRESH_TOKEN,
        "REDDIT_USER_AGENT": body.REDDIT_USER_AGENT,
        "REDDIT_COOKIE": body.REDDIT_COOKIE,
    }
    # Only persist non-empty values. Empty strings = clear the key.
    db.set_project_secrets(project_id, payload)
    return {"secrets": db.get_project_secrets_status(project_id)}


@app.post("/api/projects/{project_id}/scan")
def scan_project(project_id: int, ignore_rate_limit: bool = False) -> dict:
    """Run a scan, persist results, generate drafts. Returns the
    feed (pending drafts) for this project."""
    proj = db.get_project(project_id)
    if not proj:
        raise HTTPException(404, "project not found")
    if not proj["subreddits"]:
        raise HTTPException(400, "project has no subreddits configured")
    if not proj["keywords"]:
        raise HTTPException(400, "project has no keywords configured")
    kw_map = {k["keyword"]: k["weight"] for k in proj["keywords"]}
    # When ignore_rate_limit=True, skip the rate-limit bail-out
    # in scan_for_project. The scanner still issues HTTP requests
    # and may get 429s, but it won't bail early. Useful for
    # development/testing or when you've decided to accept the
    # risk of a temporary ban to get fresh drafts.
    matches = scan_for_project(
        proj["subreddits"], kw_map,
        project_id=project_id,
        ignore_rate_limit=ignore_rate_limit,
    )
    if not matches:
        return {"scanned": 0, "new_results": 0, "feed": []}
    new_results = 0
    for post in matches:
        rid = db.upsert_scan_result(
            project_id=project_id,
            post_id=post["id"],
            subreddit=post["subreddit"],
            title=post["title"],
            url=post["url"],
            # Store the full selftext. The 500-char cap was limiting
            # the LLM's context — it would draft generic replies
            # because it couldn't see the post's full situation. We
            # truncate only at the LLM-prompt layer if needed.
            snippet=(post.get("selftext") or ""),
            score=post["_score"],
            num_comments=post.get("num_comments", 0),
            upvotes=post.get("score", 0),
            age_hours=post["_age_hours"],
            matched=post["_matches"],
        )
        if rid is None:
            continue
        new_results += 1
        # Skip draft generation if one already exists for this result.
        if db.get_draft(rid):
            continue
        body, model = llm.generate_draft(
            post,
            proj["persona"],
            proj["voice_notes"],
            proj["product_url"],
            proj.get("mode", "credibility"),
        )
        db.upsert_draft(rid, body, model)
    feed = db.list_pending_feed(project_id=project_id)
    return {
        "scanned": len(matches),
        "new_results": new_results,
        "feed": feed,
        # Rate-limit diagnostics so the UI can show "60 budget
        # exhausted, retry in 6 min" rather than just "0 posts".
        "diagnostics": get_scan_diagnostics(),
    }


@app.post("/api/drafts/{scan_result_id}/regenerate")
def regenerate_draft(scan_result_id: int) -> dict:
    """Regenerate the draft for an existing scan result. If the
    post was sourced from a warmup sub, the regenerate uses the
    concise warmup prompt; otherwise the full draft prompt."""
    _, _, warmup_subs_list = parse_targets_file()
    warmup_subs_set = {s.lower() for s in warmup_subs_list}
    with db.get_conn() as conn:
        row = conn.execute(
            """
            SELECT sr.*, p.persona, p.voice_notes, p.product_url, p.mode
            FROM scan_results sr JOIN projects p ON p.id = sr.project_id
            WHERE sr.id = ?
            """,
            (scan_result_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "scan_result not found")
    d = db.row_to_dict(row)
    if d is None:
        raise HTTPException(404, "scan_result not found")
    post = {
        "id": d["post_id"],
        "subreddit": d["subreddit"],
        "title": d["title"],
        "url": d["url"],
        "selftext": d["snippet"],
        "score": d["upvotes"],
        "num_comments": d["num_comments"],
    }
    # Pass warmup=True if the post came from a warmup sub so the
    # concise prompt + lower max_tokens applies.
    is_warmup = d["subreddit"].lower() in warmup_subs_set
    body, model = llm.generate_draft(
        post,
        d["persona"],
        d["voice_notes"],
        d["product_url"],
        d.get("mode", "credibility"),
        warmup=is_warmup,
    )
    db.upsert_draft(scan_result_id, body, model)
    draft = db.get_draft(scan_result_id)
    return draft or {"body": body, "model": model}


@app.get("/api/feed")
def get_feed(project_id: int | None = None, limit: int = 50) -> list[dict]:
    return db.list_pending_feed(project_id=project_id, limit=limit)


@app.post("/api/posted")
def mark_posted(body: PostedRequest) -> dict:
    ok = db.mark_posted(body.scan_result_id, body.notes)
    if not ok:
        raise HTTPException(409, "already marked posted")
    return {"ok": True, "scan_result_id": body.scan_result_id}


@app.post("/api/dismiss")
def dismiss(body: DismissRequest) -> dict:
    ok = db.dismiss(body.scan_result_id)
    if not ok:
        raise HTTPException(404, "scan_result not found")
    return {"ok": True, "scan_result_id": body.scan_result_id}


# ─── Static UI ──────────────────────────────────────────────────────────


@app.get("/")
def index() -> FileResponse:
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(
            404,
            f"UI not built — expected {idx}. The API still works at /api/*",
        )
    return FileResponse(idx)


# Static asset mount — must be after all @app.get() routes so the
# router prefers specific paths over the mount.
app.mount(
    "/static",
    StaticFiles(directory=str(STATIC_DIR), html=True),
    name="static",
)


@app.on_event("startup")
def _on_startup() -> None:
    db.init_db()
    print("reddit-monitor started — http://localhost:8420", flush=True)


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8420"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
