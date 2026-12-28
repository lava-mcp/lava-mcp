from __future__ import annotations

import json

import pytest
import responses
from starlette.testclient import TestClient

from lava_mcp.config import Config
from lava_mcp.server import build_http_app, build_server

LAVA = "https://lava.example.com/api/v0.2/"
ACCEPT = {"Accept": "application/json, text/event-stream"}


def _rpc(client: TestClient, method: str, params: dict, headers: dict, rid=1):
    body = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        body["id"] = rid
    return client.post("/mcp", json=body, headers={**ACCEPT, **headers})


@pytest.mark.parametrize("stateless", [False, True])
@responses.activate
def test_tools_see_the_callers_token_header(stateless: bool) -> None:
    responses.get(LAVA + "system/whoami/", json={"user": "alice"})
    cfg = Config(
        url="https://lava.example.com",
        host="0.0.0.0",
        stateless_http=stateless,
    )
    app = build_http_app(build_server(cfg), cfg)
    with TestClient(app) as client:
        r = _rpc(
            client,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
            {},
        )
        assert r.status_code == 200, r.text
        headers = {"X-Lava-Token": "alice-token"}
        sid = r.headers.get("mcp-session-id")
        if sid:
            headers["mcp-session-id"] = sid
        _rpc(client, "notifications/initialized", {}, headers, rid=None)
        r = _rpc(client, "tools/call", {"name": "whoami", "arguments": {}}, headers, 2)
        assert r.status_code == 200, r.text
        text = r.json()["result"]["content"][0]["text"]
    assert json.loads(text) == {"user": "alice"}
    lava_calls = [c for c in responses.calls if c.request.url.startswith(LAVA)]
    assert lava_calls[-1].request.headers["Authorization"] == "Token alice-token"


@responses.activate
def test_a_client_without_a_token_does_not_get_the_servers() -> None:
    responses.get(LAVA + "system/whoami/", json={"user": ""})
    cfg = Config(
        url="https://lava.example.com",
        token="server-token",
        transport="streamable-http",
        host="0.0.0.0",
        stateless_http=True,
    )
    with TestClient(build_http_app(build_server(cfg), cfg)) as client:
        r = _rpc(client, "tools/call", {"name": "whoami", "arguments": {}}, {})
        assert r.status_code == 200, r.text
    lava_calls = [c for c in responses.calls if c.request.url.startswith(LAVA)]
    assert lava_calls
    assert all("Authorization" not in c.request.headers for c in lava_calls)
