from __future__ import annotations

import pytest

from lava_mcp.cmdline import _apply_identity, _same_instance
from lava_mcp.config import Config, lavacli_identity


@pytest.fixture
def lavacli_yaml(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "lavacli.yaml").write_text(
        "default:\n"
        "  uri: https://lava.example.com/RPC2\n"
        "  username: alice\n"
        "  token: tok-a\n"
        "inline:\n"
        "  uri: https://bob:tok%2Fb@other.example.com:8443/lava/RPC2/\n"
        "anon:\n"
        "  uri: https://lava.example.com/RPC2\n"
    )


def test_identity_with_token_key(lavacli_yaml) -> None:
    assert lavacli_identity("default") == ("https://lava.example.com", "tok-a")


def test_identity_with_token_in_uri(lavacli_yaml) -> None:
    assert lavacli_identity("inline") == (
        "https://other.example.com:8443/lava",
        "tok/b",
    )


def test_identity_without_token(lavacli_yaml) -> None:
    assert lavacli_identity("anon") == ("https://lava.example.com", None)


def test_missing_identity(lavacli_yaml) -> None:
    with pytest.raises(ValueError, match="nope"):
        lavacli_identity("nope")


def test_missing_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    with pytest.raises(ValueError, match="cannot read"):
        lavacli_identity("default")


def test_identity_fills_only_what_is_unset() -> None:
    cfg = Config(url="", token=None)
    _apply_identity(cfg, "https://lava.example.com", "tok-a")
    assert (cfg.url, cfg.token) == ("https://lava.example.com", "tok-a")

    cfg = Config(url="https://lava.example.com/", token="mine")
    _apply_identity(cfg, "https://lava.example.com", "tok-a")
    assert cfg.token == "mine"


def test_identity_token_never_goes_to_another_instance() -> None:
    cfg = Config(url="https://elsewhere.example.com", token=None)
    _apply_identity(cfg, "https://lava.example.com", "tok-a")
    assert cfg.token is None


def test_same_instance_ignores_case_and_trailing_slash() -> None:
    assert _same_instance("https://LAVA.example.com/", "https://lava.example.com")
    assert not _same_instance("https://lava.example.com", "http://lava.example.com")
    assert not _same_instance("https://lava.example.com", "https://lava.example.org")
