#!/usr/bin/env python3
"""grok-mcp — Grok 4.7 realtime web/X search + reasoning as MCP tools.

A single-file, zero-dependency Model Context Protocol server that gives any
MCP-capable agent (Claude Code, Cursor, Codex, Zed, ...) access to Grok's
server-side Web Search and X Search tools -- and reports what every call cost.

Usage:
    XAI_API_KEY=... grok-mcp            # run the stdio MCP server
    grok-mcp --print-config             # print a ready-to-paste client config
    XAI_API_KEY=... grok-mcp --doctor   # check environment / API reachability

Environment:
    XAI_API_KEY          required for live calls
    GROK_MODEL           default "grok-4.7"
    GROK_API_BASE        default "https://api.x.ai/v1/responses"
    GROK_TIMEOUT         seconds per HTTP call, default 180
    GROK_THINKING        low | medium | high  (default low)
    GROK_COLLECTION_IDS  comma-separated default collection ids for grok_collections
    GROK_MCP_SERVERS     "label=url,label=url" remote MCP servers usable by grok_mcp_remote
    GROK_MCP_SERVER_AUTH  optional Authorization token sent to those remote MCP servers
    GROK_MCP_STREAM      "0" -> disable SSE streaming + progress notifications
    GROK_MCP_MOCK        "1" -> never touch the network, return canned data
    GROK_MCP_NO_CACHE    "1" -> disable the local response cache
    GROK_MCP_CACHE_TTL   cache TTL in seconds, default 900
    GROK_MCP_CACHE_DIR   default $XDG_CACHE_HOME/grok-mcp

License: MIT
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from typing import Any

__version__ = "0.3.0"

SERVER_NAME = "grok-mcp"
DEFAULT_MODEL = os.environ.get("GROK_MODEL", "grok-4.7")
DEFAULT_API_BASE = os.environ.get("GROK_API_BASE", "https://api.x.ai/v1/responses")
PROTOCOL_VERSION = "2025-06-18"
MAX_QUERY_CHARS = 8_000
MAX_COLLECTIONS = 10
PROGRESS_MIN_INTERVAL = 0.5  # seconds between progress notifications

TICKS_PER_USD = 10_000_000_000  # xAI: usage.cost_in_usd_ticks is 1e10 per dollar


# --------------------------------------------------------------------------
# logging (stderr only -- stdout is the JSON-RPC channel)
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    if os.environ.get("GROK_MCP_QUIET") == "1":
        return
    print(f"[grok-mcp] {msg}", file=sys.stderr, flush=True)


def die(msg: str, code: int = 2) -> None:
    print(f"[grok-mcp] error: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(code)


# --------------------------------------------------------------------------
# API key + cache
# --------------------------------------------------------------------------

def api_key() -> str | None:
    key = os.environ.get("XAI_API_KEY") or os.environ.get("GROK_API_KEY")
    return key.strip() if key and key.strip() else None


def cache_dir() -> str:
    base = os.environ.get("GROK_MCP_CACHE_DIR")
    if not base:
        xdg = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        base = os.path.join(xdg, "grok-mcp")
    return base


def cache_ttl() -> int:
    try:
        return int(os.environ.get("GROK_MCP_CACHE_TTL", "900"))
    except ValueError:
        return 900


def cache_enabled() -> bool:
    return os.environ.get("GROK_MCP_NO_CACHE") != "1"


def _cache_path(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return os.path.join(cache_dir(), hashlib.sha256(blob).hexdigest()[:32] + ".json")


def cache_get(payload: dict[str, Any]) -> dict[str, Any] | None:
    if not cache_enabled():
        return None
    path = _cache_path(payload)
    try:
        if time.time() - os.path.getmtime(path) > cache_ttl():
            return None
        with open(path, encoding="utf-8") as fh:
            entry = json.load(fh)
        entry["_cached"] = True
        return entry
    except (OSError, ValueError):
        return None


def cache_put(payload: dict[str, Any], entry: dict[str, Any]) -> None:
    if not cache_enabled():
        return
    path = _cache_path(payload)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({k: v for k, v in entry.items() if not k.startswith("_")}, fh)
        os.replace(tmp, path)
    except OSError as exc:  # cache is best-effort, never fatal
        log(f"cache write failed: {exc}")


# --------------------------------------------------------------------------
# Grok call
# --------------------------------------------------------------------------

class GrokError(RuntimeError):
    """A failure we can explain to the calling agent."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


