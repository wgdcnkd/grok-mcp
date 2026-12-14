# Contributing

Thanks for taking a look. This is a small, deliberately boring codebase: one Python file, standard
library only, no build step.

## Running things

```bash
python3 grok_mcp.py --doctor          # show config
GROK_MCP_MOCK=1 python3 grok_mcp.py   # run the server without a key
python3 -m unittest discover -s tests -v
ruff check .                          # pinned in pyproject.toml
```

You do **not** need an xAI API key to run the test suite: `GROK_MCP_MOCK=1` returns canned
responses, and the streaming test starts its own fake `/v1/responses` server.

## Ground rules

- **No new dependencies.** If a feature seems to need a package, open an issue first and explain why
  the standard library cannot do it.
- **Protocol behaviour is a contract.** The JSON-RPC surface (`initialize`, `tools/list`,
  `tools/call`, `ping`, notifications/progress) and the shape of tool results are what clients see.
  Change them only with a test.
- **Errors are results.** A bad argument should produce `isError: true` with a hint the agent can act
  on — never a crash, never a stack trace on stdout.
- **Logs go to stderr.** stdout is the JSON-RPC channel; one stray print corrupts the session.
- **Keep the cost receipt.** Every rendered answer ends with model / price / tokens / sources. It is
  the reason people trust the tool with an agent loop.

## Sending a PR

1. One topic per PR; a test that fails before your change and passes after.
2. `ruff check .` and the test suite must be green (CI runs both on 3 OSes × 4 Python versions).
3. If you add a tool or an env var, update the tables in `README.md` in the same PR.
