"""Protocol-level tests for grok-mcp. Runs the real server over stdio in mock mode.

    python3 -m unittest discover -s tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

    def request(self, method, params=None, collect=None):
        """Send a request and return its response, stashing interim notifications in `collect`."""
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg))
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise AssertionError(f"server closed stdout while handling {method}")
            payload = json.loads(line)
            if payload.get("id") == self._id:
                return payload
            if collect is not None:
                collect.append(payload)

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
        self.assertEqual(names, {"grok_search", "grok_ask", "grok_collections", "grok_mcp_remote", "grok_doctor"})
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

    def test_collections_rag(self):
        resp = self.s.request("tools/call", {
            "name": "grok_collections",
            "arguments": {"query": "what does the contract say about termination",
                          "collection_ids": ["collection_abc123"], "max_results": 5},
        })
        text = resp["result"]["content"][0]["text"]
        self.assertIn("file_search", text)
        self.assertIn("grok_collections ·", text)

    def test_collections_needs_ids(self):
        resp = self.s.request("tools/call", {
            "name": "grok_collections", "arguments": {"query": "anything"},
        })
        result = resp["result"]
        self.assertTrue(result["isError"])
        self.assertIn("GROK_COLLECTION_IDS", result["content"][0]["text"])

    def test_progress_notifications(self):
        notes = []
        resp = self.s.request("tools/call", {
            "name": "grok_search",
            "arguments": {"query": "progress please", "sources": ["web"]},
            "_meta": {"progressToken": "tok-1"},
        }, collect=notes)
        self.assertFalse(resp["result"]["isError"])
        progress_notes = [n for n in notes if n.get("method") == "notifications/progress"]
        self.assertTrue(progress_notes, f"expected progress notifications, got {notes}")
        self.assertEqual(progress_notes[0]["params"]["progressToken"], "tok-1")
        self.assertGreaterEqual(progress_notes[-1]["params"]["progress"], 1)

    def test_no_progress_without_token(self):
        notes = []
        self.s.request("tools/call", {
            "name": "grok_search", "arguments": {"query": "quiet", "sources": ["web"]},
        }, collect=notes)
        self.assertEqual([n for n in notes if n.get("method") == "notifications/progress"], [])

    def test_mcp_remote_url(self):
        resp = self.s.request("tools/call", {
            "name": "grok_mcp_remote",
            "arguments": {"prompt": "what is deepwiki", "server": "https://mcp.deepwiki.com/mcp",
                          "allowed_tools": ["read_wiki_structure"]},
        })
        text = resp["result"]["content"][0]["text"]
        self.assertIn("mcp", text)
        self.assertIn('"server_label": "mcp_deepwiki_com"', text)  # label derived from host, sanitised
        self.assertIn("grok_mcp_remote ·", text)

    def test_mcp_remote_rejects_non_https(self):
        resp = self.s.request("tools/call", {
            "name": "grok_mcp_remote",
            "arguments": {"prompt": "x", "server": "ftp://example.com/mcp"},
        })
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("https://", resp["result"]["content"][0]["text"])

    def test_mcp_remote_requires_server(self):
        resp = self.s.request("tools/call", {
            "name": "grok_mcp_remote", "arguments": {"prompt": "x"},
        })
        self.assertTrue(resp["result"]["isError"])

    def test_doctor(self):
        text = self.s.request("tools/call", {"name": "grok_doctor", "arguments": {}})["result"]["content"][0]["text"]
        self.assertIn("grok-mcp v", text)
        self.assertIn("mock mode:       ON", text)
        self.assertIn("streaming:", text)
        self.assertIn("collections:", text)
        self.assertIn("remote mcp:", text)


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


class FakeSSE(BaseHTTPRequestHandler):
    """Pretends to be /v1/responses with stream=true."""

    protocol_version = "HTTP/1.1"
    response_object = {
        "id": "resp_streamed",
        "object": "response",
        "model": "grok-4.7",
        "status": "completed",
        "output": [{
            "type": "message",
            "role": "assistant",
            "content": [{
                "type": "output_text",
                "text": "streamed answer with citations",
                "annotations": [{"type": "url_citation",
                                 "url": "https://example.com/streamed",
                                 "title": "Streamed source"}],
            }],
        }],
        "usage": {"input_tokens": 11, "output_tokens": 7,
                  "num_sources_used": 1, "cost_in_usd_ticks": 5_000_000},
    }

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        assert body.get("stream") is True, "server should ask for a stream"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for i in range(3):
            event = {"type": "response.output_text.delta", "delta": f"chunk{i}"}
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()
        done = {"type": "response.completed", "response": self.response_object}
        self.wfile.write(f"data: {json.dumps(done)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, *args):
        pass


class TestStreaming(unittest.TestCase):
    def test_sse_streaming_and_progress(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeSSE)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        env = dict(os.environ)
        env.update({
            "GROK_MCP_MOCK": "0",
            "GROK_MCP_QUIET": "1",
            "XAI_API_KEY": "xai-fake-key-for-tests",
            "GROK_API_BASE": f"http://127.0.0.1:{port}/v1/responses",
            "GROK_MCP_NO_CACHE": "1",
            "GROK_MCP_CACHE_DIR": tempfile.mkdtemp(prefix="grok-mcp-stream-"),
        })
        proc = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            def rpc(msg):
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()
                notes = []
                while True:
                    payload = json.loads(proc.stdout.readline())
                    if payload.get("id") == msg["id"]:
                        return payload, notes
                    notes.append(payload)

            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {"protocolVersion": "2025-06-18"}}) + "\n")
            proc.stdin.flush()
            proc.stdout.readline()

            resp, notes = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "grok_search",
                "arguments": {"query": "stream me", "sources": ["web"]},
                "_meta": {"progressToken": "tok-sse"},
            }})
            text = resp["result"]["content"][0]["text"]
            self.assertIn("streamed answer with citations", text)
            self.assertIn("https://example.com/streamed", text)
            self.assertIn("$0.0005", text)
            progress = [n for n in notes if n.get("method") == "notifications/progress"]
            self.assertGreaterEqual(len(progress), 2)
            self.assertTrue(all(p["params"]["progressToken"] == "tok-sse" for p in progress))
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if not stream.closed:
                    stream.close()
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