def _mock_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Deterministic offline response so the server can be demoed/tested w/o a key."""
    tools = payload.get("tools") or []
    inp = payload.get("input")
    query = inp if isinstance(inp, str) else json.dumps(inp)[:400]
    text = (
        "MOCK RESPONSE\n"
        f"tools={json.dumps(tools) if tools else 'none'} model={payload.get('model')}\n"
        f"query: {query[:300]}"
    )
    annotations = [
        {
            "type": "url_citation",
            "url": "https://docs.grok.com/developers/tools/x-search",
            "title": "xAI docs - X Search",
        },
        {
            "type": "url_citation",
            "url": "https://docs.grok.com/developers/tools/web-search",
            "title": "xAI docs - Web Search",
        },
    ]
    return {
        "id": "resp_mock_000000000000",
        "object": "response",
        "model": payload.get("model", DEFAULT_MODEL),
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": text, "annotations": annotations}
                ],
            }
        ],
        "usage": {
            "input_tokens": 128,
            "output_tokens": 42,
            "num_sources_used": len(annotations),
            "num_server_side_tools_used": len(tools),
            "cost_in_usd_ticks": 20_000_000,  # $0.002
        },
    }


def _stream_call(payload: dict[str, Any], key: str, timeout: float,
                 on_progress: Any) -> dict[str, Any]:
    """POST with stream=true, parse SSE, and return the final response object."""
    body = json.dumps(dict(payload, stream=True)).encode()
    req = urllib.request.Request(
        DEFAULT_API_BASE, data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "Accept": "text/event-stream",
            "User-Agent": f"{SERVER_NAME}/{__version__}",
        },
    )
    chunks = 0
    final: dict[str, Any] | None = None
    with urllib.request.urlopen(req, timeout=timeout) as fh:
        for raw in fh:
            line = raw.decode("utf-8", "replace").strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                event = json.loads(data)
            except ValueError:
                continue
            etype = event.get("type") or event.get("event")
            if etype == "response.output_text.delta":
                chunks += 1
                if on_progress:
                    on_progress(chunks, "streaming")
            elif etype in ("response.completed", "response.done"):
                final = event.get("response") or event
    if not final:
        raise GrokError("stream closed without a completed response")
    final["_cached"] = False
    return final


def call_grok(payload: dict[str, Any], on_progress: Any = None) -> dict[str, Any]:
    """POST /v1/responses with retries on 429/5xx. Returns the raw JSON body.

    `on_progress(chunks, message)` is called while streaming, so the MCP client sees
    progress instead of a dead session during long searches.
    """
    cached = cache_get(payload)
    if cached is not None:
        return cached

    if os.environ.get("GROK_MCP_MOCK") == "1":
        resp = _mock_response(payload)
        resp["_cached"] = False
        if on_progress:
            on_progress(1, "mock search")
            on_progress(2, "mock done")
        cache_put(payload, resp)  # mock responses are cached too, so tests can prove the path
        return resp

    key = api_key()
    if not key:
        raise GrokError(
            "XAI_API_KEY is not set",
            "Create a key at https://console.x.ai and export XAI_API_KEY before starting the server.",
        )

    body = json.dumps(payload).encode()
    timeout = float(os.environ.get("GROK_TIMEOUT", "180"))

    if on_progress and os.environ.get("GROK_MCP_STREAM") != "0":
        try:
            resp = _stream_call(payload, key, timeout, on_progress)
            cache_put(payload, resp)
            return resp
        except GrokError:
            raise
        except Exception as exc:  # noqa: BLE001 - streaming is best-effort, fall back
            log(f"streaming failed ({exc!r}); falling back to a plain request")

    last: dict[str, Any] | None = None

    for attempt in range(3):
        req = urllib.request.Request(
            DEFAULT_API_BASE,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "User-Agent": f"{SERVER_NAME}/{__version__}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as fh:
                raw = fh.read()
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise GrokError(f"xAI returned non-JSON payload: {raw[:300]!r}") from exc
            parsed["_cached"] = False
            cache_put(payload, parsed)
            return parsed
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:600]
            last = {"status": exc.code, "detail": detail}
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                wait = 1 + attempt * 2 + random.random()
                log(f"HTTP {exc.code}, retrying in {wait:.1f}s (attempt {attempt + 1}/3)")
                time.sleep(wait)
                continue
            hints = {
                400: "Check the request: unknown model id, bad tool name, or mutually exclusive params (e.g. allowed_x_handles + excluded_x_handles).",
                401: "XAI_API_KEY is invalid or revoked.",
                403: "This team is not allowed to use this model or tool.",
                404: "Wrong GROK_API_BASE, or the model id does not exist for your team.",
                429: "Rate limited or out of credits: https://console.x.ai",
            }
            raise GrokError(
                f"xAI API error {exc.code}: {detail}", hints.get(exc.code)
            ) from exc
        except urllib.error.URLError as exc:
            raise GrokError(
                f"Cannot reach xAI API: {exc.reason}",
                "Check network egress / proxy settings for this process.",
            ) from exc
        except TimeoutError as exc:
            raise GrokError(
                f"xAI API timed out after {timeout:g}s",
                "Raise GROK_TIMEOUT, or narrow the query (broad X searches fan out a lot).",
            ) from exc

    raise GrokError(f"xAI API kept failing: {last}")


# --------------------------------------------------------------------------
# Response rendering
# --------------------------------------------------------------------------

def _fmt_usd(ticks: int) -> str:
    return f"${ticks / TICKS_PER_USD:.6f}".rstrip("0").rstrip(".") or "$0"


def render(resp: dict[str, Any], label: str) -> str:
    """Turn a Responses API body into agent-friendly text with citations + cost."""
    texts: list[str] = []
    cites: list[dict[str, str]] = []
    seen: set[str] = set()

    for item in resp.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("output_text", "text") and part.get("text"):
                texts.append(part["text"])
            for ann in part.get("annotations") or []:
                if not isinstance(ann, dict):
                    continue
                kind = ann.get("type") or ""
                url = ann.get("url")
                if kind == "file_citation" or (not url and ann.get("file_id")):
                    name = ann.get("filename") or ann.get("title") or ann.get("file_id") or "document"
                    if name not in seen:
                        seen.add(name)
                        cites.append({"url": ann.get("file_id") or "", "title": f"{name} (collection)"})
                elif url and url not in seen:
                    seen.add(url)
                    cites.append({"url": url, "title": ann.get("title") or url})

    answer = "\n\n".join(t.strip() for t in texts if t.strip()).strip()
    if not answer:
        answer = f"(Grok returned no text. Raw response id: {resp.get('id', '?')})"

    usage = resp.get("usage") or {}
    ticks = usage.get("cost_in_usd_ticks")
    if ticks is None and usage.get("cost_in_nano_usd") is not None:
        ticks = int(usage["cost_in_nano_usd"]) * 10
    footer = [f"{label} · {resp.get('model', DEFAULT_MODEL)}"]
    if isinstance(ticks, int) and ticks >= 0:
        footer.append(_fmt_usd(ticks))
    if usage.get("input_tokens") is not None:
        footer.append(f"{usage.get('input_tokens'):,} in / {usage.get('output_tokens', 0):,} out tok")
    if usage.get("num_sources_used"):
        footer.append(f"{usage['num_sources_used']} sources")
    if resp.get("_cached"):
        footer.append("cached")

    out = answer
    if cites:
        out += "\n\nSources:\n" + "\n".join(
            f"[{i}] {c['title']}\n    {c['url']}" for i, c in enumerate(cites, 1)
        )
    out += "\n\n— " + " · ".join(footer)
    return out


# --------------------------------------------------------------------------
# Tool implementations
# --------------------------------------------------------------------------

def _as_list(value: Any, limit: int, name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",") if v.strip()]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise GrokError(f"`{name}` must be a list of strings")
    clean = [v.strip().lstrip("@") for v in value if v.strip()]
    if len(clean) > limit:
        raise GrokError(f"`{name}` accepts at most {limit} entries, got {len(clean)}")
    return clean


def _thinking(args: dict[str, Any]) -> str:
    level = str(args.get("thinking") or os.environ.get("GROK_THINKING") or "low").lower()
    if level not in ("low", "medium", "high"):
        raise GrokError("`thinking` must be one of: low, medium, high")
    return level


def tool_grok_search(args: dict[str, Any], progress: Any = None) -> str:
    query = (args.get("query") or "").strip()
    if not query:
        raise GrokError("`query` is required")
    if len(query) > MAX_QUERY_CHARS:
        raise GrokError(f"`query` is too long ({len(query)} chars, max {MAX_QUERY_CHARS})")

    sources = _as_list(args.get("sources"), 2, "sources") or ["web", "x"]
    for s in sources:
        if s not in ("web", "x"):
            raise GrokError("`sources` entries must be 'web' or 'x'")

    only_from = _as_list(args.get("only_from"), 20, "only_from")
    exclude = _as_list(args.get("exclude"), 20, "exclude")
    domains = _as_list(args.get("domains"), 5, "domains")
    if only_from and exclude:
        raise GrokError("`only_from` and `exclude` cannot be combined in one request (xAI limitation).")

    tools: list[dict[str, Any]] = []
    if "x" in sources:
        x_tool: dict[str, Any] = {"type": "x_search"}
        if only_from:
            x_tool["allowed_x_handles"] = only_from
        if exclude:
            x_tool["excluded_x_handles"] = exclude
        for key in ("from_date", "to_date"):
            val = args.get(key)
            if val:
                if not isinstance(val, str) or len(val) != 10 or val[4] != "-":
                    raise GrokError(f"`{key}` must be YYYY-MM-DD")
                x_tool[key] = val
        tools.append(x_tool)
    if "web" in sources:
        web_tool: dict[str, Any] = {"type": "web_search"}
        if domains:
            web_tool["allowed_domains"] = domains
        tools.append(web_tool)

    prompt = query
    if args.get("from_date") or args.get("to_date"):
        window = f"{args.get('from_date') or 'any time'} .. {args.get('to_date') or 'now'}"
        prompt += f"\n\n(Time window: {window}. Prefer information inside it.)"

    payload = {
        "model": DEFAULT_MODEL,
        "input": [{"role": "user", "content": prompt}],
        "tools": tools,
        "reasoning": {"effort": _thinking(args)},
        "store": False,
    }
    return render(call_grok(payload, progress), "grok_search")


def tool_grok_ask(args: dict[str, Any], progress: Any = None) -> str:
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        raise GrokError("`prompt` is required")
    if len(prompt) > 200_000:
        raise GrokError(f"`prompt` is too long ({len(prompt)} chars, max 200000)")

    payload: dict[str, Any] = {
        "model": DEFAULT_MODEL,
        "input": [{"role": "user", "content": prompt}],
        "reasoning": {"effort": _thinking(args)},
        "store": False,
    }
    system = (args.get("system") or "").strip()
    if system:
        payload["instructions"] = system
    if args.get("max_output_tokens"):
        try:
            payload["max_output_tokens"] = max(16, int(args["max_output_tokens"]))
        except (TypeError, ValueError):
            raise GrokError("`max_output_tokens` must be an integer") from None
    return render(call_grok(payload, progress), "grok_ask")


def tool_grok_collections(args: dict[str, Any], progress: Any = None) -> str:
    query = (args.get("query") or "").strip()
    if not query:
        raise GrokError("`query` is required")
    if len(query) > MAX_QUERY_CHARS:
        raise GrokError(f"`query` is too long ({len(query)} chars, max {MAX_QUERY_CHARS})")

    ids = _as_list(args.get("collection_ids"), MAX_COLLECTIONS, "collection_ids")
    if not ids:
        ids = [c.strip() for c in (os.environ.get("GROK_COLLECTION_IDS") or "").split(",") if c.strip()]
    if not ids:
        raise GrokError(
            "no collections given",
            "Pass `collection_ids`, or set GROK_COLLECTION_IDS. Create and fill a collection at "
            "https://console.x.ai (Console -> Collections), then copy its id (collection_...).",
        )

    try:
        max_results = int(args.get("max_results") or 10)
    except (TypeError, ValueError):
        raise GrokError("`max_results` must be an integer") from None
    if not 1 <= max_results <= 50:
        raise GrokError("`max_results` must be between 1 and 50")

    payload: dict[str, Any] = {
        "model": DEFAULT_MODEL,
        "input": [{"role": "user", "content": query}],
        "tools": [{
            "type": "file_search",
            "vector_store_ids": ids,
            "max_num_results": max_results,
        }],
        "reasoning": {"effort": _thinking(args)},
        "store": False,
    }
    return render(call_grok(payload, progress), "grok_collections")


def _parse_servers() -> dict[str, str]:
    """GROK_MCP_SERVERS="label=https://...,other=https://..." -> {label: url}."""
    out: dict[str, str] = {}
    for item in (os.environ.get("GROK_MCP_SERVERS") or "").split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise GrokError("GROK_MCP_SERVERS must look like 'label=https://host/mcp,label2=...'")
        label, url = item.split("=", 1)
        out[label.strip()] = url.strip()
    return out


def _valid_mcp_url(url: str) -> str:
    if url.startswith("http://localhost") or url.startswith("http://127.0.0.1"):
        return url
    if not url.startswith("https://"):
        raise GrokError(
            f"`server` must be an https:// MCP endpoint (got {url!r})",
            "xAI only connects to Streamable-HTTP and SSE MCP servers over https.",
        )
    return url


def tool_grok_mcp_remote(args: dict[str, Any], progress: Any = None) -> str:
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        raise GrokError("`prompt` is required")
    if len(prompt) > MAX_QUERY_CHARS:
        raise GrokError(f"`prompt` is too long ({len(prompt)} chars, max {MAX_QUERY_CHARS})")

    server = (args.get("server") or "").strip()
    if not server:
        raise GrokError("`server` is required", "Pass a label from GROK_MCP_SERVERS, or an https:// MCP URL.")

    servers = _parse_servers()
    if server in servers:
        url, label = servers[server], server
    else:
        url = _valid_mcp_url(server)
        label = (args.get("server_label") or url.split("//", 1)[-1].split("/", 1)[0]).strip()
    # xAI prefixes remote tool names with the label, so keep it to [A-Za-z0-9_].
    label = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in label)
    if not label or not label[0].isalpha():
        label = "srv_" + label
    if not label:
        label = "remote"

    tool_cfg: dict[str, Any] = {"type": "mcp", "server_url": url, "server_label": label}
    allowed = _as_list(args.get("allowed_tools"), 50, "allowed_tools")
    if allowed:
        tool_cfg["allowed_tools"] = allowed
    auth = (args.get("authorization") or os.environ.get("GROK_MCP_SERVER_AUTH") or "").strip()
    if auth:
        tool_cfg["authorization"] = auth

    payload: dict[str, Any] = {
        "model": DEFAULT_MODEL,
        "input": [{"role": "user", "content": prompt}],
        "tools": [tool_cfg],
        "reasoning": {"effort": _thinking(args)},
        "store": False,
    }
    return render(call_grok(payload, progress), "grok_mcp_remote")


def tool_grok_doctor(_args: dict[str, Any], progress: Any = None) -> str:
    key = api_key()
    lines = [
        f"{SERVER_NAME} v{__version__}",
        f"model:           {DEFAULT_MODEL}",
        f"endpoint:        {DEFAULT_API_BASE}",
        f"api key:         {'set (' + key[:4] + '…' + key[-4:] + ')' if key else 'MISSING -> export XAI_API_KEY'}",
        f"thinking:        {os.environ.get('GROK_THINKING', 'low')}",
        f"timeout:         {os.environ.get('GROK_TIMEOUT', '180')}s",
        f"cache:           {'enabled' if cache_enabled() else 'disabled'} ({cache_dir()}, ttl {cache_ttl()}s)",
        f"streaming:       {'off' if os.environ.get('GROK_MCP_STREAM') == '0' else 'on (SSE + progress)'}",
        f"collections:     {len([c for c in (os.environ.get('GROK_COLLECTION_IDS') or '').split(',') if c.strip()])} default id(s) in GROK_COLLECTION_IDS",
        f"remote mcp:      {len(_parse_servers())} server(s) in GROK_MCP_SERVERS",
        f"mock mode:       {'ON' if os.environ.get('GROK_MCP_MOCK') == '1' else 'off'}",
        f"python:          {sys.version.split()[0]}",
    ]
    if cache_enabled():
        try:
            n = len([f for f in os.listdir(cache_dir()) if f.endswith(".json")])
            lines.append(f"cache entries:   {n}")
        except OSError:
            pass
    return "\n".join(lines)


TOOLS: list[dict[str, Any]] = [
    {
        "name": "grok_search",
        "description": (
            "Research a question with Grok 4.7 using its realtime Web Search and X (Twitter) Search "
            "tools. Use this whenever the answer depends on something after your knowledge cutoff: "
            "breaking news, releases, incidents, prices, or what people are saying on X right now. "
            "Returns a written answer, numbered source links, and the cost of the call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The question or research task, in natural language.",
                },
                "sources": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["web", "x"]},
                    "description": "Which sources to search. Default: both.",
                },
                "from_date": {"type": "string", "description": "Earliest date to consider, YYYY-MM-DD (X search)."},
                "to_date": {"type": "string", "description": "Exclusive end date, YYYY-MM-DD (X search)."},
                "only_from": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Only use X posts from these handles (max 20, no '@').",
                },
                "exclude": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ignore X posts from these handles (max 20, no '@').",
                },
                "domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Restrict web browsing to these domains (max 5), e.g. ['github.com'].",
                },
                "thinking": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Reasoning effort. Default 'low' (fast and cheap).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_ask",
        "description": (
            "Ask Grok 4.7 a question with no search tools: pure reasoning, code review, writing, "
            "translation, or a second opinion from a different model family. Cheaper and faster than "
            "grok_search because nothing is fetched."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "What you want Grok to do."},
                "system": {"type": "string", "description": "Optional system prompt / persona."},
                "thinking": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Reasoning effort. Default 'low'.",
                },
                "max_output_tokens": {
                    "type": "integer",
                    "description": "Cap on visible output tokens.",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_collections",
        "description": (
            "Answer a question from your own document collections (RAG): PDFs, contracts, reports, "
            "internal docs uploaded to xAI Collections. Grok retrieves the relevant passages and "
            "answers with per-document citations. Use this instead of grok_search when the answer "
            "lives in private documents rather than on the public web."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The question to answer from the documents."},
                "collection_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Collections to search (collection_...). Defaults to GROK_COLLECTION_IDS.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Max retrieved chunks, 1-50. Default 10.",
                },
                "thinking": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Reasoning effort. Default 'low'.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_mcp_remote",
        "description": (
            "Let Grok call tools on a remote MCP server (Streamable HTTP or SSE) that you own. "
            "xAI connects to the server itself and Grok decides which of its tools to call, then "
            "answers with the result. Use this to bridge a private or specialised MCP server into a "
            "Grok conversation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "What you want done, in natural language."},
                "server": {
                    "type": "string",
                    "description": "A label from GROK_MCP_SERVERS, or an https:// URL of an MCP endpoint.",
                },
                "server_label": {
                    "type": "string",
                    "description": "Label used to prefix the remote tool names; derived from the URL by default.",
                },
                "allowed_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Restrict Grok to these remote tool names (default: all).",
                },
                "authorization": {
                    "type": "string",
                    "description": "Token sent as 'Authorization: Bearer ...' to the MCP server. Prefer GROK_MCP_SERVER_AUTH.",
                },
                "thinking": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Reasoning effort. Default 'low'.",
                },
            },
            "required": ["prompt", "server"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_doctor",
        "description": "Report this server's configuration (model, key presence, cache, mock mode). Useful when a call fails.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]

TOOL_FUNCS = {
    "grok_search": tool_grok_search,
    "grok_ask": tool_grok_ask,
    "grok_collections": tool_grok_collections,
    "grok_mcp_remote": tool_grok_mcp_remote,
    "grok_doctor": tool_grok_doctor,
}


# --------------------------------------------------------------------------
# MCP stdio server
# --------------------------------------------------------------------------

def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one JSON-RPC message. Returns a response, or None for notifications."""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if method is None:
        return None  # a response to something we never send; ignore

    # notifications never get a reply
    if msg_id is None and method.startswith("notifications/"):
        return None

    if method == "initialize":
        requested = params.get("protocolVersion")
        return _result(msg_id, {
            "protocolVersion": requested if isinstance(requested, str) else PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
            "instructions": (
                "Grok 4.7 with realtime Web Search and X Search. Prefer grok_search for anything "
                "time-sensitive; use grok_collections for private documents and grok_ask for pure reasoning. "
                "Every reply ends with the call cost."
            ),
        })

    if method == "ping":
        return _result(msg_id, {})

    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        token = (params.get("_meta") or {}).get("progressToken")
        progress = None
        if token is not None:
            emit_state = {"last": 0.0}

            def progress(done: int, message: str | None = None) -> None:  # noqa: B023
                now = time.time()
                if message is None and now - emit_state["last"] < PROGRESS_MIN_INTERVAL:
                    return
                emit_state["last"] = now
                payload = {"progressToken": token, "progress": done}
                if message:
                    payload["message"] = message
                emit({"jsonrpc": "2.0", "method": "notifications/progress", "params": payload})
        if not isinstance(args, dict):
            return _result(msg_id, {
                "content": [{"type": "text", "text": "`arguments` must be a JSON object."}],
                "isError": True,
            })
        func = TOOL_FUNCS.get(name)
        if func is None:
            return _result(msg_id, {
                "content": [{"type": "text", "text": f"Unknown tool: {name!r}. Available: {', '.join(TOOL_FUNCS)}"}],
                "isError": True,
            })
        try:
            text = func(args, progress)
        except GrokError as exc:
            text = f"{exc}" + (f"\n\nHint: {exc.hint}" if exc.hint else "")
            return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
        except Exception as exc:  # noqa: BLE001 - a tool bug must never kill the server
            log(f"unexpected error in {name}: {exc!r}")
            return _result(msg_id, {
                "content": [{"type": "text", "text": f"Internal error in {name}: {exc}"}],
                "isError": True,
            })
        return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": False})

    if method in ("resources/list", "prompts/list"):
        return _result(msg_id, {method.split("/")[0]: []})

    return _error(msg_id, -32601, f"Method not found: {method}")


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve() -> int:
    log(f"{SERVER_NAME} v{__version__} ready (model={DEFAULT_MODEL}, mock={os.environ.get('GROK_MCP_MOCK') == '1'})")
    if not api_key() and os.environ.get("GROK_MCP_MOCK") != "1":
        log("warning: XAI_API_KEY is not set -- tool calls will fail until you export it")
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            emit(_error(None, -32700, "Parse error: not valid JSON"))
            continue
        if not isinstance(msg, dict):
            emit(_error(None, -32600, "Invalid request: expected a JSON object"))
            continue
        try:
            response = handle(msg)
        except Exception as exc:  # noqa: BLE001 - pragma: no cover - defensive
            log(f"handler crashed: {exc!r}")
            response = _error(msg.get("id"), -32603, f"Internal error: {exc}")
        if response is not None:
            emit(response)
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def print_config() -> None:
    script = os.path.abspath(__file__)
    snippet = {
        "mcpServers": {
            "grok": {
                "command": sys.executable,
                "args": [script],
                "env": {"XAI_API_KEY": "${XAI_API_KEY}", "GROK_MODEL": DEFAULT_MODEL},
            }
        }
    }
    print(json.dumps(snippet, indent=2))


def main_entry() -> None:
    """Console-script entry point (`grok-mcp`)."""
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except BrokenPipeError:
        raise SystemExit(0) from None


def main(argv: list[str]) -> int:
    if "--version" in argv:
        print(f"{SERVER_NAME} {__version__}")
        return 0
    if "--print-config" in argv:
        print_config()
        return 0
    if "--mock" in argv:
        os.environ["GROK_MCP_MOCK"] = "1"
    if "--doctor" in argv:
        print(tool_grok_doctor({}))
        return 0
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    return serve()


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except BrokenPipeError:
        raise SystemExit(0) from None
