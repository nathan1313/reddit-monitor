#!/usr/bin/env python3
"""
One-time OAuth setup for reddit-monitor.

Reddit's API endpoints require an OAuth access token or authenticated
session. To obtain an OAuth refresh token, register a "script" app at
https://www.reddit.com/prefs/apps and run this script once with your
username + password.

Steps:

  1.  Go to https://www.reddit.com/prefs/apps
      - Click "create another app"
      - Name:        reddit-monitor
      - Type:        script
      - Redirect:    http://localhost:8080 (not used, but required)
      - Description: Keyword monitor for r/selfhosted, r/devops, etc.
      - Click "create app"
      - Note the client_id (under the app name) and client_secret

  2.  Set the env vars:
      export REDDIT_CLIENT_ID="..."
      export REDDIT_CLIENT_SECRET="..."

  3.  Run this script. It will prompt for your Reddit username +
      password, perform the OAuth exchange, and print a refresh token.

  4.  Save the printed values to your local .env file (or paste them
      into the project's Edit modal in the web dashboard).

After that, reddit-monitor can refresh access tokens automatically
(refresh tokens typically last ~1 year).
"""
from __future__ import annotations

import base64
import getpass
import json
import os
import sys
import urllib.parse
import urllib.request


def main() -> int:
    cid = os.environ.get("REDDIT_CLIENT_ID")
    secret = os.environ.get("REDDIT_CLIENT_SECRET")
    if not (cid and secret):
        print(
            "  set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET first.\n"
            "  see README.md in this folder for the steps.",
            file=sys.stderr,
        )
        return 1

    username = input("reddit username: ").strip()
    password = getpass.getpass("reddit password: ")

    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    data = urllib.parse.urlencode(
        {
            "grant_type": "password",
            "username": username,
            "password": password,
        }
    ).encode()
    req = urllib.request.Request(
        "https://www.reddit.com/api/v1/access_token",
        data=data,
        headers={
            "Authorization": f"Basic {basic}",
            "User-Agent": "reddit-monitor-setup/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read())
    except Exception as e:
        print(f"  failed: {e}", file=sys.stderr)
        return 1

    refresh = body.get("refresh_token")
    access = body.get("access_token")
    if not refresh:
        print(f"  no refresh token in response: {body}", file=sys.stderr)
        return 1

    print("\n  success. save these in your .env:\n")
    print(f'    REDDIT_CLIENT_ID="{cid}"')
    print(f'    REDDIT_CLIENT_SECRET="{secret}"')
    print(f'    REDDIT_REFRESH_TOKEN="{refresh}"')
    print(f'    REDDIT_USER_AGENT="reddit-monitor/1.0 (by /u/{username})"')
    print("\n  the access_token below is short-lived (~1h); reddit-monitor")
    print("  can refresh it automatically from REDDIT_REFRESH_TOKEN.")
    print(f"\n  access_token (for testing only): {access[:40]}…")
    return 0


if __name__ == "__main__":
    sys.exit(main())
