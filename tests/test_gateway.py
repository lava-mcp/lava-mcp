from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import asyncssh
import pytest
import responses
import yaml
from mcp.server.mcpserver.exceptions import ToolError

from lava_mcp import server as lava_server
from lava_mcp.config import Config
from lava_mcp.gateway import (
    Gateway,
    GatewayError,
    SessionManager,
    _GatewaySSHServer,
    forwarded_client_ip,
    free_port,
    generate_keypair,
    ip_allowed,
    parse_networks,
)
from lava_mcp.jobs import (
    build_downloads_action,
    build_interactive_job,
    download_label,
)
from lava_mcp.server import build_server

# The ProxyCommand is now the python3 + websockets relay (lava-ws-proxy), so we need
# ssh and the websockets package rather than the websocat binary.
_HAS_WS_CLIENT = bool(shutil.which("ssh") and importlib.util.find_spec("websockets"))
_HAS_UVICORN = importlib.util.find_spec("uvicorn") is not None


class _FakeConn:
    """Minimal stand-in for an asyncssh connection for the IP-allowlist tests."""

    def __init__(self, peer: tuple[str, int] | None) -> None:
        self._peer = peer
        self.closed = False

    def get_extra_info(self, key: str) -> Any:
        return self._peer if key == "peername" else None

    def close(self) -> None:
        self.closed = True


def test_generate_keypair() -> None:
    private, public = generate_keypair()
    assert "PRIVATE KEY" in private
    assert public.startswith("ssh-ed25519 ")


def test_session_manager_create_get_remove() -> None:
    mgr = SessionManager()
    s = mgr.create(device_type="qcs6490")
    assert s.session_id.startswith("s-")
    assert s.reverse_port > 0
    assert s.public_key.startswith("ssh-ed25519 ")
    assert mgr.get(s.session_id) is s
    assert "private_key" not in s.public_view()  # never leak the key
    assert mgr.remove(s.session_id) is s
    assert mgr.get(s.session_id) is None


def test_build_interactive_job_carries_session_params() -> None:
    cfg = Config(
        url="https://lava.example.com",
        gateway_port=2222,
        gateway_advertise_host="gw.example.com",
        gateway_ws_url="wss://gw.example.com/gateway-ssh",
    )
    session = SessionManager().create(device_type="qcs6490")
    job = yaml.safe_load(
        build_interactive_job(cfg, session, device_type="qcs6490", tags=["wifi"])
    )
    assert job["device_type"] == "qcs6490"
    # user tags are preserved and the remote-access tag is pinned on
    assert job["tags"] == ["wifi", "allow-remote-access"]
    test_action = job["actions"][0]["test"]
    assert test_action["docker"]["image"] == cfg.interactive_image
    # session may run the device's LAVA commands (power_on/off/hard_reset/...) via relay
    assert test_action["device_commands"] is True
    definition = test_action["definitions"][0]
    assert definition["repository"] == cfg.interactive_repo
    assert definition["path"] == cfg.interactive_path
    params = definition["parameters"]
    assert params["SESSION_ID"] == session.session_id
    assert params["REVERSE_PORT"] == str(session.reverse_port)
    assert params["GATEWAY_HOST"] == "gw.example.com"
    # WebSocket-only: no direct-dial port is advertised, only the wss:// URL
    assert "GATEWAY_PORT" not in params
    assert params["GATEWAY_WS_URL"] == "wss://gw.example.com/gateway-ssh"
    assert params["SESSION_PUBLIC_KEY"] == session.public_key


def test_build_interactive_job_pins_device() -> None:
    cfg = Config(url="https://x", gateway_ws_url="wss://gw.example.com/gateway-ssh")
    session = SessionManager().create(device_type="qcs6490")
    job = yaml.safe_load(
        build_interactive_job(cfg, session, device_type="qcs6490", device="rb3g2-01")
    )
    assert job["device"] == "rb3g2-01"
    assert job["device_type"] == "qcs6490"
    # the remote-access tag stays, so LAVA itself still enforces the opt-in
    assert job["tags"] == ["allow-remote-access"]
    unpinned = yaml.safe_load(
        build_interactive_job(cfg, session, device_type="qcs6490")
    )
    assert "device" not in unpinned


def test_build_interactive_job_with_console_adds_proxy_but_no_ser2net_endpoint() -> (
    None
):
    cfg = Config(
        url="https://lava.example.com",
        gateway_advertise_host="gw.example.com",
        gateway_ws_url="wss://gw.example.com/gateway-ssh",
    )
    mgr = SessionManager()
    session = mgr.create(device_type="qcs6490")
    console = mgr.create(device_type="qcs6490", kind="console")
    job = yaml.safe_load(
        build_interactive_job(
            cfg, session, device_type="qcs6490", console_session=console
        )
    )
    # the ser2net-proxy is the FIRST action so it watches from the start
    services = job["actions"][0]["test"]
    assert services["namespace"] == "console"
    assert services["services"][0]["name"] == "ser2net-proxy"
    # LAVA forbids the reserved 'common' namespace beside a named one, so the board
    # action must also be namespaced (not left to default to 'common').
    board = job["actions"][1]["test"]
    assert board["namespace"] == "board"
    namespaces = [a["test"].get("namespace") for a in job["actions"]]
    assert "common" not in namespaces and None not in namespaces
    env = job["environment"]
    # the per-board endpoint is NOT baked in — it is pushed at runtime via SETPORT
    assert "SER2NET_HOST" not in env
    assert "SER2NET_PORT" not in env
    # but the network, writable-from-start sentinel, and console dial-out ARE present
    assert env["SER2NET_NETWORK"] == "lava-dispatcher_default"
    assert env["CONSOLE_READY_SENTINEL"] == ""  # board session: writable from start
    assert env["SESSION_ID"] == console.session_id
    assert env["REVERSE_PORT"] == str(console.reverse_port)
    assert env["GATEWAY_WS_URL"] == "wss://gw.example.com/gateway-ssh"
    assert "SESSION_PRIVATE_KEY_B64" in env


def test_build_interactive_job_pins_revision_and_proxy_tag_when_ref_set() -> None:
    cfg = Config(
        url="https://lava.example.com",
        gateway_advertise_host="gw.example.com",
        gateway_ws_url="wss://gw.example.com/gateway-ssh",
        interactive_ref="0.9",
    )
    mgr = SessionManager()
    session = mgr.create(device_type="qcs6490")
    console = mgr.create(device_type="qcs6490", kind="console")
    job = yaml.safe_load(
        build_interactive_job(
            cfg, session, device_type="qcs6490", console_session=console
        )
    )
    # board test definition pinned to the deployment version
    board = next(
        a["test"] for a in job["actions"] if a["test"].get("namespace") == "board"
    )
    assert board["definitions"][0]["revision"] == "0.9"
    # ser2net-proxy services compose pinned too
    console_action = next(
        a["test"] for a in job["actions"] if a["test"].get("namespace") == "console"
    )
    assert console_action["services"][0]["revision"] == "0.9"
    # and the proxy image tag is injected so the compose pulls the matching image
    assert job["environment"]["SER2NET_PROXY_TAG"] == "0.9"


def test_build_interactive_job_no_revision_when_ref_unset() -> None:
    cfg = Config(url="https://lava.example.com")  # interactive_ref defaults to ""
    session = SessionManager().create(device_type="qcs6490")
    job = yaml.safe_load(build_interactive_job(cfg, session, device_type="qcs6490"))
    # unpinned: no revision key, so LAVA fetches the repo's default branch
    assert "revision" not in job["actions"][0]["test"]["definitions"][0]


