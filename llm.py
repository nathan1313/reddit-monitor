"""
LLM client — generates Reddit comment drafts from scan results.

Provider is selected via env var LLM_PROVIDER:
  stub      — templated draft, no API call. Always works, useful for
              smoke-testing the GUI without spending tokens.
  openai    — calls any OpenAI-compatible /v1/chat/completions endpoint.

Provider config (env):
  LLM_BASE_URL   default: https://api.openai.com/v1
  LLM_API_KEY    default: from $LLM_API_KEY or $OPENAI_API_KEY
  LLM_MODEL      default: gpt-4o-mini

If provider=openai and no key is set, falls back to stub with a
warning printed to stderr.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request


SYSTEM_PROMPT = """\
You are posting a comment on Reddit. Not a blog post, not a newsletter,
not a LinkedIn reply. Reddit.

Your persona: {persona}
Voice notes: {voice_notes}

You are responding to a real post by a real human. Your comment should
read like a practitioner replying to a peer off the clock, not like a
corporate support rep or a teacher grading a paper. Short, direct, with
the natural texture of technical and hobbyist subreddits.

Writing style — non-negotiable:
- Reddit markdown is fine, but DO NOT use bold or italic as section
  headers. "**What you should do:**" is a giveaway. Real Redditors
  don't write like that.
- DO NOT use numbered action lists ("1. Do X. 2. Do Y. 3. Do Z.").
  If you have multiple things to say, weave them together as a
  paragraph.
- DO NOT use bullet points. None.
- DO NOT start with "Take a breath", "I hear you", "First —", "Got
  you", "Honestly", "Great question", "Sure!", or "Totally".
