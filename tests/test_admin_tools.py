from __future__ import annotations

import asyncio
import hashlib
import json

import pytest
import responses
from mcp.server.mcpserver.exceptions import ToolError

from lava_mcp.config import Config
from lava_mcp.server import build_server

API = "https://x/api/v0.2/"
ADMIN = {"get_admin_file", "set_admin_file", "set_device_health", "set_worker_health"}
DICT = API + "devices/db1/dictionary/"


def _names(**cfg) -> set[str]:
    server = build_server(Config(url="https://x", **cfg))
    return {t.name for t in asyncio.run(server.list_tools())}


def _call(server, name: str, args: dict) -> dict:
    result = asyncio.run(server.call_tool(name, args))
    return json.loads(result.content[0].text)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_admin_tools_are_off_by_default() -> None:
    assert not ADMIN & _names()


def test_admin_tools_need_the_flag_and_write_access() -> None:
    assert ADMIN <= _names(admin_tools=True)
    assert not ADMIN & _names(admin_tools=True, read_only=True)


@responses.activate
def test_get_admin_file_returns_text_and_hash() -> None:
    responses.get(DICT, body="{% extends 'x.jinja2' %}")
    server = build_server(Config(url="https://x", admin_tools=True))
    out = _call(server, "get_admin_file", {"kind": "device_dictionary", "name": "db1"})
    assert out["text"] == "{% extends 'x.jinja2' %}"
    assert out["sha256"] == _sha(out["text"])


@responses.activate
def test_missing_file_is_absent() -> None:
    responses.get(
        DICT,
        status=400,
        body='{"detail": "Device \'db1\' does not have a configuration"}',
    )
    server = build_server(Config(url="https://x", admin_tools=True))
    out = _call(server, "get_admin_file", {"kind": "device_dictionary", "name": "db1"})
    assert out["text"] is None and out["sha256"] == "absent"


@responses.activate
def test_set_admin_file_writes_when_unchanged() -> None:
    responses.get(DICT, body="old")
    post = responses.post(DICT, json={"message": "ok"})
    server = build_server(Config(url="https://x", admin_tools=True))
    out = _call(
        server,
        "set_admin_file",
        {
            "kind": "device_dictionary",
            "name": "db1",
            "content": "new",
            "expected_sha256": _sha("old"),
        },
    )
    assert out["sha256"] == _sha("new") and out["previous_sha256"] == _sha("old")
    assert json.loads(post.calls[0].request.body) == {"dictionary": "new"}


@responses.activate
def test_set_admin_file_refuses_a_blind_overwrite() -> None:
    responses.get(DICT, body="edited by someone else")
    post = responses.post(DICT, json={"message": "ok"})
    server = build_server(Config(url="https://x", admin_tools=True))
    with pytest.raises(ToolError, match="changed since it was read"):
        asyncio.run(
            server.call_tool(
                "set_admin_file",
                {
                    "kind": "device_dictionary",
                    "name": "db1",
                    "content": "new",
                    "expected_sha256": _sha("old"),
                },
            )
        )
    assert post.call_count == 0


@responses.activate
def test_unknown_kind_and_bad_names_are_refused() -> None:
    server = build_server(Config(url="https://x", admin_tools=True))
    for args in (
        {"kind": "nope", "name": "db1"},
        {"kind": "worker_env", "name": "../x"},
    ):
        with pytest.raises(ToolError):
            asyncio.run(server.call_tool("get_admin_file", args))
    assert not responses.calls


@responses.activate
def test_set_device_health_posts_reason() -> None:
    post = responses.post(API + "devices/db1/set_health/", json={"message": "ok"})
    server = build_server(Config(url="https://x", admin_tools=True))
    _call(
        server,
        "set_device_health",
        {"hostname": "db1", "health": "Maintenance", "reason": "cable swap"},
    )
    assert json.loads(post.calls[0].request.body) == {
        "health": "Maintenance",
        "reason": "cable swap",
    }
