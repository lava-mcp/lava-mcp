from __future__ import annotations

import asyncio

import pytest

from lava_mcp.config import Config
from lava_mcp.prompts import PREAMBLE
from lava_mcp.server import build_server

_ALWAYS = {
    "triage_job",
    "compare_jobs",
    "board_health",
    "lab_health",
    "choose_boot_template",
    "verify_build",
}


def _prompt_names(cfg: Config) -> set[str]:
    server = build_server(cfg)
    return {p.name for p in asyncio.run(server.list_prompts())}


def _render(cfg: Config, name: str, args: dict[str, str]) -> str:
    server = build_server(cfg)
    result = asyncio.run(server.get_prompt(name, args))
    assert len(result.messages) == 1
    assert result.messages[0].role == "user"
    return result.messages[0].content.text


def test_prompts_are_listed() -> None:
    assert _prompt_names(Config(url="https://x")) == _ALWAYS


def test_board_session_prompt_needs_the_gateway() -> None:
    names = _prompt_names(Config(url="https://x", gateway_enabled=True))
    assert names == _ALWAYS | {"board_session"}
    read_only = Config(url="https://x", gateway_enabled=True, read_only=True)
    assert "board_session" not in _prompt_names(read_only)


def test_prompts_carry_titles_and_arguments() -> None:
    server = build_server(Config(url="https://x"))
    prompts = {p.name: p for p in asyncio.run(server.list_prompts())}
    assert prompts["triage_job"].title
    args = {a.name: a.required for a in prompts["compare_jobs"].arguments}
    assert args == {"good_job_id": True, "bad_job_id": True}
    args = {a.name: a.required for a in prompts["lab_health"].arguments}
    assert args == {"device_type": False, "hours": False}


@pytest.mark.parametrize(
    ("name", "args", "expected"),
    [
        ("triage_job", {"job_id": "123"}, "Triage LAVA job 123."),
        (
            "compare_jobs",
            {"good_job_id": "1", "bad_job_id": "2"},
            "Compare LAVA jobs 1 (good) and 2 (bad).",
        ),
        (
            "board_health",
            {"device": "rb1-08"},
            "Check the health of LAVA board rb1-08.",
        ),
        ("board_health", {"device_type": "rb1"}, "device type rb1"),
        ("lab_health", {}, "Summarise LAVA lab health over the last 24 hours."),
        (
            "lab_health",
            {"device_type": "rb1", "hours": "6"},
            "lab health for device type rb1 over the last 6 hours.",
        ),
        ("choose_boot_template", {"device_type": "rb1"}, "for device type rb1."),
        ("verify_build", {"job_id": "9", "expected": "6.18.0"}, "identities: 6.18.0,"),
    ],
)
def test_prompts_render(name: str, args: dict[str, str], expected: str) -> None:
    text = _render(Config(url="https://x"), name, args)
    assert text.startswith(PREAMBLE)
    assert expected in text
    assert "{" not in text.replace("{{", "")


def test_choose_boot_template_mentions_lava_job_end() -> None:
    text = _render(
        Config(url="https://x"), "choose_boot_template", {"device_type": "rb1"}
    )
    assert "lava_dispatcher/lava_test_shell/lava-job-end" in text
    assert "refused in multinode" in text


def test_board_session_prompt_renders() -> None:
    cfg = Config(url="https://x", gateway_enabled=True)
    text = _render(cfg, "board_session", {"device_type": "rb1", "console": "true"})
    assert "on a free rb1 board. The serial console is wanted too." in text
    assert "headers: {Authorization: <token NAME>}" in text


def test_board_health_needs_a_target() -> None:
    server = build_server(Config(url="https://x"))
    with pytest.raises(ValueError):
        asyncio.run(server.get_prompt("board_health", {}))
