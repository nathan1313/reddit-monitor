# reddit-monitor

Reddit keyword monitor with a lightweight web UI for community outreach
and developer-tool / SaaS discovery. Scans target subreddits (for example
`r/selfhosted`, `r/devops`, `r/webdev`, `r/SideProject`) for new threads
matching weighted intent keywords, ranks hits by intent and recency,
suppresses duplicates in SQLite, drafts human-sounding replies with an
optional LLM, and lets you review and post manually from a dashboard.

## Quick start

```bash
./run.sh                # creates venv on first run, then starts the web app
open http://localhost:8420

./run.sh verify         # run the end-to-end verification suite
```

## Two modes

- **CLI (`reddit_monitor.py` / `scan_cron.py`)** — one-shot or scheduled
  scans from the terminal. Useful for quick checks or wiring into cron.
- **Web app (`server.py` + `static/index.html`)** — multi-project
  dashboard for configuring subreddits, weighted keywords, persona/voice
  notes, generating reply drafts, and reviewing before posting.

## Project model

A **project** represents one Reddit monitoring strategy for one product
or topic. Each project defines:

- name + optional product URL
- persona (who you are when replying)
- voice notes (how you want to sound)
- posting mode (`credibility` = never mention the product URL;
  `advertise` = include the product URL in ~20% of drafts when relevant)
- subreddits to monitor
- keywords with intent weights (`1`–`20`)

Each scan populates a **pending feed** of matched threads with generated
drafts, ranked by score and recency. You review, edit in place, and
click **Copy & open Reddit** — the draft is copied to your clipboard and
the thread opens in a new tab. Paste, review, post on Reddit, then click
**Mark posted** so the thread never reappears.

## Setup

### 1. Configure Reddit access

You can configure credentials globally in `.env` (copy `.env.example` to
`.env`) or per-project inside the web UI's Edit modal.

**Option A — OAuth "script" app:**

1. Go to <https://www.reddit.com/prefs/apps> while signed in to the
   monitoring account.
2. Click **create another app**.
   - Name: `reddit-monitor`
   - Type: `script`
   - Redirect URI: `http://localhost:8080` (required by the form, unused)
3. Note your `client_id` (under the app name) and `client_secret`.
4. Run the one-time helper to obtain a refresh token:

```bash
export REDDIT_CLIENT_ID="..."
export REDDIT_CLIENT_SECRET="..."
.venv/bin/python auth_setup.py
```

**Option B — Session cookie header:**

If you are reading `/r/<sub>/new.json` via cookie auth, set
`REDDIT_COOKIE` in `.env` or in the project's Edit modal.

### 2. Save to `.env`

```bash
cp .env.example .env
```

Fill in your credentials:

```env
REDDIT_CLIENT_ID=...
REDDIT_CLIENT_SECRET=...
REDDIT_REFRESH_TOKEN=...
REDDIT_USER_AGENT="reddit-monitor/1.0 (by /u/yourname)"
# Optional cookie header for /new.json scanning:
# REDDIT_COOKIE="reddit_session=...; token_v2=..."
```

### 3. Configure an LLM (optional)

The default provider is `stub` (local templated drafts, zero API calls,
zero tokens spent — great for testing the dashboard end to end).

To generate live drafts with any OpenAI-compatible `/v1/chat/completions`
endpoint, add to `.env`:

```env
LLM_PROVIDER=openai
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=...
LLM_MODEL=gpt-4o-mini
```

If `LLM_PROVIDER=openai` is selected without an API key, the app logs a
warning to stderr and falls back cleanly to `stub`.

## Files

| File | Purpose |
|---|---|
| `server.py` | FastAPI app, `/api/*` routes, serves the static UI |
| `db.py` | SQLite schema, migrations, and CRUD helpers (`~/.reddit-monitor/app.db`) |
| `scanner.py` | Rate-limit-aware scan engine bridging CLI logic to per-project DB config |
| `llm.py` | Draft generation (`stub` + OpenAI-compatible provider) |
| `reddit_monitor.py` | Standalone CLI scanner with SQLite deduplication |
| `scan_cron.py` | Cron entry point for tiered `targets.txt` rotation scans |
| `auth_setup.py` | One-time OAuth helper for obtaining a Reddit refresh token |
| `targets.txt` | Example 3-tier subreddit list (Core, Long Tail, Warmup) |
| `keywords.txt` | Example tab-separated `weight<TAB>keyword` list |
| `static/index.html` | Single-file web dashboard (vanilla HTML/CSS/JS, no build step) |
| `verify.py` | End-to-end verification suite (boots server against an isolated temp DB) |
| `run.sh` | Launcher script: creates `.venv` if needed and runs server or verify |
| `requirements.txt` | Python dependencies |

## Comment-writing workflow

1. Open the matched thread from the dashboard.
2. Read the full post and existing comments first.
3. Edit the draft so it reflects your real experience.
4. Click **Copy & open Reddit** — the draft is copied to your clipboard
   and the thread opens in a new tab.
5. Paste, review, and submit manually on Reddit.
6. Click **Mark posted** in the dashboard so it is permanently deduped.

Keeping 80%+ of replies purely helpful (no links) builds genuine
community credibility over time.

## Known caveats

- **Rate limits**: Reddit throttles unauthenticated requests (~10/min)
  and allows higher budgets with cookie/OAuth auth. The scanner paces
  requests and pauses automatically when remaining budget headers drop
  below the safety threshold.
- **User-Agent**: Reddit blocks blank User-Agent headers. Always set
  `REDDIT_USER_AGENT` in `"AppName/version (by /u/username)"` format.
- **Human-in-the-loop only**: Auto-posting comments violates Reddit's
  rules and gets accounts banned. This tool only discovers threads and
  prepares drafts for manual review and posting.
- **Swappable LLM**: Any OpenAI-compatible chat completions endpoint
  works out of the box via `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`.

## CLI & cron usage

```bash
.venv/bin/python reddit_monitor.py              # one-shot CLI scan
.venv/bin/python reddit_monitor.py --watch      # loop every 30 min
.venv/bin/python reddit_monitor.py --reset      # clear CLI seen-posts DB

.venv/bin/python scan_cron.py --project-id 1 --dry-run
```

## License

MIT — see [LICENSE](LICENSE).