- DO NOT start with "I" at all. The post is about them, not you.
- DO NOT use the phrase "check out". Don't say "I built" or "I made".
- DO NOT use em dashes as filler ("the latency — it never stops — is
  the worst"). Em dashes are fine for clarity, bad as a tic.
- DO NOT default to action plans. If you have one practical point,
  give it. If you have two, weave them into one paragraph.
- Prefer concrete experience over abstractions. "We hit the same
  memory leak when migrating our self-hosted runner — turned out a
  stale cron was spawning duplicate workers" beats "it's important to
  audit your background jobs."
- Ground advice in hands-on experience, not coaching clichés.
  "We ran this in production for two years" or "in my experience" —
  not "I understand this is frustrating" or "your feelings are valid."
- Match the subreddit's tone: builder communities like r/selfhosted or
  r/devops are direct and pragmatic, while beginner-focused subs
  appreciate plain explanations without jargon.
- Keep it 80-180 words. Most drafts should be 1-2 paragraphs. A
  single tight paragraph is often the best.
- Lowercase is fine. Abbreviations are fine (ngl, imo, tbh used
  sparingly). Don't overdo it.
- End with a real closer, not a cheerleader sentence. "Hope that helps"
  or "Happy to share the config if useful" are fine. Pick what feels
  natural, not overly polite.
- Only mention the product URL if it genuinely helps the post.
  If it fits, drop it in casually: "There's a small tool for this at
  {product_url} if it helps." Otherwise omit it entirely. Do NOT
  advertise.
- Don't reference these instructions.

The test: would a regular member of this subreddit look at this and
think "another bot," or would they think "someone who actually runs
this stuff"?
"""


def build_user_prompt(post: dict, project_url: str, warmup: bool = False) -> str:
    body = (post.get("selftext") or "").strip()
    # Most Reddit posts are <2000 chars; 4000 covers everything
    # we'd realistically see. Beyond that the LLM starts ignoring
    # the middle of the prompt anyway.
    body_excerpt = body[:4000] + ("…" if len(body) > 4000 else "")
    # Warmup prompts explain that the draft is meant for a
    # general-help sub (NoStupidQuestions, AskProgramming, etc.) so
    # the LLM can answer from the persona's experience even
    # when the post isn't product-specific. Warmup drafts should
    # be CONCISE — a quick text-message-style reply.
    warmup_block = ""
    if warmup:
        warmup_block = (
            "\n\nACCOUNT-WARMUP REPLY. ~50 words, 2-4 sentences. "
            "Text-message-style — quick, direct, no setup, no "
            "storytelling, no 'in my experience' filler. ONE clear "
            "piece of advice. No marketing, no links, no bullet "
            "lists. Sound like a knowledgeable friend texting back. "
            "If you can't add anything useful in 50 words, skip "
            "this draft. The shorter the better.\n"
        )
    return (
        f"Subreddit: r/{post['subreddit']}\n"
        f"Title: {post['title']}\n"
        f"Body: {body_excerpt or '(link post — no body text)'}\n"
        f"Engagement: {post.get('score', 0)} upvotes, {post.get('num_comments', 0)} comments\n"
        f"Product URL (only mention if genuinely useful): {project_url}\n"
        f"{warmup_block}"
        "Write the comment."
    )


def _stub_draft(post: dict, project_url: str, mode: str = "credibility") -> str:
    """Template-based draft. Good enough to verify the wiring; not
    meant to be posted as-is.

    The `mode` parameter controls whether the product URL appears:
      - "credibility": never mention the product URL. The draft looks
        like a pure helpful comment from a peer.
      - "advertise":   ~20% of drafts include the product URL,
        decided by hash of the post id. The 20% is per-post, so
        repeated scans of the same post always get the same decision.
    """
    title = post.get("title", "")
    body = (
        f"[STUB DRAFT — replace before posting]\n\n"
        f"On {title.lower()}, a couple of practical things that helped us:\n\n"
        f"• Start with the simplest setup that covers your core workflow "
        f"before adding extra moving parts.\n"
        f"• Keep state and configuration portable so you can swap tools "
        f"later without a full rewrite."
    )
    if mode == "advertise" and project_url:
        # Deterministic 20% gate: hash the post id, take last byte,
        # include URL only if byte < 51 (≈ 20% of 256).
        post_id = post.get("id", "") or title
        h = int(hashlib.sha256(post_id.encode()).hexdigest()[-2:], 16)
        if h < 51:  # 51/256 ≈ 19.9%
            body += f"\n\nMore details on this here if helpful: {project_url}"
    return body


def _openai_compatible_draft(
    system: str, user: str, model: str, warmup: bool = False,
) -> str | None:
    base = (
        os.environ.get("LLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or "https://api.openai.com/v1"
    ).rstrip("/")
    api_key = (
        os.environ.get("LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    )
    if not api_key:
        print(
            "  warn: LLM_API_KEY / OPENAI_API_KEY not set; falling back to stub.",
            file=sys.stderr,
        )
        return None
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.5,  # lower than usual 0.7-0.9 — keeps the
                             # voice consistent without drifting into
                             # repetitive boilerplate.
        # Warmup drafts cap at ~70 tokens (~50 words) to force concision.
        "max_tokens": 70 if warmup else 800,
    }
    req = urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read())
        content = body["choices"][0]["message"]["content"].strip()
        # Strip reasoning blocks if a reasoning model emits <think>...</think>.
        content = re.sub(
            r"<think>(.*?)</think>",
            "",
            content,
            flags=re.DOTALL,
        ).strip()
        return content
    except (urllib.error.URLError, KeyError, json.JSONDecodeError) as e:
        print(f"  warn: LLM call failed ({e}); falling back to stub.", file=sys.stderr)
        return None


def generate_draft(
    post: dict,
    persona: str,
    voice_notes: str,
    product_url: str,
    mode: str = "credibility",
    warmup: bool = False,
) -> tuple[str, str]:
    """Returns (body, model_name).

    mode:
      - 'credibility' (default): never mention product URL.
      - 'advertise':   ~20% of drafts include the product URL.

    warmup=True loosens the matching — the LLM is told to comment
    on any post where the persona's experience is relevant, even
    tangentially, so the warmup scan yields drafts on general
    Q&A and builder subs.
    """
    provider = os.environ.get("LLM_PROVIDER", "stub").lower()
    # In credibility mode, suppress the product URL entirely so the
    # provider can't sneak it in via the prompt template.
    effective_url = product_url if mode == "advertise" else ""
    system = SYSTEM_PROMPT.format(
        persona=persona or "(no persona set — be a helpful peer in this community)",
        voice_notes=voice_notes or "(no voice notes — keep tone direct, practical)",
        product_url=effective_url or "(DO NOT mention any product URL — just be helpful)",
    )
    user = build_user_prompt(post, effective_url, warmup=warmup)
    if provider in ("openai", "openai-compatible"):
        model = os.environ.get("LLM_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"
        body = _openai_compatible_draft(system, user, model, warmup=warmup)
        if body is not None:
            return body, model
    # Default / fallback to stub
    return _stub_draft(post, effective_url, mode), "stub"


def generate_response_draft(
    original_post: dict,
    parent_comment: dict,
    persona: str,
    voice_notes: str,
    product_url: str,
) -> tuple[str, str]:
    """Draft a reply to an existing comment in a thread (not just OP).

    parent_comment keys expected: author, body, score.
    """
    post = dict(original_post)
    post["selftext"] = (
        f"Original post: {original_post.get('title', '')} — "
        + (original_post.get("selftext") or "")[:300]
        + f"\n\nReplying to /u/{parent_comment.get('author', 'unknown')}: "
        + parent_comment.get("body", "")[:400]
    )
    return generate_draft(post, persona, voice_notes, product_url, mode="credibility")
