"""Run the real x-stream-reply-agent prompt against a stream post (preview only).

Renders the production prompt (same Liquid content, same gpt-5.4 model), gives the
model the four tools it expects, and returns the decision (reply or skip) WITHOUT
posting anything. search_network / scrape_url are stubbed locally, so recommendation
replies fall back to the prompt's no-match "I know someone, DM me" style.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stream_lib as lib  # noqa: E402

# Production prompt location (override with STREAM_PROMPT_PATH).
PROMPT_PATH = Path(
    os.environ.get(
        "STREAM_PROMPT_PATH",
        "/Users/clarkgronek/Code/boardy-gtm/packages/prompts/prompts/boardy-server/x"
        "/x-stream-reply-agent.content.md",
    )
)
BOARDY_HANDLE = os.environ.get("BOARDY_HANDLE", "boardyai")
# gpt-5.4 is what prod uses; override with DECISION_MODEL if your key lacks access.
MODEL = os.environ.get("DECISION_MODEL", "gpt-5.4")
REASONING_EFFORT = os.environ.get("DECISION_REASONING_EFFORT", "medium")
# gpt-5.x reasoning models with function tools must use the Responses API.
OPENAI_URL = "https://api.openai.com/v1/responses"


class DecisionError(RuntimeError):
    pass


# --- Minimal Liquid renderer (this prompt only uses {% if %}/{% else %}/{% endif %}
#     with a single boolean var, optional `not`, and {{var}} interpolation). ---

def _render_liquid(text: str, ctx: dict) -> str:
    token = re.compile(r"\{%-?\s*(if|else|endif)(?:\s+(not\s+)?([a-zA-Z0-9_]+))?\s*-?%\}")

    out: list[str] = []
    # stack of (emitting_now, any_branch_taken)
    stack: list[tuple[bool, bool]] = [(True, True)]
    pos = 0
    for m in token.finditer(text):
        if stack[-1][0]:
            out.append(text[pos:m.start()])
        pos = m.end()
        kind = m.group(1)
        if kind == "if":
            parent = stack[-1][0]
            val = bool(ctx.get(m.group(3), False))
            if m.group(2):
                val = not val
            stack.append((parent and val, val))
        elif kind == "else":
            emitting, taken = stack[-1]
            parent = stack[-2][0]
            stack[-1] = (parent and not taken, True)
        elif kind == "endif":
            stack.pop()
    if stack[-1][0]:
        out.append(text[pos:])
    rendered = "".join(out)

    def sub_var(m: re.Match) -> str:
        return str(ctx.get(m.group(1), ""))

    return re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", sub_var, rendered)


def _split_sections(rendered: str) -> tuple[str, str]:
    """Split the prompt into system / user halves on the @system / @user markers."""
    sys_marker = "<!-- @system -->"
    usr_marker = "<!-- @user -->"
    body = rendered.replace(sys_marker, "")
    if usr_marker in body:
        system, _, user = body.partition(usr_marker)
        return system.strip(), user.strip()
    return body.strip(), ""


def render_prompt(unified_auto_reply: bool = True) -> str:
    raw = PROMPT_PATH.read_text(encoding="utf-8")
    ctx = {
        "boardy_handle": BOARDY_HANDLE,
        "unified_auto_reply_enabled": unified_auto_reply,
    }
    system, _user = _split_sections(_render_liquid(raw, ctx))
    return system


def build_post_payload(post: dict) -> str:
    a = post.get("author", {})
    m = post.get("metrics", {})
    return (
        "<post>\n"
        f'  <tweet author_handle="@{a.get("username","")}" '
        f'author_name="{a.get("name","")}" kind="{post.get("kind","post")}" is_self="false">\n'
        f'    {post.get("text","")}\n'
        "  </tweet>\n"
        f'  <metrics replies="{m.get("reply",0)}" reposts="{m.get("repost",0)}" '
        f'likes="{m.get("like",0)}" views="{m.get("impression",0)}" />\n'
        f'  <url>{post.get("url","")}</url>\n'
        "  <conversation_thread>(no parent thread available in this preview)</conversation_thread>\n"
        "  <recent_replies>(none)</recent_replies>\n"
        "</post>"
    )


def _tools() -> list[dict]:
    # Responses API function-tool shape (flat, not nested under "function").
    return [
        {
            "type": "function",
            "name": "search_network",
            "description": "Search Boardy's network for people matching a query.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
        {
            "type": "function",
            "name": "scrape_url",
            "description": "Read the full text content of a public URL.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
        {
            "type": "function",
            "name": "propose_reply",
            "description": "Reply to the post. Posts immediately in production.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reasoning": {"type": "string"},
                    "replyText": {"type": "string", "description": "max 280 chars"},
                    "dmPrefillText": {"type": ["string", "null"]},
                    "category": {"type": "string", "enum": ["auto-reply", "manual-reply"]},
                },
                "required": ["reasoning", "replyText", "category"],
            },
        },
        {
            "type": "function",
            "name": "skip_mention",
            "description": "Do NOT reply. Provide reasoning.",
            "parameters": {
                "type": "object",
                "properties": {"reasoning": {"type": "string"}},
                "required": ["reasoning"],
            },
        },
    ]


KEYCHAIN_SERVICE = os.environ.get("OPENAI_KEYCHAIN_SERVICE", "boardy-stream-openai")


def _key_from_keychain() -> str:
    """Read the key from the macOS login Keychain (encrypted at rest, never on disk)."""
    if sys.platform != "darwin":
        return ""
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-a", os.environ.get("USER", ""),
             "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _openai_key() -> str:
    # Priority: explicit env var (e.g. Doppler-injected) > macOS Keychain.
    key = os.environ.get("OPENAI_API_KEY", "") or _key_from_keychain()
    if not key:
        raise DecisionError(
            "No OpenAI key found. Store one in macOS Keychain with: "
            f"security add-generic-password -U -a \"$USER\" -s {KEYCHAIN_SERVICE} -w "
            "(then paste the key at the prompt), or set OPENAI_API_KEY in the environment."
        )
    return key


def _responses_call(
    system: str, input_items: list[dict], previous_response_id: str | None
) -> dict:
    payload: dict = {
        "model": MODEL,
        "instructions": system,
        "input": input_items,
        "tools": _tools(),
        "tool_choice": "auto",
        "store": True,
    }
    if REASONING_EFFORT:
        payload["reasoning"] = {"effort": REASONING_EFFORT}
    if previous_response_id:
        payload["previous_response_id"] = previous_response_id
    req = urllib.request.Request(
        OPENAI_URL,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {_openai_key()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode()[:500]
        except Exception:  # noqa: BLE001
            pass
        raise DecisionError(f"OpenAI {exc.code}: {detail}") from exc


def _output_text(output: list[dict]) -> str:
    parts: list[str] = []
    for item in output:
        if item.get("type") == "message":
            for c in item.get("content", []):
                if c.get("type") in ("output_text", "text"):
                    parts.append(c.get("text", ""))
    return "\n".join(parts).strip()


def decide(post: dict, unified_auto_reply: bool = True) -> dict:
    """Run the prompt against a single post via the Responses API. No posting."""
    # Hard scope guard (authoritative): this workflow engages original posts,
    # quote tweets, and replies. Reposts (retweets) are out of scope, so
    # short-circuit to a skip before spending any tokens on the model.
    allowed = {"post", "quote", "reply"}
    if post.get("kind") not in allowed:
        return {
            "action": "skip",
            "reasoning": "Out of scope: this workflow does not evaluate reposts (retweets).",
            "tools_used": [],
        }

    system = render_prompt(unified_auto_reply)
    input_items: list[dict] = [{"role": "user", "content": build_post_payload(post)}]
    tools_used: list[str] = []
    prev_id: str | None = None

    for _ in range(6):  # bounded tool round-trips before forcing a terminal call
        data = _responses_call(system, input_items, prev_id)
        prev_id = data.get("id")
        output = data.get("output", []) or []
        calls = [i for i in output if i.get("type") == "function_call"]

        if not calls:
            return {
                "action": "skip",
                "reasoning": _output_text(output) or "no tool call returned",
                "tools_used": tools_used,
            }

        next_inputs: list[dict] = []
        terminal = None
        for call in calls:
            name = call.get("name", "")
            try:
                args = json.loads(call.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            tools_used.append(name)

            if name == "propose_reply":
                terminal = {
                    "action": "reply",
                    "reasoning": args.get("reasoning", ""),
                    "replyText": args.get("replyText", ""),
                    "dmPrefillText": args.get("dmPrefillText"),
                    "category": args.get("category", "auto-reply"),
                    "tools_used": tools_used,
                }
            elif name == "skip_mention":
                terminal = {
                    "action": "skip",
                    "reasoning": args.get("reasoning", ""),
                    "tools_used": tools_used,
                }
            elif name == "search_network":
                next_inputs.append(_fn_output(call, _real_search(args.get("query", ""))))
            elif name == "scrape_url":
                next_inputs.append(_fn_output(call, "(scrape unavailable in local preview)"))
            else:
                next_inputs.append(_fn_output(call, "(unknown tool)"))

        if terminal is not None:
            return terminal
        input_items = next_inputs  # continue via previous_response_id chaining

    return {"action": "skip", "reasoning": "no terminal decision after tool loop", "tools_used": tools_used}


def _fn_output(call: dict, content: str) -> dict:
    return {"type": "function_call_output", "call_id": call.get("call_id"), "output": content}


def _stub_search(query: str) -> str:
    # No live network access locally → return empty so the prompt uses its
    # documented no-match fallback ("yeah I know someone, DM me").
    return json.dumps(
        {
            "query": query,
            "matches": [],
            "note": "Local preview: network search returns no specific matches. "
            "Use the no-match fallback per the prompt (no fabricated details).",
        }
    )


SEARCH_RESULT_LIMIT = 5


def _real_search(query: str) -> str:
    base_url = os.environ.get("MATCHING_SERVER_URL", "").rstrip("/")
    api_key = os.environ.get("MATCHING_SERVER_API_KEY", "")
    if not base_url or not api_key:
        return _stub_search(query)

    payload = {
        "strategyVersion": "v1",
        "query": {
            "searchText": query,
            "limit": SEARCH_RESULT_LIMIT,
            "exclude": [],
            "useReranking": False,
            "useRecencyDecay": True,
            "retrievalMode": "hybrid",
            "persistSearchHistory": False,
        },
    }
    req = urllib.request.Request(
        f"{base_url}/search/internal-search",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status != 200:
                return _stub_search(query)
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return _stub_search(query)

    results = data.get("results") or []
    lines = [
        f"- {r.get('description', '')} ({r.get('justification', '')})"
        for r in results
    ]
    joined = "\n".join(lines).strip()
    return json.dumps({"results": joined or "No matches found for this query."})


if __name__ == "__main__":
    lib.load_env()
    sample = {
        "author": {"username": "janedoe", "name": "Jane Doe"},
        "text": "anyone know a great fractional CFO for an early stage fintech?",
        "kind": "post",
        "metrics": {"reply": 2, "repost": 0, "like": 8, "impression": 400},
        "url": "https://x.com/janedoe/status/1",
    }
    print(json.dumps(decide(sample), indent=2))
