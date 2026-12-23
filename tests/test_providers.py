"""Optional loopback providers for portfolio targets and finances."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.test_web import csrf, web_client  # noqa: F401
from tradility import web


@pytest.fixture
def provider():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            seen.append((self.command, self.path, self.headers["X-Tradility-Provider"], body))
            code, data = 200, b'{"ok": true, "targets": {}}'
            if self.path.endswith("/BAD"):
                code, data = 400, b'{"ok": false, "error": "no"}'
            if self.path.endswith("/junk"):
                data = b"<html>"
            self.send_response(code)
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _reply

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()


def test_reads_and_writes_reach_the_configured_provider(web_client, provider):  # noqa: F811
    base, seen = provider
    client, _ = web_client
    client.application.config.update(TARGETS_URL=f"{base}/targets", FINANCES_URL=f"{base}/finances")
    headers = {"X-CSRF-Token": csrf(client)}
    assert client.get("/api/tradility-targets").get_json()["ok"]
    assert client.get("/api/finances/summary").status_code == 200
    saved = client.post("/api/tradility-targets/aapl", json={"target_pct": "5"}, headers=headers)
    assert saved.status_code == 200
    refused = client.post("/api/tradility-targets/BAD", json={}, headers=headers)
    assert refused.status_code == 400 and refused.get_json()["error"] == "no"
    assert [s[:3] for s in seen[:3]] == [
        ("GET", "/targets", "1"),
        ("GET", "/finances", "1"),
        ("POST", "/targets/AAPL", "1"),
    ]
    assert json.loads(seen[2][3]) == {"target_pct": "5"}
    assert client.post("/api/tradility-targets/AAPL", json={}).status_code == 403


def test_a_missing_broken_or_remote_provider(web_client, provider):  # noqa: F811
    client, _ = web_client
    assert client.get("/api/tradility-targets").status_code == 503
    client.application.config["FINANCES_URL"] = f"{provider[0]}/junk"
    assert client.get("/api/finances/summary").status_code == 502
    for url in ("http://example.com/x", "https://127.0.0.1/x", "file:///etc/passwd", ""):
        assert web._provider_url(url) == ""