def test_from_env_pins_interactive_assets_to_server_version(monkeypatch) -> None:
    # A versioned container pins its interactive assets to its own version, with no
    # asset config in the environment.
    import lava_mcp.config as config_mod

    monkeypatch.setattr(config_mod, "server_version", lambda: "0.9")
    for var in (
        "LAVA_MCP_INTERACTIVE_REF",
        "LAVA_MCP_INTERACTIVE_IMAGE",
        "LAVA_MCP_INTERACTIVE_TAG",
        "LAVA_MCP_BUILD_COMMIT",
    ):
        monkeypatch.delenv(var, raising=False)
    cfg = Config.from_env()
    assert cfg.interactive_ref == "0.9"
    assert cfg.interactive_image == "ghcr.io/lava-mcp/lava-mcp/interactive:0.9"
    # explicit env still overrides the derived default
    monkeypatch.setenv("LAVA_MCP_INTERACTIVE_REF", "edge")
    assert Config.from_env().interactive_ref == "edge"


def test_from_env_pins_interactive_assets_to_build_commit(monkeypatch) -> None:
    # A master build pins its jobs to its own commit, not the unchanging package version.
    import lava_mcp.config as config_mod

    monkeypatch.setattr(config_mod, "server_version", lambda: "1.0a1")
    for var in (
        "LAVA_MCP_INTERACTIVE_REF",
        "LAVA_MCP_INTERACTIVE_IMAGE",
        "LAVA_MCP_INTERACTIVE_TAG",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LAVA_MCP_BUILD_COMMIT", "abc123")
    cfg = Config.from_env()
    assert cfg.interactive_ref == "abc123"
    assert cfg.interactive_tag == "sha-abc123"
    assert cfg.interactive_image == "ghcr.io/lava-mcp/lava-mcp/interactive:sha-abc123"
    cfg.gateway_ws_url = "wss://gw.example.com/gateway-ssh"
    mgr = SessionManager()
    job = yaml.safe_load(
        build_interactive_job(
            cfg,
            mgr.create(device_type="qcs6490"),
            device_type="qcs6490",
            console_session=mgr.create(device_type="qcs6490", kind="console"),
        )
    )
    assert job["environment"]["SER2NET_PROXY_TAG"] == "sha-abc123"
    board = next(
        a["test"] for a in job["actions"] if a["test"].get("namespace") == "board"
    )
    assert board["definitions"][0]["revision"] == "abc123"
    assert board["docker"]["image"].endswith(":sha-abc123")
    # an explicit empty ref unpins everything, as before
    monkeypatch.setenv("LAVA_MCP_INTERACTIVE_REF", "")
    cfg = Config.from_env()
    assert (cfg.interactive_ref, cfg.interactive_tag) == ("", "")
    assert cfg.interactive_image.endswith("/interactive:latest")


def test_from_env_unpinned_when_version_unknown(monkeypatch) -> None:
    import lava_mcp.config as config_mod

    monkeypatch.setattr(config_mod, "server_version", lambda: "")
    for var in (
        "LAVA_MCP_INTERACTIVE_REF",
        "LAVA_MCP_INTERACTIVE_IMAGE",
        "LAVA_MCP_INTERACTIVE_TAG",
        "LAVA_MCP_BUILD_COMMIT",
    ):
        monkeypatch.delenv(var, raising=False)
    cfg = Config.from_env()
    assert cfg.interactive_ref == ""  # unpinned (dev checkout)
    assert cfg.interactive_image.endswith("/interactive:latest")


def test_download_label_and_action() -> None:
    assert download_label("https://h/x/boot.img.gz") == "boot.img.gz"
    assert download_label("https://h/x/f.bin?sig=abc") == "f.bin"
    assert download_label("https://h/weird name!.bin", 2) == "weird_name_.bin"
    assert download_label("https://h/dir/", 3) == "dir"  # trailing slash stripped
    assert download_label("https://h/@@@", 4) == "dl4"  # empty after sanitizing
    action = build_downloads_action(
        [
            {"url": "https://h/a/boot.img.gz", "headers": {"Authorization": "tok-a"}},
            {"url": "https://h/b/rootfs.tar"},
        ],
        namespace="board",
        timeout_minutes=15,
    )
    dep = action["deploy"]
    assert dep["to"] == "downloads" and dep["namespace"] == "board"
    imgs = dep["images"]
    assert imgs["boot.img.gz"] == {
        "url": "https://h/a/boot.img.gz",
        "headers": {"Authorization": "tok-a"},
    }
    # no headers -> no headers key
    assert imgs["rootfs.tar"] == {"url": "https://h/b/rootfs.tar"}


def test_build_interactive_job_with_downloads_stages_via_deploy_namespace() -> None:
    cfg = Config(url="https://lava.example.com")
    session = SessionManager().create(device_type="qcs6490")
    job = yaml.safe_load(
        build_interactive_job(
            cfg,
            session,
            device_type="qcs6490",
            downloads=[{"url": "https://h/a/k.img", "headers": {"X-Tok": "n"}}],
        )
    )
    # a downloads deploy runs before the board test action, both in 'board' namespace
    assert job["actions"][0]["deploy"]["to"] == "downloads"
    assert job["actions"][0]["deploy"]["namespace"] == "board"
    assert job["actions"][0]["deploy"]["images"]["k.img"]["headers"] == {"X-Tok": "n"}
    assert job["actions"][1]["test"]["namespace"] == "board"
    # no reserved 'common' left beside the named namespaces
    kinds = [next(iter(a)) for a in job["actions"]]
    assert kinds == ["deploy", "test"]
    namespaces = [a[k].get("namespace") for a, k in zip(job["actions"], kinds)]
    assert "common" not in namespaces and None not in namespaces


def test_build_interactive_job_console_and_downloads_order_and_namespaces() -> None:
    cfg = Config(
        url="https://lava.example.com",
        gateway_advertise_host="gw.example.com",
        gateway_ws_url="wss://gw.example.com/gateway-ssh",
    )
    mgr = SessionManager()
    session = mgr.create(device_type="qcs6490")
    console = mgr.create(device_type="qcs6490", kind="console")
    job = yaml.safe_load(
        build_interactive_job(
            cfg,
            session,
            device_type="qcs6490",
            console_session=console,
            downloads=[{"url": "https://h/a/k.img"}],
        )
    )
    # order: console proxy, downloads, board — namespaces console / board / board
    assert job["actions"][0]["test"]["namespace"] == "console"
    assert job["actions"][1]["deploy"]["namespace"] == "board"
    assert job["actions"][2]["test"]["namespace"] == "board"


def test_set_console_target_stores_target_when_not_connected() -> None:
    gw = Gateway(Config(url="https://lava.example.com"))
    session = gw.manager.create(device_type="qcs6490", kind="console")
    # not connected and no gateway loop running -> nothing delivered, but stored so a
    # later attach can re-push it
    assert gw.set_console_target(session.session_id, "ser2net", "7095") is False
    assert session.console_target == ("ser2net", "7095")


def test_build_interactive_job_pins_remote_access_tag_without_user_tags() -> None:
    cfg = Config(url="https://lava.example.com")
    session = SessionManager().create(device_type="qcs6490")
    job = yaml.safe_load(build_interactive_job(cfg, session, device_type="qcs6490"))
    assert job["tags"] == ["allow-remote-access"]


def test_build_interactive_job_tag_gate_can_be_disabled() -> None:
    cfg = Config(url="https://lava.example.com", remote_access_tag="")
    session = SessionManager().create(device_type="qcs6490")
    job = yaml.safe_load(build_interactive_job(cfg, session, device_type="qcs6490"))
    assert "tags" not in job


def test_build_interactive_job_defaults_personal_but_can_opt_out() -> None:
    # the job embeds the per-session SSH private key, so personal is the default; a
    # caller may explicitly opt out, which drops the visibility key (instance default).
    cfg = Config(url="https://lava.example.com")
    session = SessionManager().create(device_type="qcs6490")
    default = yaml.safe_load(build_interactive_job(cfg, session, device_type="qcs6490"))
    assert default["visibility"] == "personal"
    public = yaml.safe_load(
        build_interactive_job(cfg, session, device_type="qcs6490", private=False)
    )
    assert "visibility" not in public


def test_interactive_assets_match_contract() -> None:
    root = Path(__file__).resolve().parents[1]
    testdef = yaml.safe_load((root / "interactive" / "ssh-gateway.yaml").read_text())
    assert testdef["metadata"]["format"] == "Lava-Test Test Definition 1.0"
    steps = testdef["run"]["steps"]
    # the script runs last; LAVA writes params as non-exported shell vars, so they
    # must be exported first for the child script to inherit them
    assert steps[-1] == "lava-gateway-connect"
    export_step = next(s for s in steps if s.startswith("export "))
    exported = set(export_step.removeprefix("export ").split())
    assert set(testdef["params"]) <= exported
    # the script the test definition runs exists in the image build context
    connect = root / "interactive" / "lava-gateway-connect"
    assert connect.exists()
    # it exposes LAVA's environment to gateway ssh sessions: persist LAVA_* to
    # ~/.ssh/environment and start sshd with PermitUserEnvironment so run_in_session
    # / attach_shell inherit board_id/ANDROID_SERIAL/device info etc.
    script = connect.read_text()
    assert "/root/.ssh/environment" in script
    assert "PermitUserEnvironment=yes" in script
    # it hands off to the session supervisor (device-command / signal relay), which
    # ships alongside the device-command client
    assert "lava-session-supervisor" in script
    idir = root / "interactive"
    for name in ("lava-session-supervisor", "lava-device-command", "lava-power-on"):
        assert (idir / name).exists(), name
    # the default test-definition path points at the file we ship
    assert Config(url="https://x").interactive_path == "interactive/ssh-gateway.yaml"


def test_run_device_command_tool_registered() -> None:
    names = _tool_names(Config(url="https://x", gateway_enabled=True))
    assert "run_device_command" in names


def _tool_names(cfg: Config) -> set[str]:
    server = build_server(cfg)
    return {t.name for t in asyncio.run(server.list_tools())}


def test_board_tools_registered_when_gateway_enabled() -> None:
    names = _tool_names(Config(url="https://x", gateway_enabled=True))
    assert {
        "open_board_session",
        "run_in_session",
        "close_board_session",
        "list_board_sessions",
        "attach_shell",
    } <= names


def test_board_tools_absent_without_gateway() -> None:
    names = _tool_names(Config(url="https://x"))
    assert "open_board_session" not in names


def test_ip_allowed_empty_allowlist_allows_all() -> None:
    assert ip_allowed("10.9.8.7", parse_networks(())) is True


def test_ip_allowed_matches_cidr_and_bare_ip() -> None:
    nets = parse_networks(("10.0.0.0/24", "192.168.1.5"))
    assert ip_allowed("10.0.0.9", nets) is True
    assert ip_allowed("192.168.1.5", nets) is True
    assert ip_allowed("192.168.1.6", nets) is False
    assert ip_allowed("172.16.0.1", nets) is False


def test_ip_allowed_normalises_ipv4_mapped_v6() -> None:
    assert ip_allowed("::ffff:10.0.0.9", parse_networks(("10.0.0.0/24",))) is True


def test_ip_allowed_rejects_unparseable_address() -> None:
    assert ip_allowed("not-an-ip", parse_networks(("10.0.0.0/8",))) is False


def test_gateway_ssh_server_rejects_unlisted_ip() -> None:
    srv = _GatewaySSHServer(SessionManager(), parse_networks(("10.0.0.0/24",)))
    conn = _FakeConn(("192.168.1.1", 40000))
    srv.connection_made(conn)
    assert conn.closed is True
    assert srv._allowed is False
    # even if auth is still attempted on the closing connection, it is denied
    assert srv.validate_public_key("s-whatever", object()) is False


def test_gateway_ssh_server_allows_listed_ip() -> None:
    srv = _GatewaySSHServer(SessionManager(), parse_networks(("10.0.0.0/24",)))
    conn = _FakeConn(("10.0.0.5", 40000))
    srv.connection_made(conn)
    assert conn.closed is False
    assert srv._allowed is True


def _connected_server(mgr: SessionManager) -> _GatewaySSHServer:
    srv = _GatewaySSHServer(mgr)
    srv.connection_made(_FakeConn(("10.0.0.1", 1)))
    return srv


def test_session_authorize_and_revoke_human_keys() -> None:
    s = SessionManager().create(kind="console")
    _, pub = generate_keypair()
    s.authorize_human(pub, ttl=3600)
    s.authorize_human(pub, ttl=3600)  # idempotent (refreshes expiry)
    assert s.active_human_keys() == [pub.strip()]
    assert s.public_view()["kind"] == "console"
    s.revoke_human_keys()
    assert s.active_human_keys() == []


def test_expired_human_key_is_rejected() -> None:
    mgr = SessionManager()
    s = mgr.create(kind="console")
    _, pub = generate_keypair()
    s.authorize_human(pub, ttl=-1)  # already expired
    assert s.active_human_keys() == []
    srv = _connected_server(mgr)
    assert not srv.validate_public_key(s.session_id, asyncssh.import_public_key(pub))


def test_gateway_ssh_server_agent_vs_human_roles() -> None:
    mgr = SessionManager()
    s = mgr.create(kind="console")

    agent = _connected_server(mgr)
    assert agent.validate_public_key(
        s.session_id, asyncssh.import_public_key(s.public_key)
    )
    assert agent._role == "agent"

    _, human_pub = generate_keypair()
    s.authorize_human(human_pub, ttl=3600)
    human = _connected_server(mgr)
    assert human.validate_public_key(
        s.session_id, asyncssh.import_public_key(human_pub)
    )
    assert human._role == "human"

    _, stranger_pub = generate_keypair()
    stranger = _connected_server(mgr)
    assert not stranger.validate_public_key(
        s.session_id, asyncssh.import_public_key(stranger_pub)
    )


def test_server_requested_binds_loopback_only() -> None:
    # SECURITY: the reverse tunnel must never bind to a public interface.
    mgr = SessionManager()
    s = mgr.create(kind="console")
    for host, ok in [
        ("127.0.0.1", True),
        ("localhost", True),
        ("::1", True),
        ("", False),
        ("0.0.0.0", False),
        ("10.0.0.1", False),
        ("::", False),
    ]:
        agent = _connected_server(mgr)
        agent.validate_public_key(
            s.session_id, asyncssh.import_public_key(s.public_key)
        )
        assert agent.server_requested(host, s.reverse_port) is ok, host


def test_gateway_role_gating_of_forwards() -> None:
    mgr = SessionManager()
    s = mgr.create(kind="console")

    # agent: may reverse-forward its own port, may not open a -W forward
    agent = _connected_server(mgr)
    agent.validate_public_key(s.session_id, asyncssh.import_public_key(s.public_key))
    assert agent.server_requested("127.0.0.1", s.reverse_port) is True
    assert agent.connection_requested("127.0.0.1", s.reverse_port, "x", 0) is False
    # agent must not reverse-forward some other port
    agent2 = _connected_server(mgr)
    agent2.validate_public_key(s.session_id, asyncssh.import_public_key(s.public_key))
    assert agent2.server_requested("127.0.0.1", s.reverse_port + 1) is False

    # human: may -W to the session port only, may not reverse-forward
    _, human_pub = generate_keypair()
    s.authorize_human(human_pub, ttl=3600)
    human = _connected_server(mgr)
    human.validate_public_key(s.session_id, asyncssh.import_public_key(human_pub))
    assert human.connection_requested("127.0.0.1", s.reverse_port, "x", 0) is True
    assert human.connection_requested("127.0.0.1", s.reverse_port + 1, "x", 0) is False
    assert human.connection_requested("10.0.0.9", s.reverse_port, "x", 0) is False
    assert human.server_requested("127.0.0.1", s.reverse_port) is False


def test_gateway_denies_shell_and_unix_channels() -> None:
    # SECURITY: the gateway offers no shell/exec/sftp or unix-socket forwarding.
    srv = _GatewaySSHServer(SessionManager())
    assert srv.session_requested() is False
    assert srv.unix_server_requested("/tmp/x") is False
    assert srv.unix_connection_requested("/tmp/x", "h", 0) is False


def test_gateway_attach_human_authorises_key() -> None:
    gw = Gateway(
        Config(
            url="https://x",
            gateway_advertise_host="gw.example.com",
            gateway_ws_url="wss://gw.example.com/gateway-ssh",
        )
    )
    s = gw.manager.create(kind="console")
    info = gw.attach_human(s.session_id)
    assert "PRIVATE KEY" in info["private_key"]
    assert info["gateway_host"] == "gw.example.com"
    # WebSocket-only: the advertised transport is the wss URL, no direct-dial port
    assert info["gateway_ws_url"] == "wss://gw.example.com/gateway-ssh"
    assert "gateway_port" not in info
    assert info["reverse_port"] == s.reverse_port
    assert info["expires_in"] == 3600
    assert len(s.active_human_keys()) == 1


def test_console_tools_registered_when_gateway_enabled() -> None:
    names = _tool_names(Config(url="https://x", gateway_enabled=True))
    assert {
        "open_console_session",
        "attach_console",
        "close_console_session",
        "check_serial_console_support",
    } <= names


def test_gateway_integration_security_posture() -> None:
    """Drive a live gateway with a real asyncssh client to verify the SSH posture:
    the agent key authenticates and may reverse-forward its loopback port, but cannot
    open a shell on the gateway; a stranger key cannot authenticate at all."""
    port = free_port()
    gw = Gateway(
        Config(
            url="https://x",
            gateway_enabled=True,
            gateway_port=port,
        )
    )
    session = gw.manager.create(kind="console")
    gw.ensure_started()

    async def scenario() -> None:
        agent_key = asyncssh.import_private_key(session.private_key)
        async with asyncssh.connect(
            "127.0.0.1",
            port,
            username=session.session_id,
            client_keys=[agent_key],
            known_hosts=None,
        ) as conn:
            # loopback reverse-forward on the allocated port is accepted
            listener = await conn.forward_remote_port(
                "127.0.0.1", session.reverse_port, "127.0.0.1", 2323
            )
            assert listener.get_port() == session.reverse_port
            listener.close()
            # no shell/exec is offered on the gateway itself
            with pytest.raises(asyncssh.Error):
                await conn.run("id", check=False)

        # a key not authorised for the session cannot authenticate
        stranger_priv, _ = generate_keypair()
        with pytest.raises(asyncssh.Error):
            async with asyncssh.connect(
                "127.0.0.1",
                port,
                username=session.session_id,
                client_keys=[asyncssh.import_private_key(stranger_priv)],
                known_hosts=None,
            ):
                pass

    try:
        asyncio.run(scenario())
    finally:
        asyncio.run(gw.stop())


def test_forwarded_client_ip_extraction() -> None:
    assert forwarded_client_ip({"X-Real-Ip": "1.2.3.4"}) == "1.2.3.4"
    # leftmost X-Forwarded-For entry (the original client) when no X-Real-Ip
    assert forwarded_client_ip({"X-Forwarded-For": "5.6.7.8, 9.9.9.9"}) == "5.6.7.8"
    assert forwarded_client_ip({}) == ""
    assert forwarded_client_ip(None) == ""


class _FakeWebSocket:
    """Minimal Starlette-WebSocket stand-in for ``bridge_websocket`` tests.

    ``receive_bytes`` blocks until the test releases it (or the relay closes the
    socket), so the tcp->ws direction has time to carry the asyncssh banner before
    teardown — making the byte-relay assertions deterministic."""

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
        self.accepted = False
        self.close_code: int | None = None
        self.sent: list[bytes] = []
        self._release = asyncio.Event()

    async def accept(self) -> None:
        self.accepted = True

    async def receive_bytes(self) -> bytes:
        await self._release.wait()
        raise RuntimeError("client closed")  # ends the ws->tcp direction

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000) -> None:
        self.close_code = code
        self._release.set()


