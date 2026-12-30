"""
End-to-end verification for the reddit-monitor web app.

Boots the real FastAPI server in a subprocess against an isolated
temporary SQLite database, exercises every public API endpoint, and
asserts the contract. Cleans up the temp DB and subprocess on exit.

Run: .venv/bin/python verify.py
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent
PYTHON = Path(sys.executable)
PORT = int(os.environ.get("VERIFY_PORT", "8426"))
BASE = f"http://127.0.0.1:{PORT}"

_passed = 0


def fail(msg: str) -> None:
    print(f"  FAIL — {msg}")
    raise SystemExit(1)


def ok(msg: str) -> None:
    global _passed
    _passed += 1
    print(f"  ok   — {msg}")


def req(method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    r = urllib.request.Request(
        f"{BASE}{path}", data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            raw = resp.read()
            parsed: Any = json.loads(raw) if raw else None
            return resp.status, parsed
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return e.code, None


def kill_zombies_on_port() -> None:
    """Make sure no zombie server from a prior verify is still bound."""
    try:
        out = subprocess.check_output(["ss", "-tlnp"], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return
    for line in out.splitlines():
        if f":{PORT} " in line:
            m = re.search(r"pid=(\d+)", line)
            if m:
                pid_int = int(m.group(1))
                try:
                    os.kill(pid_int, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    time.sleep(0.3)


def boot_server(app_db: Path) -> subprocess.Popen:
    env = {
        **os.environ,
        "PATH": str(PYTHON.parent) + ":" + os.environ.get("PATH", ""),
        "PORT": str(PORT),
        "REDDIT_MONITOR_DB": str(app_db),
        "LLM_PROVIDER": "stub",
    }
    proc = subprocess.Popen(
        [str(PYTHON), "server.py"],
        cwd=REPO,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    for _ in range(50):
        time.sleep(0.1)
        try:
            urllib.request.urlopen(f"{BASE}/api/health", timeout=2).read()
            return proc
        except Exception:
            continue
    proc.terminate()
    fail("server did not become ready within 5s")
    raise RuntimeError("unreachable")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="reddit-monitor-verify-") as tmpdir:
        app_db = Path(tmpdir) / "app.db"
        os.environ["REDDIT_MONITOR_DB"] = str(app_db)

        print("=== reddit-monitor verify ===")
        print(f"python: {PYTHON}")
        print(f"app_db: {app_db}")
        print(f"port:   {PORT}\n")

        kill_zombies_on_port()
        proc = boot_server(app_db)
        print(f"server booted (pid={proc.pid})\n")

        failures: list[str] = []
        pid: int = 0

        try:
            # ─── Section A: UI + health ────────────────────────────────
            print("A. UI + health")
            try:
                with urllib.request.urlopen(f"{BASE}/", timeout=5) as r:
                    html = r.read().decode()
                if r.status != 200 or "reddit-monitor" not in html:
                    failures.append(f"UI: status={r.status}, has name={'reddit-monitor' in html}")
                else:
                    ok(f"GET / → 200, {len(html)}b HTML")

                with urllib.request.urlopen(f"{BASE}/static/", timeout=5) as r:
                    body_b = r.read()
                    if r.status != 200:
                        failures.append(f"static asset path: {r.status}")
                    else:
                        ok(f"GET /static/ → 200, {len(body_b)}b")

                code, h = req("GET", "/api/health")
                if code != 200 or not h or h.get("status") != "ok":
                    failures.append(f"health: code={code} body={h}")
                else:
                    ok(f"GET /api/health → {code} {h}")
            except Exception as e:
                failures.append(f"A section: {e}")

            # ─── Section B: Project CRUD ───────────────────────────────
            print("\nB. Project CRUD")
            try:
                code, proj = req(
                    "POST",
                    "/api/projects",
                    {
                        "name": f"Verify Test {int(time.time())}",
                        "persona": "Test persona",
                        "voice_notes": "Be helpful",
                        "product_url": "https://example.com",
                    },
                )
                if code != 201 or proj is None or "id" not in proj:
                    failures.append(f"create: code={code} body={proj}")
                else:
                    pid = int(proj["id"])
                    ok(f"POST /api/projects → 201 id={pid}")

                code, fetched = req("GET", f"/api/projects/{pid}")
                if code != 200 or fetched is None or fetched.get("name") != proj.get("name"):
                    failures.append(f"get: code={code}")
                else:
                    ok(f"GET /api/projects/{pid} → 200")

                code, _ = req("PATCH", f"/api/projects/{pid}", {"persona": "Updated persona"})
                if code != 200:
                    failures.append(f"patch: code={code}")
                else:
                    ok(f"PATCH /api/projects/{pid} → 200")

                code, _ = req(
                    "POST",
                    f"/api/projects/{pid}/subs",
                    {"subreddits": ["selfhosted", "devops"]},
                )
                if code != 200:
                    failures.append(f"set_subs: code={code}")
                else:
                    ok("POST subs → 200")

                code, _ = req(
                    "POST",
                    f"/api/projects/{pid}/keywords",
                    {"keywords": [{"keyword": "looking for a tool", "weight": 10}]},
                )
                if code != 200:
                    failures.append(f"set_keywords: code={code}")
                else:
                    ok("POST keywords → 200")
            except Exception as e:
                failures.append(f"B section: {e}")

            # ─── Section C: Scan (must return 200 cleanly) ─────────────
            print("\nC. Scan")
            try:
                code, body = req("POST", f"/api/projects/{pid}/scan", {})
                if code != 200 or body is None:
                    failures.append(f"scan: code={code} body={body}")
                else:
                    ok(
                        f"POST scan → 200 (scanned={body.get('scanned')}, "
                        f"new={body.get('new_results')})"
                    )

                empty_req_code, empty_proj = req(
                    "POST", "/api/projects", {"name": f"Empty {int(time.time())}"}
                )
                if empty_req_code == 201 and empty_proj:
                    empty_pid = int(empty_proj["id"])
                    code, _ = req("POST", f"/api/projects/{empty_pid}/scan", {})
                    if code != 400:
                        failures.append(f"empty-project scan should 400, got {code}")
                    else:
                        ok("scan on empty project → 400 (rejected as expected)")
                    req("DELETE", f"/api/projects/{empty_pid}", None)
            except Exception as e:
                failures.append(f"C section: {e}")

            # ─── Section D: Feed + drafts + posted flow ────────────────
            print("\nD. Feed + drafts + posted flow (via direct DB injection)")
            try:
                sys.path.insert(0, str(REPO))
                from db import upsert_scan_result, upsert_draft

                rid_any: Any = upsert_scan_result(
                    pid,
                    "t3_verify",
                    "selfhosted",
                    "Synthetic test thread",
                    "https://reddit.com/r/selfhosted/comments/t3_verify",
                    "Test snippet",
                    18,
                    2,
                    5,
                    1.5,
                    ["looking for a tool"],
                )
                if rid_any is None:
                    fail("upsert_scan_result returned None")
                rid = int(rid_any)
                upsert_draft(rid, "Original draft body", "stub")
                ok(f"injected scan_result_id={rid} via DB")

                code, feed = req("GET", "/api/feed")
                if code != 200 or feed is None:
                    failures.append(f"feed: code={code}")
                elif not any(f.get("id") == rid for f in feed):
                    failures.append(f"feed missing injected: count={len(feed)}")
                else:
                    ok(f"GET /api/feed → 200, contains injected ({len(feed)} total)")

                code, draft = req("POST", f"/api/drafts/{rid}/regenerate", {})
                if code != 200 or draft is None or "body" not in draft:
                    failures.append(f"regenerate: code={code} body={draft}")
                else:
                    ok(f"POST regenerate → 200, model={draft.get('model')}")

                code, body = req("POST", "/api/posted", {"scan_result_id": rid})
                if code != 200:
                    failures.append(f"posted: code={code} body={body}")
                else:
                    ok("POST posted → 200")

                code, feed = req("GET", "/api/feed")
                if code != 200 or feed is None:
                    failures.append("feed recheck failed")
                elif any(f.get("id") == rid for f in feed):
                    failures.append("feed still contains posted item")
                else:
                    ok("posted item removed from feed")

                code, _ = req("POST", "/api/posted", {"scan_result_id": rid})
                if code != 409:
                    failures.append(f"double-posted should 409, got {code}")
                else:
                    ok("double-posted → 409 (idempotency check)")

                rid2_any: Any = upsert_scan_result(
                    pid,
                    "t3_dismiss",
                    "devops",
                    "Another thread",
                    "https://reddit.com/r/devops/comments/t3_dismiss",
                    "snippet 2",
                    12,
                    1,
                    3,
                    0.5,
                    ["devops"],
                )
                if rid2_any is None:
                    fail("upsert_scan_result returned None")
                rid2 = int(rid2_any)
                upsert_draft(rid2, "Draft 2", "stub")
                code, _ = req("POST", "/api/dismiss", {"scan_result_id": rid2})
                if code != 200:
                    failures.append(f"dismiss: code={code}")
                else:
                    ok("POST dismiss → 200")

                code, feed = req("GET", "/api/feed")
                if feed is None:
                    failures.append("feed after dismiss returned None")
                elif any(f.get("id") == rid2 for f in feed):
                    failures.append("dismissed item still in feed")
                else:
                    ok("dismissed item removed from feed")
            except Exception as e:
                failures.append(f"D section: {e}")

            # ─── Section E: Cleanup ────────────────────────────────────
            print("\nE. Cleanup")
            try:
                code, _ = req("DELETE", f"/api/projects/{pid}", None)
                if code != 204:
                    failures.append(f"delete: code={code}")
                else:
                    ok("DELETE project → 204")
            except Exception as e:
                failures.append(f"E section: {e}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

        # ─── Summary ───────────────────────────────────────────────────
        print()
        if failures:
            print(f"VERIFY FAILED — {_passed} passed, {len(failures)} failed:")
            for f in failures:
                print(f"  • {f}")
            return 1
        print(f"VERIFY PASSED — {_passed}/{_passed} checks green.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
