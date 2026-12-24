from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lava_mcp import cmdline


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        (["--transport", "streamable-http", "--token", "t"], {}),
        ([], {"LAVA_MCP_TRANSPORT": "streamable-http", "LAVA_TOKEN": "t"}),
    ],
)
def test_http_mode_rejects_server_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    env: dict[str, str],
) -> None:
    # A server-side token in HTTP mode would let a client that sends no
    # X-Lava-Token act as the server's LAVA user, so startup must fail.
    for name in ("LAVA_TOKEN", "LAVA_URL", "LAVA_IDENTITY", "LAVA_MCP_TRANSPORT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(cmdline, "build_server", pytest.fail)
    with pytest.raises(SystemExit) as exc:
        cmdline.main(argv)
    assert exc.value.code == 2
    assert "not allowed in HTTP mode" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("transport", "token"), [("stdio", "tok-a"), ("streamable-http", None)]
)
def test_identity_token_is_only_used_for_stdio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transport: str, token: str | None
) -> None:
    # An identity still gives an HTTP server its URL, but not a token to lend out.
    (tmp_path / "lavacli.yaml").write_text(
        "staging:\n  uri: https://lava.example.com/RPC2\n  token: tok-a\n"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in ("LAVA_TOKEN", "LAVA_URL", "LAVA_IDENTITY", "LAVA_MCP_TRANSPORT"):
        monkeypatch.delenv(name, raising=False)
    built: list[Any] = []

    def fake_build(config: Any) -> None:
        built.append(config)
        raise KeyboardInterrupt  # far enough: don't serve

    monkeypatch.setattr(cmdline, "build_server", fake_build)
    with pytest.raises(KeyboardInterrupt):
        cmdline.main(["-i", "staging", "--transport", transport])
    assert built[0].url == "https://lava.example.com"
    assert built[0].token == token