async def _collect_banner(gw: Gateway, ws: _FakeWebSocket) -> None:
    task = asyncio.create_task(gw.bridge_websocket(ws))
    try:
        for _ in range(100):
            if ws.sent:
                break
            await asyncio.sleep(0.05)
    finally:
        ws._release.set()
        await asyncio.wait_for(task, timeout=5)


def test_bridge_websocket_relays_ssh_banner() -> None:
    """bridge_websocket accepts a WebSocket and relays the asyncssh banner back —
    proving an SSH stream is carried over the WebSocket transport."""
    ssh_port = free_port()
    gw = Gateway(Config(url="https://x", gateway_enabled=True, gateway_port=ssh_port))
    gw.ensure_started()
    ws = _FakeWebSocket({"X-Real-Ip": "127.0.0.1"})
    try:
        asyncio.run(_collect_banner(gw, ws))
    finally:
        asyncio.run(gw.stop())
    assert ws.accepted is True
    assert ws.sent and ws.sent[0].startswith(b"SSH-2.0")


def test_bridge_websocket_enforces_ip_allowlist() -> None:
    """The bridge applies the IP allowlist to Caddy's forwarded client IP (asyncssh
    only sees 127.0.0.1): a disallowed source is closed 4403 before accept/banner, an
    allowed source is accepted and gets the banner."""
    ssh_port = free_port()
    gw = Gateway(
        Config(
            url="https://x",
            gateway_enabled=True,
            gateway_port=ssh_port,
            gateway_allow_ips=("10.0.0.0/8",),
        )
    )
    gw.ensure_started()
    bad = _FakeWebSocket({"X-Real-Ip": "9.9.9.9"})
    good = _FakeWebSocket({"X-Real-Ip": "10.1.2.3"})
    try:
        asyncio.run(asyncio.wait_for(gw.bridge_websocket(bad), timeout=5))
        asyncio.run(_collect_banner(gw, good))
    finally:
        asyncio.run(gw.stop())
    assert bad.close_code == 4403
    assert bad.accepted is False
    assert not bad.sent
    assert good.accepted is True
    assert good.sent and good.sent[0].startswith(b"SSH-2.0")


