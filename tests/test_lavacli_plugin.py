from __future__ import annotations

import argparse

from lava_mcp import lavacli_plugin


def _run(monkeypatch, config: dict, *argv: str) -> object:
    """Call handle() as lavacli would, capturing the server config it builds."""
    built = {}

    class FakeServer:
        def run(self, transport):
            """Record the transport instead of serving."""
            built["transport"] = transport

    def fake_build(cfg):
        """Record the config instead of building a server."""
        built["config"] = cfg
        return FakeServer()

    monkeypatch.setenv("LAVA_URL", "https://elsewhere.example.org")
    monkeypatch.setenv("LAVA_TOKEN", "env-token")
    monkeypatch.setattr(lavacli_plugin, "build_server", fake_build)
    parser = argparse.ArgumentParser()
    lavacli_plugin.configure_parser(parser, None)
    options = parser.parse_args(argv)
    options.uri = config.get("uri")
    assert lavacli_plugin.handle(object(), options, config) == 0
    assert built["transport"] == "stdio"
    return built["config"]


def test_help_string() -> None:
    assert "lava-mcp" in lavacli_plugin.help_string()


def test_identity_picks_the_instance_and_token(monkeypatch) -> None:
    cfg = _run(
        monkeypatch,
        {"uri": "https://lava.example.com/RPC2", "username": "a", "token": "fake"},
    )
    assert cfg.url == "https://lava.example.com"
    assert cfg.token == "fake"
    assert not cfg.read_only and not cfg.admin_tools


def test_token_in_the_uri_and_flags(monkeypatch) -> None:
    cfg = _run(
        monkeypatch,
        {"uri": "https://a:fake@lava.example.com/RPC2"},
        "--read-only",
        "--admin-tools",
    )
    assert cfg.url == "https://lava.example.com" and cfg.token == "fake"
    assert cfg.read_only and cfg.admin_tools
