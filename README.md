# grok-mcp

**Give your coding agent Grok 4.7 — with realtime web and X search, and a receipt for every call.**

[![ci](https://github.com/wgdcnkd/grok-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/wgdcnkd/grok-mcp/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![deps](https://img.shields.io/badge/dependencies-0-brightgreen)](grok_mcp.py)

`grok-mcp` is a [Model Context Protocol](https://modelcontextprotocol.io) server that exposes xAI's
Grok 4.7 (Responses API, server-side `web_search` + `x_search`) to any MCP-capable agent:
Claude Code, Cursor, Codex, Zed, or your own client.

- **Zero dependencies.** One Python file, standard library only. No SDK, no `pip install mcp`.
- **Realtime.** Your agent's knowledge stops at its cutoff; Grok's `x_search` does not. Ask what broke, what shipped, or what people are actually saying on X right now.
- **Cost-transparent.** Every reply ends with `— grok_search · grok-4.7 · $0.002 · 1,284 in / 412 out tok · 6 sources`. Tool calls are billed per fetched post, so know what you spent.
- **Cache-first.** Identical requests inside `GROK_MCP_CACHE_TTL` (15 min) never hit the API twice.
- **Never a dead session.** Long searches stream over SSE and push `notifications/progress` to the
  client, so a 60-second X search shows movement instead of a spinner.

```
MOCK RESPONSE
tools=['x_search', 'web_search'] model=grok-4.7

Sources:
[1] xAI docs - X Search
    https://docs.grok.com/developers/tools/x-search

— grok_search · grok-4.7 · $0.002 · 128 in / 42 out tok · 2 sources
```

*(`GROK_MCP_MOCK=1` returns canned output so you can demo the server, and run the test suite, without an API key.)*

## Install

Get a key at [console.x.ai](https://console.x.ai), then:

```bash
git clone https://github.com/wgdcnkd/grok-mcp && cd grok-mcp
export XAI_API_KEY=xai-...
python3 grok_mcp.py            # speaks MCP over stdio
```

`grok-mcp --print-config` prints a ready-to-paste snippet:

```json
{
  "mcpServers": {
    "grok": {
      "command": "/usr/bin/python3",
      "args": ["/absolute/path/to/grok_mcp.py"],
      "env": { "XAI_API_KEY": "${XAI_API_KEY}", "GROK_MODEL": "grok-4.7" }
    }
  }
}
```

### Claude Code

```bash
claude mcp add grok --env XAI_API_KEY=$XAI_API_KEY -- python3 /absolute/path/to/grok_mcp.py
```

### Cursor / Windsurf / Zed

Paste the snippet above into `.cursor/mcp.json`, `~/.codeium/windsurf/mcp_config.json`, or Zed's
`context_servers`. A copy lives in [`examples/`](examples/).

### Anything else

Any client that speaks MCP over stdio works: spawn `python3 grok_mcp.py` and talk JSON-RPC on
stdin/stdout. Protocol version `2025-06-18` is negotiated from the client's `initialize` request.

## Tools

| Tool | What it does | When to use it |
|---|---|---|
| `grok_search` | Grok 4.7 + `web_search` + `x_search` | Anything after the agent's cutoff: releases, incidents, prices, community reaction |
| `grok_collections` | Grok 4.7 + `file_search` over your xAI Collections | Answers that live in private documents: contracts, reports, internal docs (RAG) |
| `grok_mcp_remote` | Grok 4.7 + a remote MCP server you own (`type: "mcp"`) | Bridge a private MCP server into the conversation; xAI connects, Grok picks the tools |
| `grok_ask` | Grok 4.7, no tools | Reasoning, code review, writing, a second opinion from another model family — cheaper |
| `grok_doctor` | Config diagnostics | A call failed and you want to know why |

`grok_search` arguments:

| Argument | Type | Notes |
|---|---|---|
| `query` | string (**required**) | Natural-language question |
| `sources` | `["web","x"]` | Default: both |
| `from_date` / `to_date` | `YYYY-MM-DD` | Date window (applied to X search) |
| `only_from` | string[] | Only these X handles, max 20, no `@` |
| `exclude` | string[] | Skip these X handles, max 20. Cannot combine with `only_from` (xAI restriction) |
| `domains` | string[] | Restrict web browsing to ≤5 domains, e.g. `["github.com"]` |
| `thinking` | `low` \| `medium` \| `high` | Reasoning effort, default `low` |

`grok_collections` arguments:

| Argument | Type | Notes |
|---|---|---|
| `query` | string (**required**) | The question to answer from the documents |
| `collection_ids` | string[] | `collection_...` ids; defaults to `GROK_COLLECTION_IDS` |
| `max_results` | integer | Retrieved chunks, 1–50, default 10 |
| `thinking` | `low` \| `medium` \| `high` | Reasoning effort, default `low` |

Create and fill a collection at [console.x.ai](https://console.x.ai) → Collections, then copy its id.
Answers come back with per-document citations.

`grok_mcp_remote` arguments:

| Argument | Type | Notes |
|---|---|---|
| `prompt` | string (**required**) | What you want done |
| `server` | string (**required**) | A label from `GROK_MCP_SERVERS`, or an `https://` MCP endpoint |
| `server_label` | string | Tool-name prefix; derived from the host by default (sanitised to `[A-Za-z0-9_]`) |
| `allowed_tools` | string[] | Restrict Grok to these remote tool names |
| `authorization` | string | Sent as `Authorization: Bearer …` to the MCP server. Prefer `GROK_MCP_SERVER_AUTH` |

```bash
export GROK_MCP_SERVERS="deepwiki=https://mcp.deepwiki.com/mcp"
export GROK_MCP_SERVER_AUTH="..."      # optional, sent to every configured server
```

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `XAI_API_KEY` | — | Required for live calls (`GROK_API_KEY` also accepted) |
| `GROK_MODEL` | `grok-4.7` | Any model id your team can access |
| `GROK_API_BASE` | `https://api.x.ai/v1/responses` | Also point at `https://us.api.x.ai/v1/responses` for US-only inference |
| `GROK_TIMEOUT` | `180` | Seconds per HTTP request |
| `GROK_THINKING` | `low` | Default reasoning effort |
| `GROK_COLLECTION_IDS` | — | Comma-separated default collections for `grok_collections` |
| `GROK_MCP_SERVERS` | — | `label=https://host/mcp,label2=...` remote MCP servers for `grok_mcp_remote` |
| `GROK_MCP_SERVER_AUTH` | — | `Authorization` token for those remote MCP servers |
| `GROK_MCP_STREAM` | — | `0` = disable SSE streaming and progress notifications |
| `GROK_MCP_MOCK` | — | `1` = never touch the network |
| `GROK_MCP_NO_CACHE` | — | `1` = disable the response cache |
| `GROK_MCP_CACHE_TTL` | `900` | Cache TTL in seconds |
| `GROK_MCP_CACHE_DIR` | `~/.cache/grok-mcp` | Cache location |

## What it costs

You pay xAI per token **plus** per tool invocation ([pricing](https://docs.grok.com/developers/pricing)):
Web Search is $5 / 1k calls, X Search $5 / 1k posts and $10 / 1k profiles fetched, Collections Search $2.50 / 1k calls, on top of
`grok-4.7` tokens ($2 in / $6 out per 1M). Because X Search bills per post returned, a vague query
is more expensive than a narrow one — which is why `only_from`, `domains` and the date window exist,
and why every reply reports the exact cost (`usage.cost_in_usd_ticks`).

Typical call in the wild: **$0.002–$0.01**.

## Design notes

- **stdlib only.** The official MCP Python SDK is a fine dependency, but a single-file server can be
  vendored into a repo, audited in one read, and started in ~40 ms. The protocol surface an MCP
  server actually needs (`initialize`, `tools/list`, `tools/call`, `ping`, notifications) is small.
- **Newline-delimited JSON on stdio**, logs on stderr only — never pollute the JSON-RPC channel.
- **Tool errors are results, not crashes**: a bad argument returns `isError: true` with a hint, so
  the agent can self-correct instead of losing the whole session.
- **Retries** with backoff on 429/5xx, honouring the server's error text.
- **Bidirectional MCP.** `grok_mcp_remote` hands xAI a `type: "mcp"` tool pointing at someone else's
  server, so Grok becomes an MCP *client* too. xAI notes `require_approval` is not supported, so the
  server is trusted by URL — which is why the label is sanitised before it becomes a tool prefix.
- **Progress, not a spinner.** MCP lets a tool call report progress through a `progressToken` the
  client passes in `_meta`. We stream the Responses API, translate SSE deltas into throttled
  `notifications/progress` frames (max 2/s), and fall back to a plain request if the proxy in front
  of you buffers SSE.
- **Prompt cache friendly**: `store: false` (xAI stores responses 30 days by default), and results
  are cached locally, so repeated agent loops do not re-pay for the same search.

## Tests

```bash
python3 -m unittest discover -s tests -v   # 23 tests, no API key needed
```

Covers the handshake, tool schemas, argument validation (bad dates, 21 handles, conflicting handle
filters, missing collection ids), citation + cost rendering, unknown tools/methods, parse errors, the
cache path, and — most importantly — a real end-to-end SSE test: a fake `/v1/responses` server streams
deltas, and the suite asserts that both the rendered answer and the `notifications/progress` frames
come out the other end. Everything else is exercised in mock mode.

## Limitations / roadmap

- [ ] `from_date` / `to_date` reach `x_search` only (the web tool takes no date bounds) — for web-only
      date windows the window is also stated in the prompt.
- [x] Streaming + `notifications/progress` (v0.2.0) — SSE deltas are consumed, the completed response is rendered.
- [x] `grok_collections` RAG over xAI Collections (v0.2.0).
- [x] Remote MCP passthrough: Grok calls *your* MCP servers (v0.3.0, [docs](https://docs.grok.com/developers/tools/remote-mcp)).

## 中文说明

给 Claude Code / Cursor / Codex 这类编程 agent 接上 Grok 4.7 的实时联网能力（0.2 起还支持查你自己的
私有文档集合做 RAG，长搜索会推送进度而不是假死）：`web_search` 加
`x_search`（X 平台的实时数据是别家模型没有的），单文件、零依赖。每次调用都会在回复末尾报出
花费和 token 用量；同一个问题 15 分钟内重复问不会重复计费。

```bash
export XAI_API_KEY=xai-...
python3 grok_mcp.py --print-config   # 打印客户端配置片段
python3 grok_mcp.py --doctor         # 体检
GROK_MCP_MOCK=1 python3 grok_mcp.py  # 没有 key 也能演示
```

## License

MIT