def test_gateway_ws_route_registered_under_mcp() -> None:
    """The gateway registers its bridge as a WebSocket route at /mcp/gateway-ssh on
    the MCP app (single port, sub-path of /mcp)."""
    from starlette.routing import WebSocketRoute

    mcp = build_server(
        Config(
            url="https://x",
            gateway_enabled=True,
            gateway_ws_url="wss://h/mcp/gateway-ssh",
        )
    )
    ws_paths = [
        r.path for r in mcp._custom_starlette_routes if isinstance(r, WebSocketRoute)
    ]
    assert "/mcp/gateway-ssh" in ws_paths
    assert getattr(mcp, "_lava_gateway", None) is not None


def test_config_reads_websocket_url(monkeypatch: Any) -> None:
    monkeypatch.setenv("LAVA_MCP_GATEWAY_WS_URL", "wss://h/mcp/gateway-ssh")
    cfg = Config.from_env()
    assert cfg.gateway_ws_url == "wss://h/mcp/gateway-ssh"


@pytest.mark.skipif(
    not (_HAS_WS_CLIENT and _HAS_UVICORN),
    reason="needs ssh, the websockets package and uvicorn",
)
def test_mode1_dialout_over_websocket() -> None:
    """End-to-end: `ssh -R` with the lava-ws-proxy ProxyCommand (exactly as
    lava-gateway-connect now does it) reaches the bridge served as a WebSocket route
    on a real ASGI server and registers its reverse-forward. The real product path,
    single port at /mcp/gateway-ssh, minus TLS (Caddy's job)."""
    import threading

    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import WebSocketRoute

    from lava_mcp.wsproxy import PROXY_SCRIPT

    ssh_port = free_port()
    app_port = free_port()
    gw = Gateway(Config(url="https://x", gateway_enabled=True, gateway_port=ssh_port))
    session = gw.manager.create(kind="container")
    gw.ensure_started()

    async def endpoint(ws: Any) -> None:
        await gw.bridge_websocket(ws)

    app = Starlette(routes=[WebSocketRoute("/mcp/gateway-ssh", endpoint)])
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=app_port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    keyfile = tempfile.NamedTemporaryFile("w", suffix=".key", delete=False)
    keyfile.write(session.private_key)
    keyfile.close()
    os.chmod(keyfile.name, 0o600)

    ssh: subprocess.Popen[bytes] | None = None
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, "uvicorn did not start"

        proxy_file = tempfile.NamedTemporaryFile(
            "w", suffix="-lava-ws-proxy.py", delete=False
        )
        proxy_file.write(PROXY_SCRIPT)
        proxy_file.close()
        proxy = (
            f"{sys.executable} {proxy_file.name} "
            f"ws://127.0.0.1:{app_port}/mcp/gateway-ssh"
        )
        ssh = subprocess.Popen(
            [
                "ssh",
                "-N",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                f"ProxyCommand={proxy}",
                "-i",
                keyfile.name,
                "-R",
                f"127.0.0.1:{session.reverse_port}:localhost:22",
                f"{session.session_id}@dummy",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        connected = session._connected.wait(timeout=20)
        status_while_up = session.status
    finally:
        if ssh is not None:
            ssh.terminate()
            try:
                ssh.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                ssh.kill()
                ssh.communicate()
        server.should_exit = True
        thread.join(timeout=5)
        os.unlink(keyfile.name)
        asyncio.run(gw.stop())

    assert connected
    assert status_while_up == "connected"
    # the ssh client is gone, so the tunnel is too
    assert session.status == "disconnected"


def _close_session_server(
    monkeypatch: pytest.MonkeyPatch, kind: str = "board"
) -> tuple[Any, Any]:
    server = build_server(Config(url="https://lava.example", gateway_enabled=True))
    gw = server._lava_gateway  # type: ignore[attr-defined]
    monkeypatch.setattr(gw, "ensure_started", lambda: None)
    monkeypatch.setattr(lava_server, "SESSION_END_POLL", 0.0)
    monkeypatch.setattr(lava_server, "SESSION_END_WAIT", 0.01)
    session = gw.manager.create(kind=kind)
    session.job_id = 42
    responses.get(
        "https://lava.example/api/v0.2/system/whoami/", json={"user": "alice"}
    )
    return server, session


def _call_close(server: Any, session_id: str, **args: Any) -> Any:
    tool = (
        "close_console_session" if args.pop("console", False) else "close_board_session"
    )
    content = asyncio.run(server.call_tool(tool, {"session_id": session_id, **args}))
    return json.loads(content.content[0].text)


def _job_state(state: str, health: str, comment: str | None = None) -> None:
    responses.get(
        "https://lava.example/api/v0.2/jobs/42/",
        json={"id": 42, "state": state, "health": health, "failure_comment": comment},
    )


def _mock_cancel() -> list[Any]:
    calls: list[Any] = []
    for method in (responses.GET, responses.POST):
        calls.append(
            responses.add(
                method,
                "https://lava.example/api/v0.2/jobs/42/cancel/",
                json={"message": "Job cancel signal sent."},
            )
        )
    return calls


@responses.activate
def test_close_board_session_keeps_session_when_cancel_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A failed cancel must not drop the session, or the job holds the board
    # until its timeout with no way to retry the close.
    server, session = _close_session_server(monkeypatch)
    _job_state("Running", "Unknown")
    for method in (responses.GET, responses.POST):
        responses.add(
            method, "https://lava.example/api/v0.2/jobs/42/cancel/", status=405
        )
    out = _call_close(server, session.session_id)
    assert out["closed"] is False
    assert out["job_id"] == 42
    assert server._lava_gateway.manager.get(session.session_id) is session


@responses.activate
def test_close_board_session_cancels_when_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, session = _close_session_server(monkeypatch)
    _job_state("Running", "Unknown")
    cancels = _mock_cancel()
    out = _call_close(server, session.session_id)
    assert out["closed"] is True
    assert out["ended_by"] == "cancel"
    assert sum(c.call_count for c in cancels) == 1
    assert server._lava_gateway.manager.get(session.session_id) is None


@responses.activate
def test_close_board_session_ends_the_job_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, session = _close_session_server(monkeypatch)
    session.status = "connected"
    commands: list[str] = []

    async def fake_run(session_id: str, command: str, timeout: float = 120) -> Any:
        commands.append(command)
        return {"exit_status": 0, "stdout": "ok\n", "stderr": ""}

    monkeypatch.setattr(server._lava_gateway, "run", fake_run)
    _job_state("Finished", "Complete")
    cancels = _mock_cancel()
    out = _call_close(server, session.session_id)
    assert commands == ["lava-session-end complete"]
    assert out["closed"] is True
    assert out["ended_by"] == "session"
    assert out["job_health"] == "Complete"
    assert sum(c.call_count for c in cancels) == 0


@responses.activate
def test_close_board_session_incomplete_passes_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, session = _close_session_server(monkeypatch)
    session.status = "connected"
    commands: list[str] = []

    async def fake_run(session_id: str, command: str, timeout: float = 120) -> Any:
        commands.append(command)
        # the tunnel drops as the job ends
        raise GatewayError("connection lost")

    monkeypatch.setattr(server._lava_gateway, "run", fake_run)
    _job_state("Finished", "Incomplete", "flash failed")
    responses.get(
        "https://lava.example/api/v0.2/jobs/42/tests/",
        json={
            "count": 2,
            "next": None,
            "results": [
                {"name": "job", "metadata": "definition: 0_mine\ncase: job\n"},
                {
                    "name": "job",
                    "metadata": "definition: lava\ncase: job\nresult: fail\n"
                    "error_msg: flash failed now\nerror_type: Test\n",
                },
            ],
        },
    )
    out = _call_close(
        server,
        session.session_id,
        result="incomplete",
        reason="flash 'failed'>\nnow",
    )
    assert commands == ["lava-session-end incomplete 'flash failed now'"]
    assert out["ended_by"] == "session"
    assert out["job_health"] == "Incomplete"
    assert out["failure_comment"] == "flash failed"
    assert out["job_error"] == {"error_type": "Test", "error_msg": "flash failed now"}


@responses.activate
def test_close_board_session_cancels_if_the_job_does_not_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, session = _close_session_server(monkeypatch)
    session.status = "connected"

    async def fake_run(session_id: str, command: str, timeout: float = 120) -> Any:
        return {"exit_status": 0, "stdout": "ok\n", "stderr": ""}

    monkeypatch.setattr(server._lava_gateway, "run", fake_run)
    _job_state("Running", "Unknown")
    cancels = _mock_cancel()
    out = _call_close(server, session.session_id)
    assert out["ended_by"] == "cancel"
    assert sum(c.call_count for c in cancels) == 1


@responses.activate
def test_close_board_session_rejects_a_bad_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, session = _close_session_server(monkeypatch)
    with pytest.raises(ToolError):
        _call_close(server, session.session_id, result="pass")
    assert server._lava_gateway.manager.get(session.session_id) is session


@responses.activate
def test_close_console_session_types_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    server, session = _close_session_server(monkeypatch, kind="console")
    typed: list[str] = []

    def fake_type(session_id: str, text: str) -> bool:
        typed.append(text)
        return True

    monkeypatch.setattr(server._lava_gateway, "type_on_console", fake_type)
    _job_state("Finished", "Complete")
    out = _call_close(server, session.session_id, console=True)
    assert typed == ["\x03\x15exit\n"]
    assert out["closed"] is True
    assert out["ended_by"] == "session"
    assert out["job_health"] == "Complete"


@responses.activate
def test_close_console_session_raises_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, session = _close_session_server(monkeypatch, kind="console")
    typed: list[str] = []

    def fake_type(session_id: str, text: str) -> bool:
        typed.append(text)
        return True

    monkeypatch.setattr(server._lava_gateway, "type_on_console", fake_type)
    _job_state("Finished", "Incomplete", "it's broken")
    out = _call_close(
        server,
        session.session_id,
        console=True,
        result="incomplete",
        reason="it's broken",
    )
    assert typed == ["\x03\x15lava-test-raise 'its broken'\n"]
    assert out["job_health"] == "Incomplete"


@responses.activate
def test_close_console_session_can_leave_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, session = _close_session_server(monkeypatch, kind="console")
    cancels = _mock_cancel()
    out = _call_close(server, session.session_id, console=True, end_job=False)
    assert out["closed"] is True
    assert "ended_by" not in out
    assert sum(c.call_count for c in cancels) == 0


@responses.activate
def test_close_console_session_paired_with_a_board_leaves_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, console = _close_session_server(monkeypatch, kind="console")
    board = server._lava_gateway.manager.create(kind="board")
    board.console_session_id = console.session_id
    cancels = _mock_cancel()
    out = _call_close(server, console.session_id, console=True)
    assert out["closed"] is True
    assert "ended_by" not in out
    assert sum(c.call_count for c in cancels) == 0


@pytest.mark.parametrize(
    ("dictionary", "allowed", "proxyable", "says"),
    [
        (
            "commands:\n  connect: telnet ser2net 7095\n"
            "parameters:\n  allow_test_services: true\n",
            True,
            True,
            ["ready"],
        ),
        # LAVA runs QEMU itself, so there is no connection command at all
        (
            "parameters:\n  allow_test_services: true\n",
            True,
            False,
            ["no command to connect"],
        ),
        (
            "commands:\n  connect: conserver-client board1\n"
            "parameters:\n  allow_test_services: true\n",
            True,
            False,
            ["conserver-client board1"],
        ),
        (
            "commands:\n  connect: telnet ser2net 7095\n",
            False,
            True,
            ["does not set allow_test_services"],
        ),
        (
            "parameters: {}\n",
            False,
            False,
            ["does not set allow_test_services", "no command to connect"],
        ),
    ],
)
@responses.activate
def test_check_serial_console_support_needs_a_proxyable_console(
    dictionary: str, allowed: bool, proxyable: bool, says: list[str]
) -> None:
    server = build_server(Config(url="https://lava.example", gateway_enabled=True))
    responses.get(
        "https://lava.example/api/v0.2/system/whoami/", json={"user": "alice"}
    )
    responses.get(
        "https://lava.example/api/v0.2/devices/dev-01/dictionary/", body=dictionary
    )
    content = asyncio.run(
        server.call_tool("check_serial_console_support", {"hostname": "dev-01"})
    )
    out = json.loads(content.content[0].text)
    assert out["allow_test_services"] is allowed
    assert out["console_proxyable"] is proxyable
    assert out["ok"] is (allowed and proxyable)
    for text in says:
        assert text in out["message"]


@pytest.mark.parametrize(
    ("tool", "args"),
    [("open_console_session", {}), ("open_board_session", {"console": True})],
)
@responses.activate
def test_console_sessions_refuse_a_type_without_consoles(
    monkeypatch: pytest.MonkeyPatch, tool: str, args: dict[str, Any]
) -> None:
    server = build_server(
        Config(
            url="https://lava.example",
            gateway_enabled=True,
            gateway_ws_url="wss://gw.example.com/gateway-ssh",
        )
    )
    monkeypatch.setattr(server._lava_gateway, "ensure_started", lambda: None)
    responses.get(
        "https://lava.example/api/v0.2/system/whoami/", json={"user": "alice"}
    )
    responses.get(
        "https://lava.example/api/v0.2/devices/",
        json={"count": 1, "next": None, "results": [{"hostname": "qemu-01"}]},
    )
    responses.get(
        "https://lava.example/api/v0.2/devices/qemu-01/dictionary/",
        body="parameters:\n  allow_test_services: true\n",
    )
    submit = responses.post("https://lava.example/api/v0.2/jobs/", json={})
    with pytest.raises(Exception, match="no 'qemu' device has a serial console"):
        asyncio.run(server.call_tool(tool, {"device_type": "qemu", **args}))
    assert submit.call_count == 0
    # nothing is left behind that would need closing
    assert not server._lava_gateway.manager.list()


@responses.activate
def test_open_console_session_asks_for_personal_visibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The job environment carries the session's gateway key, so the job
    # must not be readable by everyone.
    server = build_server(
        Config(
            url="https://lava.example",
            gateway_enabled=True,
            gateway_ws_url="wss://gw.example.com/gateway-ssh",
        )
    )
    monkeypatch.setattr(server._lava_gateway, "ensure_started", lambda: None)
    responses.get(
        "https://lava.example/api/v0.2/system/whoami/", json={"user": "alice"}
    )
    content = asyncio.run(server.call_tool("open_console_session", {}))
    out = json.loads(content.content[0].text)
    assert "SESSION_PRIVATE_KEY_B64" in out["job_environment"]
    assert out["add_to_job"]["step_2_visibility"] == "personal"


def test_sessions_survive_a_restart_with_a_state_dir(tmp_path: Any) -> None:
    mgr = SessionManager(tmp_path)
    s = mgr.create(device_type="qcs6490", kind="console", owner="alice")
    s.job_id = 42
    s.console_target = ("ser2net", "7001")
    s.authorize_human("ssh-ed25519 AAAAhuman", ttl=60)
    mgr.save(s)
    path = tmp_path / f"{s.session_id}.json"
    # the file holds the session's private key, so it is owner-only
    assert path.stat().st_mode & 0o777 == 0o600
    assert tmp_path.stat().st_mode & 0o777 == 0o700

    restored = SessionManager(tmp_path).get(s.session_id)
    assert restored is not None
    assert restored.private_key == s.private_key
    assert restored.public_key == s.public_key
    assert restored.reverse_port == s.reverse_port
    assert (restored.kind, restored.owner, restored.job_id) == ("console", "alice", 42)
    assert restored.console_target == ("ser2net", "7001")
    assert restored.active_human_keys() == ["ssh-ed25519 AAAAhuman"]
    # its tunnel has to dial in again before it is usable
    assert restored.status == "pending"


def test_removed_and_expired_sessions_are_not_restored(tmp_path: Any) -> None:
    mgr = SessionManager(tmp_path)
    closed = mgr.create()
    old = mgr.create()
    mgr.remove(closed.session_id)
    assert not (tmp_path / f"{closed.session_id}.json").exists()
    old.created -= 2 * 86400
    mgr.save(old)
    (tmp_path / "s-garbage.json").write_text("not json")
    restored = SessionManager(tmp_path)
    assert not restored.list()
    assert not (tmp_path / f"{old.session_id}.json").exists()


def test_new_session_avoids_a_restored_sessions_port(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = SessionManager(tmp_path)
    s = mgr.create()
    ports = iter([s.reverse_port, s.reverse_port + 1])
    monkeypatch.setattr("lava_mcp.gateway.free_port", lambda: next(ports))
    assert SessionManager(tmp_path).create().reverse_port == s.reverse_port + 1


def test_host_key_is_kept_in_the_state_dir(tmp_path: Any) -> None:
    first = SessionManager(tmp_path).load_host_key()
    assert (tmp_path / "host_key").stat().st_mode & 0o777 == 0o600
    again = SessionManager(tmp_path).load_host_key()
    assert again.export_public_key() == first.export_public_key()
    # without a state dir it is a fresh key each start
    assert SessionManager().load_host_key().export_public_key() != (
        first.export_public_key()
    )


def test_without_a_state_dir_sessions_stay_in_memory(tmp_path: Any) -> None:
    mgr = SessionManager()
    mgr.create()
    assert not list(tmp_path.iterdir())
    assert mgr.state_dir is None


def test_restored_session_tunnel_reconnects(tmp_path: Any) -> None:
    """A tunnel dialling in after a restart is accepted with its old key and port."""
    port = free_port()
    before = SessionManager(tmp_path).create()
    gw = Gateway(
        Config(url="https://x", gateway_enabled=True, gateway_port=port),
        manager=SessionManager(tmp_path),
    )
    gw.ensure_started()

    async def scenario() -> None:
        async with asyncssh.connect(
            "127.0.0.1",
            port,
            username=before.session_id,
            client_keys=[asyncssh.import_private_key(before.private_key)],
            known_hosts=None,
        ) as conn:
            listener = await conn.forward_remote_port(
                "127.0.0.1", before.reverse_port, "127.0.0.1", 2323
            )
            restored = gw.manager.get(before.session_id)
            assert restored is not None and restored.status == "connected"
            listener.close()

    asyncio.run(scenario())
    # once the tunnel drops the session no longer claims to be connected
    restored = gw.manager.get(before.session_id)
    assert restored is not None
    deadline = time.time() + 5
    while restored.status != "disconnected" and time.time() < deadline:
        time.sleep(0.05)
    assert restored.status == "disconnected"
    assert SessionManager(tmp_path).get(before.session_id) is not None


@responses.activate
def test_list_board_sessions_drops_sessions_whose_job_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A job that ends without close_* (timeout, cancelled in LAVA) must not leave
    # its board and console sessions listed as live.
    server, ended = _close_session_server(monkeypatch)
    gw = server._lava_gateway  # type: ignore[attr-defined]
    ended.owner = "alice"
    ended.status = "connected"
    console = gw.manager.create(kind="console")
    console.owner, console.job_id = "alice", 42
    live = gw.manager.create(kind="board")
    live.owner, live.job_id = "alice", 43
    unknown = gw.manager.create(kind="board")
    unknown.owner, unknown.job_id = "alice", 44
    other = gw.manager.create(kind="board")
    other.owner, other.job_id = "bob", 45
    api = "https://lava.example/api/v0.2/jobs"
    responses.get(f"{api}/42/", json={"id": 42, "state": "Finished"})
    responses.get(f"{api}/43/", json={"id": 43, "state": "Running"})
    responses.get(f"{api}/44/", status=404)
    content = asyncio.run(server.call_tool("list_board_sessions", {}))
    listed = {json.loads(c.text)["session_id"] for c in content.content}
    assert listed == {live.session_id, unknown.session_id}
    assert gw.manager.get(ended.session_id) is None
    assert gw.manager.get(console.session_id) is None
    assert ended.status == "closed"
    # another user's session isn't checked with this caller's token
    assert gw.manager.get(other.session_id) is other
    assert not any("/45/" in c.request.url for c in responses.calls)


def _console_attach_server(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    server = build_server(
        Config(
            url="https://lava.example",
            gateway_enabled=True,
            gateway_ws_url="wss://gw.example.com/gateway-ssh",
        )
    )
    gw = server._lava_gateway  # type: ignore[attr-defined]
    monkeypatch.setattr(gw, "ensure_started", lambda: None)
    pushed: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gw, "set_console_target", lambda sid, h, p: pushed.append((h, p)) or True
    )
    session = gw.manager.create(kind="console", owner="alice")
    responses.get(
        "https://lava.example/api/v0.2/system/whoami/", json={"user": "alice"}
    )
    return server, (session, pushed)


@responses.activate
def test_attach_console_finds_the_job_by_session_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Called without job_id, attach_console must still wire the proxy to the board
    # its job landed on, not hand out a console that carries nothing.
    server, (session, pushed) = _console_attach_server(monkeypatch)
    api = "https://lava.example/api/v0.2"
    responses.get(f"{api}/jobs/", json={"count": 1, "results": [{"id": 77}]})
    responses.get(f"{api}/jobs/77/", json={"id": 77, "actual_device": "hawi-05"})
    responses.get(
        f"{api}/devices/hawi-05/dictionary/",
        body="commands:\n  connections:\n    uart0:\n"
        "      connect: telnet ser2net 7002\n      tags: [primary]\n",
    )
    content = asyncio.run(
        server.call_tool("attach_console", {"session_id": session.session_id})
    )
    out = json.loads(content.content[0].text)
    assert session.job_id == 77
    assert pushed == [("ser2net", "7002")]
    assert out["console_wired"] is True and "console_note" not in out
    query = responses.calls[1].request.url
    assert "definition__contains" in query and session.session_id in query


@responses.activate
def test_attach_console_says_when_the_console_is_not_wired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, (session, pushed) = _console_attach_server(monkeypatch)
    responses.get(
        "https://lava.example/api/v0.2/jobs/", json={"count": 0, "results": []}
    )
    content = asyncio.run(
        server.call_tool("attach_console", {"session_id": session.session_id})
    )
    out = json.loads(content.content[0].text)
    assert not pushed and session.job_id is None
    assert out["console_wired"] is False
    assert "pass job_id" in out["console_note"]


@responses.activate
def test_attach_console_not_wired_until_the_proxy_dials_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, (session, _) = _console_attach_server(monkeypatch)
    gw = server._lava_gateway  # type: ignore[attr-defined]
    monkeypatch.setattr(gw, "set_console_target", lambda sid, h, p: False)
    session.job_id, session.console_target = 77, ("ser2net", "7002")
    content = asyncio.run(
        server.call_tool("attach_console", {"session_id": session.session_id})
    )
    out = json.loads(content.content[0].text)
    assert out["console_wired"] is False
    assert "not dialled in" in out["console_note"]


@responses.activate
def test_check_console_ready_wires_before_the_log_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Right after submit the job has no log yet; the call must still wire the proxy.
    server, (session, pushed) = _console_attach_server(monkeypatch)
    api = "https://lava.example/api/v0.2"
    responses.get(f"{api}/jobs/77/logs/", status=404)
    responses.get(f"{api}/jobs/77/", json={"id": 77, "actual_device": "hawi-05"})
    responses.get(
        f"{api}/devices/hawi-05/dictionary/",
        body="commands:\n  connections:\n    uart0:\n"
        "      connect: telnet ser2net 7002\n      tags: [primary]\n",
    )
    content = asyncio.run(
        server.call_tool(
            "check_console_ready", {"job_id": 77, "session_id": session.session_id}
        )
    )
    out = json.loads(content.content[0].text)
    assert out["ready"] is False
    assert pushed == [("ser2net", "7002")]
    assert out["console_note"] == "console proxy wired to ser2net:7002"
    assert session.console_writable is False


@responses.activate
def test_check_console_ready_marks_the_console_writable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A proxy wired after the board echoed the sentinel never sees it, so the server
    # passes on what the job log shows.
    server, (session, pushed) = _console_attach_server(monkeypatch)
    session.job_id, session.console_target = 77, ("ser2net", "7002")
    api = "https://lava.example/api/v0.2"
    responses.get(
        f"{api}/jobs/77/logs/",
        body='- {"lvl": "target", "msg": "LAVA_MCP_CONSOLE_WRITABLE"}\n',
    )
    responses.get(f"{api}/jobs/77/", json={"id": 77, "state": "Running"})
    content = asyncio.run(
        server.call_tool(
            "check_console_ready", {"job_id": 77, "session_id": session.session_id}
        )
    )
    assert json.loads(content.content[0].text)["ready"] is True
    assert session.console_writable is True and pushed == [("ser2net", "7002")]


def test_console_target_push_carries_the_writable_flag() -> None:
    async def run() -> list[bytes]:
        got: list[bytes] = []

        async def handle(reader: Any, writer: Any) -> None:
            line = await reader.readline()
            got.append(line)
            if b"7002" in line:  # a proxy that took the line acks it
                writer.write(b"LAVA-MCP-OK\n")
                await writer.drain()
            writer.close()

        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        gw = Gateway(Config(url="https://lava.example.com"))
        session = gw.manager.create(kind="console")
        session.reverse_port = srv.sockets[0].getsockname()[1]
        assert await gw._set_console_target(session, "ser2net", "7002")
        session.console_writable = True
        assert await gw._set_console_target(session, "ser2net", "7002")
        # the tunnel accepted it but nobody acked: not delivered
        assert not await gw._set_console_target(session, "ser2net", "7003")
        srv.close()
        return got

    got = asyncio.run(run())
    prefix = b"\x00LAVA-MCP-SETPORT "
    assert got[:2] == [
        prefix + b"ser2net 7002\n",
        prefix + b"ser2net 7002 writable\n",
    ]


@responses.activate
def test_open_console_session_pins_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    server = build_server(
        Config(
            url="https://lava.example",
            gateway_enabled=True,
            gateway_ws_url="wss://gw.example.com/gateway-ssh",
            interactive_ref="abc123",
            interactive_tag="sha-abc123",
        )
    )
    monkeypatch.setattr(server._lava_gateway, "ensure_started", lambda: None)
    responses.get(
        "https://lava.example/api/v0.2/system/whoami/", json={"user": "alice"}
    )
    content = asyncio.run(server.call_tool("open_console_session", {}))
    out = json.loads(content.content[0].text)
    assert out["job_environment"]["SER2NET_PROXY_TAG"] == "sha-abc123"
    action = yaml.safe_load(out["add_to_job"]["step_1_services_action"])
    assert action[0]["test"]["services"][0]["revision"] == "abc123"


@responses.activate
def test_attach_console_keeps_the_key_out_of_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.testclient import TestClient

    from lava_mcp.server import build_http_app

    server, (session, _) = _console_attach_server(monkeypatch)
    session.job_id, session.console_target = 77, ("ser2net", "7002")
    content = asyncio.run(
        server.call_tool("attach_console", {"session_id": session.session_id})
    )
    text = content.content[0].text
    assert "PRIVATE KEY" not in text and "PRIVATE_KEY_B64" not in text
    out = json.loads(text)
    assert "private_key" not in out
    assert "KEY_URL = 'https://gw.example.com/connect/" in out["connect_script"]
    script_url = out["fetch_command"].split("'")[1]
    key_url = out["key_fetch_command"].split("'")[1]
    assert script_url.startswith("https://gw.example.com/connect/")
    assert "umask 077" in out["fetch_command"]

    app = build_http_app(server, Config(url="https://lava.example", host="0.0.0.0"))
    with TestClient(app) as http:
        script_path = "/mcp/connect/" + script_url.rsplit("/", 1)[1]
        first = http.get(script_path)
        assert first.status_code == 200
        assert first.text == out["connect_script"]
        assert first.headers["cache-control"] == "no-store"
        # one download only
        assert http.get(script_path).status_code == 404
        key = http.get("/mcp/connect/" + key_url.rsplit("/", 1)[1])
        assert "PRIVATE KEY" in key.text
        # the script has its own ticket for the same key
        script_key_url = out["connect_script"].split("KEY_URL = '")[1].split("'")[0]
        script_key = http.get("/mcp/connect/" + script_key_url.rsplit("/", 1)[1])
        assert script_key.text == key.text


def _load_supervisor() -> Any:
    from importlib.machinery import SourceFileLoader

    path = (
        Path(__file__).resolve().parent.parent
        / "interactive"
        / "lava-session-supervisor"
    )
    loader = SourceFileLoader("lava_session_supervisor", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _supervisor_request(sup: Any, line: str) -> str:
    import socket

    ours, theirs = socket.socketpair()
    with ours:
        ours.sendall(line.encode())
        sup._handle_client(theirs)
        return ours.recv(100).decode()


@pytest.mark.parametrize(
    ("line", "markers"),
    [
        (
            "end complete\n",
            ["<LAVA_SIGNAL_TESTCASE TEST_CASE_ID=lava-mcp-session RESULT=pass>"],
        ),
        (
            "end incomplete flash failed\n",
            [
                "<LAVA_SIGNAL_TESTCASE TEST_CASE_ID=lava-mcp-session RESULT=fail>",
                "<LAVA_SIGNAL_TESTRAISE flash failed>",
            ],
        ),
    ],
)
def test_supervisor_end_signals_the_job(line: str, markers: list[str]) -> None:
    sup = _load_supervisor()
    emitted: list[str] = []
    sup.emit = emitted.append
    assert _supervisor_request(sup, line) == "ok\n"
    signals = [e.strip() for e in emitted if e.startswith("<LAVA_SIGNAL_")]
    assert signals == markers
    assert sup._end_requested.is_set()


@pytest.mark.parametrize("line", ["end pass\n", "end incomplete a>b\n", "end\n"])
def test_supervisor_end_rejects_bad_requests(line: str) -> None:
    sup = _load_supervisor()
    emitted: list[str] = []
    sup.emit = emitted.append
    assert _supervisor_request(sup, line) == "err invalid end\n"
    assert not emitted
    assert not sup._end_requested.is_set()
