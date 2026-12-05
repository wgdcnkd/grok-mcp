"""Protocol-level tests for grok-mcp. Runs the real server over stdio in mock mode.

    python3 -m unittest discover -s tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "grok_mcp.py"


class Server:
    """Minimal MCP stdio client."""

    def __init__(self):
        env = dict(os.environ)
        env["GROK_MCP_MOCK"] = "1"
        env["GROK_MCP_NO_CACHE"] = "1" if os.environ.get("NO_CACHE") else env.get("GROK_MCP_NO_CACHE", "")
        env["GROK_MCP_CACHE_DIR"] = tempfile.mkdtemp(prefix="grok-mcp-test-")
        env["GROK_MCP_QUIET"] = "1"
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self._id = 0

    def send_raw(self, payload):
        self.proc.stdin.write(payload + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None):
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg))
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(f"server closed stdout while handling {method}")
        return json.loads(line)

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg))

    def close(self):
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        self.proc.wait(timeout=10)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream and not stream.closed:
                stream.close()


class TestProtocol(unittest.TestCase):
    def setUp(self):
        self.s = Server()
        self.s.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "unit-test", "version": "1.0"},
        })
        self.s.notify("notifications/initialized")

    def tearDown(self):
        self.s.close()

    def test_initialize(self):
        s = Server()
        try:
            resp = s.request("initialize", {"protocolVersion": "2025-06-18"})
            self.assertIn("result", resp)
            self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")
            self.assertEqual(resp["result"]["serverInfo"]["name"], "grok-mcp")
            self.assertIn("tools", resp["result"]["capabilities"])
        finally:
            s.close()

    def test_ping(self):
        self.assertEqual(self.s.request("ping")["result"], {})

    def test_tools_list(self):
        tools = self.s.request("tools/list")["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(names, {"grok_search", "grok_ask", "grok_doctor"})
        for tool in tools:
            self.assertIn("description", tool)
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIn("properties", schema)

    def test_search_mock_call(self):
        resp = self.s.request("tools/call", {
            "name": "grok_search",
            "arguments": {"query": "what shipped in grok 4.7"},
        })
        result = resp["result"]
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        self.assertIn("MOCK RESPONSE", text)
        self.assertIn("x_search", text)      # tools reached the payload
        self.assertIn("Sources:", text)      # citations rendered
        self.assertIn("https://docs.grok.com", text)
        self.assertIn("grok_search ·", text)  # cost footer

    def test_ask_has_no_tools(self):
        resp = self.s.request("tools/call", {
            "name": "grok_ask",
            "arguments": {"prompt": "say hi"},
        })
        text = resp["result"]["content"][0]["text"]
        self.assertIn("tools=none", text)

    def test_source_filtering_and_domains(self):
        resp = self.s.request("tools/call", {
            "name": "grok_search",
            "arguments": {
                "query": "pr review bots",
                "sources": ["web"],
                "domains": ["github.com"],
            },
        })
        text = resp["result"]["content"][0]["text"]
        self.assertIn("web_search", text)
        self.assertNotIn("x_search", text)

    def test_missing_required_arg(self):
        resp = self.s.request("tools/call", {"name": "grok_search", "arguments": {}})
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("query", resp["result"]["content"][0]["text"])

    def test_conflicting_handles_rejected(self):
        resp = self.s.request("tools/call", {
            "name": "grok_search",
            "arguments": {"query": "x", "only_from": ["a"], "exclude": ["b"]},
        })
        self.assertTrue(resp["result"]["isError"])

    def test_bad_date_rejected(self):
        resp = self.s.request("tools/call", {
            "name": "grok_search",
            "arguments": {"query": "x", "from_date": "2026/01/01"},
        })
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("YYYY-MM-DD", resp["result"]["content"][0]["text"])

    def test_too_many_handles(self):
        resp = self.s.request("tools/call", {
            "name": "grok_search",
            "arguments": {"query": "x", "only_from": [f"h{i}" for i in range(21)]},
        })
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("at most 20", resp["result"]["content"][0]["text"])

    def test_unknown_tool(self):
        resp = self.s.request("tools/call", {"name": "nope", "arguments": {}})
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("Unknown tool", resp["result"]["content"][0]["text"])

    def test_unknown_method(self):
        resp = self.s.request("nonexistent/method")
        self.assertEqual(resp["error"]["code"], -32601)

    def test_parse_error_is_reported(self):
        self.s.send_raw("{not json")
        resp = json.loads(self.s.proc.stdout.readline())
        self.assertEqual(resp["error"]["code"], -32700)

    def test_doctor(self):
        text = self.s.request("tools/call", {"name": "grok_doctor", "arguments": {}})["result"]["content"][0]["text"]
        self.assertIn("grok-mcp v", text)
        self.assertIn("mock mode:       ON", text)


class TestCache(unittest.TestCase):
    def test_second_call_is_cached(self):
        env = dict(os.environ)
        env.update({"GROK_MCP_MOCK": "1", "GROK_MCP_QUIET": "1",
                    "GROK_MCP_CACHE_DIR": tempfile.mkdtemp(prefix="grok-mcp-cache-test-")})
        env.pop("GROK_MCP_NO_CACHE", None)
        proc = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            def call(i):
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                             "params": {"name": "grok_ask",
                                                        "arguments": {"prompt": "cache me"}}}) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())["result"]["content"][0]["text"]

            first, second = call(1), call(2)
            self.assertNotIn("cached", first)
            self.assertIn("cached", second)
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if not stream.closed:
                    stream.close()


if __name__ == "__main__":
    unittest.main()
