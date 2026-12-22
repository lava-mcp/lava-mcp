"""End to end: ``lavacli -i <identity> lava-mcp`` over stdio against a stub LAVA.

Runs only where a lavacli with the ``lavacli.commands`` hook is installed (the
lavacli-tip CI job); elsewhere it is skipped.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

# the lavacli-tip CI job sets this, so a lavacli without the hook fails there
_REQUIRED = os.environ.get("LAVA_MCP_REQUIRE_LAVACLI") == "1"
try:
    import lavacli
except ImportError:
    lavacli = None
if (
    lavacli is None
    or not hasattr(lavacli, "load_commands")
    or not shutil.which("lavacli")
):
    if _REQUIRED:
        raise RuntimeError("lavacli with the lavacli.commands hook is not installed")
    pytest.skip("lavacli has no lavacli.commands hook", allow_module_level=True)

_VERSION_REPLY = (
    "<?xml version='1.0'?><methodResponse><params><param>"
    "<value><string>2026.10</string></value>"
    "</param></params></methodResponse>"
)


class _StubLava(BaseHTTPRequestHandler):
    """Answers lavacli's XML-RPC version check and lava-mcp's REST calls."""

    def do_POST(self) -> None:
        """XML-RPC: only system.version, which lavacli asks before any command."""
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        self._reply(200, "text/xml", _VERSION_REPLY)

    def do_GET(self) -> None:
        """REST: a version, a user and empty lists are enough to start."""
        if self.path.startswith("/api/v0.2/system/version/"):
            body: Any = {"version": "2026.10"}
        elif self.path.startswith("/api/v0.2/system/whoami/"):
            body = {"user": "ci"}
        else:
            body = {"count": 0, "next": None, "previous": None, "results": []}
        self._reply(200, "application/json", json.dumps(body))

    def _reply(self, status: int, kind: str, body: str) -> None:
        """Send one response."""
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Keep the stub quiet."""


@pytest.fixture
def stub_lava() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubLava)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _request(rid: int, method: str, params: dict | None = None) -> str:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
    message["params"] = params or {}
    return json.dumps(message) + "\n"


def test_lavacli_runs_lava_mcp_over_stdio(stub_lava: str, tmp_path: Path) -> None:
    (tmp_path / "lavacli.yaml").write_text(
        f"ci:\n  uri: {stub_lava}/RPC2\n  username: ci\n  token: not-a-real-token\n"
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("LAVA_", "LAVA_MCP_"))
    }
    env["XDG_CONFIG_HOME"] = str(tmp_path)
    env["LAVA_SOURCE_REPO"] = ""
    stdin = (
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "ci", "version": "0"},
            },
        )
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + _request(2, "tools/list")
    )
    proc = subprocess.Popen(
        ["lavacli", "-i", "ci", "lava-mcp", "--read-only"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    replies: dict[int, Any] = {}
    lines: list[str] = []
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(stdin)
    proc.stdin.flush()
    for line in proc.stdout:
        lines.append(line)
        message = json.loads(line)
        assert message.get("jsonrpc") == "2.0", line
        if "id" in message:
            replies[message["id"]] = message
        if 2 in replies:
            break
    proc.stdin.close()
    lines.extend(proc.stdout)
    rc = proc.wait(timeout=30)
    stderr = proc.stderr.read() if proc.stderr else ""
    for line in lines:
        assert json.loads(line).get("jsonrpc") == "2.0", line
    assert rc == 0, stderr
    assert replies[1]["result"]["serverInfo"]["name"] == "lava"
    tools = {tool["name"] for tool in replies[2]["result"]["tools"]}
    assert "list_devices" in tools
    assert "submit_job" not in tools  # --read-only
