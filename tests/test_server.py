from __future__ import annotations

import asyncio
from typing import Any

import pytest
import responses

from lava_mcp.client import LavaError, ser2net_endpoint
from lava_mcp.config import Config
from lava_mcp.server import (
    _WS_NOT_CONFIGURED,
    _artifact_base_url,
    _discover_console_target,
    _docs_preamble,
    _enforce_user_allowlist,
    _lava_username,
    _metadata_filters,
    _presented_token,
    _ref_from_version,
    _require_owner,
    _require_proxyable_console,
    _require_remote_access_device,
    _require_session_device,
    _require_test_services_device,
    _require_test_services_device_type,
    _token_names_only,
    _unproxyable_console_note,
    build_console_ready_action,
    build_console_services_action,
    build_console_ssh_command,
    build_server,
    build_shell_ssh_config,
    console_ready_in_logs,
    deploy_urls_from_definition,
    url_match_score,
)


class _FakeConsoleClient:
    """Minimal client stub for _discover_console_target: returns a scheduled job with
    an assigned device and that device's console connection command."""

    def __init__(self, actual_device: str | None, connect_cmd: str | None) -> None:
        self._actual_device = actual_device
        self._connect_cmd = connect_cmd

    def get_job(self, job_id: object) -> dict:
        return {"actual_device": self._actual_device}

    def console_connection_command(self, hostname: str) -> str | None:
        return self._connect_cmd


def test_discover_console_target_pending_unsupported_and_ok() -> None:
    # no job id -> pending
    assert _discover_console_target(_FakeConsoleClient("air-01", "x"), None) == {
        "status": "pending"
    }
    # job not scheduled yet (no actual_device) -> pending
    assert _discover_console_target(_FakeConsoleClient(None, None), 42) == {
        "status": "pending"
    }
    # scheduled onto a board whose console is a proxyable ser2net telnet -> ok
    ok = _discover_console_target(
        _FakeConsoleClient("air-01", "telnet ser2net 7095"), 42
    )
    assert ok == {
        "status": "ok",
        "host": "ser2net",
        "port": "7095",
        "hostname": "air-01",
    }
    # scheduled onto a board with a non-ser2net console -> unsupported
    bad = _discover_console_target(
        _FakeConsoleClient("air-01", "telnet termserv 4001"), 42
    )
    assert bad["status"] == "unsupported"
    assert bad["command"] == "telnet termserv 4001"
    assert "termserv" in _unproxyable_console_note(bad)
    assert "board session" in _unproxyable_console_note(bad)


class _FakeReq:
    def __init__(self, headers: dict) -> None:
        self.headers = headers


def test_presented_token_accepts_raw_and_bearer_prefixes() -> None:
    # LAVA substitutes the raw secret as the header value
    assert _presented_token(_FakeReq({"authorization": "s3cret"})) == "s3cret"
    # humans/containers may use a scheme prefix
    assert _presented_token(_FakeReq({"authorization": "Bearer s3cret"})) == "s3cret"
    assert _presented_token(_FakeReq({"authorization": "token s3cret"})) == "s3cret"
    assert _presented_token(_FakeReq({})) is None


def test_docs_preamble_only_when_source_repo_set() -> None:
    # no source repo -> nothing to read -> no preamble (never tell the agent to read)
    assert _docs_preamble(Config(url="https://lava.example.com")) == ""
    # with a source repo -> the preamble advertises read_lava_docs and steers agents to
    # read SELECTIVELY (not the whole tree) to avoid burning context.
    cfg = Config(
        url="https://lava.example.com",
        lava_source_repo="https://gitlab.com/lava/lava.git",
        lava_source_ref="2026.07",
    )
    pre = _docs_preamble(cfg)
    assert pre.startswith("DOCUMENTATION IS AVAILABLE")
    assert "read_lava_docs" in pre
    assert "doc/content/technical-references/" in pre
    assert "SELECTIVELY" in pre  # must not tell the agent to read every page
    assert "read EVERY page" not in pre
    assert "https://gitlab.com/lava/lava.git" in pre and "2026.07" in pre
    # prepended to the served instructions only when configured
    assert build_server(cfg).instructions.startswith("DOCUMENTATION IS AVAILABLE")
    assert not build_server(
        Config(url="https://lava.example.com")
    ).instructions.startswith("DOCUMENTATION IS AVAILABLE")


def test_read_lava_docs_registered_only_with_source_repo() -> None:
    without = {
        t.name for t in asyncio.run(build_server(Config(url="https://x")).list_tools())
    }
    assert "read_lava_docs" not in without
    with_repo = {
        t.name
        for t in asyncio.run(
            build_server(
                Config(url="https://x", lava_source_repo="https://gitlab.com/lava/lava")
            ).list_tools()
        )
    }
    assert "read_lava_docs" in with_repo


def test_ref_from_version_handles_tag_and_git_describe() -> None:
    # fork: branch-git_describe ending in the commit sha -> use the exact commit
    assert _ref_from_version("2026.07-qualcomm-2026.07-42-7bca805b9") == "7bca805b9"
    # git-describe with the conventional g-prefixed sha
    assert _ref_from_version("2026.07-42-g7bca805b9") == "7bca805b9"
    # upstream: a plain release tag is used as-is (validation.linaro.org -> 2026.05)
    assert _ref_from_version("2026.05") == "2026.05"
    assert _ref_from_version("2025.01") == "2025.01"
    # unusable input
    assert _ref_from_version("") == ""
    assert _ref_from_version(None) == ""


def test_artifact_base_url_prefers_explicit_then_derives_from_ws() -> None:
    # explicit wins
    cfg = Config(artifact_base_url="https://cdn.example/mcp/artifacts/")
    assert _artifact_base_url(cfg, "/mcp") == "https://cdn.example/mcp/artifacts"
    # derived from the gateway wss URL (same host, https, /mcp prefix)
    cfg = Config(gateway_ws_url="wss://lab.example/mcp/gateway-ssh")
    assert _artifact_base_url(cfg, "/mcp") == "https://lab.example/mcp/artifacts"
    # nothing configured -> empty (store stays off)
    assert _artifact_base_url(Config(), "/mcp") == ""


class _OwnedSession:
    def __init__(self, owner: str | None) -> None:
        self.owner = owner
        self.session_id = "s-1"


class _FakeDevicesClient:
    """Stub LavaClient exposing just list_devices for the tag-gate tests."""

    def __init__(self, count: int) -> None:
        self._count = count
        self.calls: list[dict] = []

    def list_devices(self, limit: int = 50, **filters: object) -> dict:
        self.calls.append({"limit": limit, **filters})
        results = [{"hostname": f"d{i}"} for i in range(self._count)]
        return {"count": self._count, "results": results}


class _FakeDeviceClient(_FakeDevicesClient):
    """Stub LavaClient with one device record for the device-pin tests."""

    def __init__(self, device: dict | None, tagged: bool = True) -> None:
        super().__init__(count=1 if tagged else 0)
        self._device = device

    def get_device(self, hostname: str) -> dict:
        if self._device is None:
            raise LavaError("HTTP 404", status=404)
        return self._device


class _FakeServicesClient:
    """Stub LavaClient exposing allows_test_services for the console-gate tests."""

    def __init__(self, allowed: bool) -> None:
        self._allowed = allowed

    def allows_test_services(self, hostname: str) -> bool:
        return self._allowed


def tool_names(read_only: bool) -> set[str]:
    server = build_server(Config(url="https://lava.example.com", read_only=read_only))
    tools = asyncio.run(server.list_tools())
    return {t.name for t in tools}


def test_token_names_only_hides_secret_values() -> None:
    # bare list and paginated shapes, both stripped to names (no 'token' value leaks)
    rows = [{"name": "a", "token": "SECRET1"}, {"name": "b", "token": "SECRET2"}]
    assert _token_names_only(rows) == [{"name": "a"}, {"name": "b"}]
    assert _token_names_only({"results": rows}) == [{"name": "a"}, {"name": "b"}]
    out = _token_names_only(rows)
    assert all("token" not in t for t in out)
    # junk / missing names are dropped, empty input is fine
    assert _token_names_only([{"token": "x"}, "bad", {"name": "c"}]) == [{"name": "c"}]
    assert _token_names_only(None) == []


def test_read_tools_always_present() -> None:
    names = tool_names(read_only=False)
    assert {"list_devices", "get_job", "get_queue", "get_job_results"} <= names
    # token-name listing is a general read tool, always available
    assert "list_remote_artifact_tokens" in names


def test_bug_report_tools_present_by_default_and_gateable() -> None:
    # on by default, even in read-only (reporting a bug is not a LAVA write)
    assert {
        "report_bug",
        "my_bug_reports",
        "list_bug_reports",
        "respond_bug_report",
        "resolve_bug_report",
        "purge_bug_report",
    } <= tool_names(read_only=True)
    disabled = asyncio.run(
        build_server(
            Config(url="https://lava.example.com", bug_reports_enabled=False)
        ).list_tools()
    )
    assert "report_bug" not in {t.name for t in disabled}


def test_write_tools_present_when_not_read_only() -> None:
    names = tool_names(read_only=False)
    assert {"submit_job", "cancel_job", "resubmit_job"} <= names


def test_write_tools_absent_in_read_only() -> None:
    names = tool_names(read_only=True)
    assert "submit_job" not in names
    assert "cancel_job" not in names
    # validate_job is non-mutating, so it stays available
    assert "validate_job" in names


def test_metadata_filters_prefixes_keys_for_lava() -> None:
    assert _metadata_filters(
        {"build__id": "1234", "branch__startswith": "release/"}
    ) == {
        "metadata__build__id": "1234",
        "metadata__branch__startswith": "release/",
    }
    assert _metadata_filters(None) == {}
    assert _metadata_filters({}) == {}


def test_lava_username_extraction() -> None:
    assert _lava_username({"user": "alice"}) == "alice"
    assert _lava_username({"username": "bob"}) == "bob"
    assert _lava_username("carol") == "carol"
    assert _lava_username({}) is None
    assert _lava_username(None) is None


def test_require_remote_access_device_passes_when_tagged_device_exists() -> None:
    client = _FakeDevicesClient(count=2)
    _require_remote_access_device(client, "qcs6490", "allow-remote-access")
    # the gate queries by device_type and tag name
    assert client.calls[0]["device_type"] == "qcs6490"
    assert client.calls[0]["tags__name"] == "allow-remote-access"


def test_require_remote_access_device_raises_when_none_tagged() -> None:
    client = _FakeDevicesClient(count=0)
    with pytest.raises(PermissionError, match="allow-remote-access"):
        _require_remote_access_device(client, "qcs6490", "allow-remote-access")


def test_require_remote_access_device_noop_when_gate_disabled() -> None:
    client = _FakeDevicesClient(count=0)
    _require_remote_access_device(client, "qcs6490", "")  # empty tag disables the gate
    assert not client.calls


class _FakeProxyClient:
    """Stub LavaClient whose boards map to a console connection command (None: the
    device has none), or to an exception if its dictionary can't be read."""

    def __init__(self, boards: dict[str, Any], count: int | None = None) -> None:
        self._boards = boards
        self._count = len(boards) if count is None else count
        self.filters: dict[str, Any] = {}

    def list_devices(self, limit: int = 50, **filters: Any) -> dict[str, Any]:
        self.filters = filters
        return {
            "count": self._count,
            "results": [{"hostname": host} for host in self._boards],
        }

    def console_connection_command(self, hostname: str) -> str | None:
        command = self._boards[hostname]
        if isinstance(command, Exception):
            raise command
        return command

    def console_endpoint(self, hostname: str) -> tuple[str, str] | None:
        return ser2net_endpoint(self.console_connection_command(hostname) or "")


def test_require_proxyable_console_refuses_a_type_without_consoles() -> None:
    client = _FakeProxyClient({"qemu-01": None, "qemu-02": None})
    with pytest.raises(ValueError, match="no 'qemu' device has a serial console"):
        _require_proxyable_console(client, "qemu")
    assert client.filters == {"device_type": "qemu"}
    # a board session only runs on tagged boards, so only those count
    with pytest.raises(ValueError, match="qemu-01 has no command to connect"):
        _require_proxyable_console(client, "qemu", None, "allow-remote-access")
    assert client.filters["tags__name"] == "allow-remote-access"


def test_require_proxyable_console_checks_only_the_named_device() -> None:
    client = _FakeProxyClient({"a": "telnet ser2net 7095", "b": "conserver b"})
    _require_proxyable_console(client, "board", "a")
    with pytest.raises(ValueError, match="'conserver b'"):
        _require_proxyable_console(client, "board", "b")


@pytest.mark.parametrize(
    "client",
    [
        # one usable console is enough: LAVA may pick that board
        _FakeProxyClient({"a": None, "b": "telnet ser2net 7095"}),
        # a board that can't be read may have one
        _FakeProxyClient({"a": None, "b": LavaError("forbidden")}),
        # and so may a board beyond the first page
        _FakeProxyClient({"a": None}, count=51),
        # no board at all is for LAVA to report
        _FakeProxyClient({}),
    ],
)
def test_require_proxyable_console_passes_unless_certain(client: Any) -> None:
    _require_proxyable_console(client, "board")


def test_require_test_services_device_passes_when_allowed() -> None:
    _require_test_services_device(_FakeServicesClient(allowed=True), "rb3g2-01")


def test_require_test_services_device_raises_when_disabled() -> None:
    with pytest.raises(PermissionError, match="allow_test_services"):
        _require_test_services_device(_FakeServicesClient(allowed=False), "rb3g2-01")


_BOARD = {"hostname": "rb3g2-01", "device_type": "qcs6490", "health": "Good"}


def test_require_session_device_passes_for_good_tagged_board() -> None:
    client = _FakeDeviceClient(_BOARD)
    _require_session_device(client, "qcs6490", "rb3g2-01", "allow-remote-access")
    # the tag is checked on that board, not just on its device-type
    assert client.calls[0]["hostname"] == "rb3g2-01"
    assert client.calls[0]["tags__name"] == "allow-remote-access"


def test_require_session_device_raises_for_unknown_board() -> None:
    with pytest.raises(ValueError, match="No device"):
        _require_session_device(_FakeDeviceClient(None), "qcs6490", "nope", "")


def test_require_session_device_raises_for_wrong_device_type() -> None:
    with pytest.raises(ValueError, match="device_type='qcs6490'"):
        _require_session_device(_FakeDeviceClient(_BOARD), "sm8550", "rb3g2-01", "")


def test_require_session_device_raises_when_not_schedulable() -> None:
    board = dict(_BOARD, health="Maintenance")
    with pytest.raises(PermissionError, match="Maintenance"):
        _require_session_device(_FakeDeviceClient(board), "qcs6490", "rb3g2-01", "")


def test_require_session_device_raises_when_untagged() -> None:
    client = _FakeDeviceClient(_BOARD, tagged=False)
    with pytest.raises(PermissionError, match="allow-remote-access"):
        _require_session_device(client, "qcs6490", "rb3g2-01", "allow-remote-access")


class _FakePerBoardServicesClient:
    """Stub for the device_type pre-flight: list_devices yields the given hostnames
    (insertion order = listing order) and allows_test_services is per host."""

    def __init__(self, enabled_by_host: dict) -> None:
        self._enabled = enabled_by_host
        self.calls: list[dict] = []

    def list_devices(
        self, device_type: object = None, limit: int = 50, **filters: object
    ) -> dict:
        self.calls.append({"device_type": device_type, "limit": limit, **filters})
        return {"results": [{"hostname": h} for h in self._enabled]}

    def allows_test_services(self, hostname: str) -> bool:
        return self._enabled[hostname]


def test_require_test_services_device_type_passes_if_any_board_enabled() -> None:
    # per-board setting: the first-listed board lacks it, a later one enables it —
    # must NOT refuse (regression: previously it checked only the first board).
    client = _FakePerBoardServicesClient({"qcs615-04": False, "qcs615-01": True})
    _require_test_services_device_type(client, "qcs615-ride", "allow-remote-access")
    # candidates are filtered by the remote-access tag the job pins to
    assert client.calls[0]["device_type"] == "qcs615-ride"
    assert client.calls[0]["tags__name"] == "allow-remote-access"


def test_require_test_services_device_type_raises_when_none_enabled() -> None:
    client = _FakePerBoardServicesClient({"qcs615-04": False, "qcs615-05": False})
    with pytest.raises(PermissionError, match="allow_test_services"):
        _require_test_services_device_type(client, "qcs615-ride", "allow-remote-access")


def test_require_test_services_device_type_noop_when_none_readable() -> None:
    # empty inventory -> best-effort skip, no refusal
    _require_test_services_device_type(
        _FakePerBoardServicesClient({}), "qcs615-ride", "allow-remote-access"
    )


def test_config_reads_lava_source_repo_and_ref(monkeypatch) -> None:
    monkeypatch.setenv("LAVA_SOURCE_REPO", "https://gitlab.com/lava/lava.git")
    monkeypatch.setenv("LAVA_SOURCE_REF", "2026.07")
    cfg = Config.from_env()
    assert cfg.lava_source_repo == "https://gitlab.com/lava/lava.git"
    assert cfg.lava_source_ref == "2026.07"


def test_config_reads_split_user_allowlists(monkeypatch) -> None:
    monkeypatch.setenv("LAVA_MCP_HTTP_ALLOW_USERS", "alice, bob")
    monkeypatch.setenv("LAVA_MCP_SSH_ALLOW_USERS", "alice")
    cfg = Config.from_env()
    assert cfg.http_allow_users == ("alice", "bob")
    assert cfg.ssh_allow_users == ("alice",)


def test_require_owner_enforces_session_ownership() -> None:
    _require_owner(_OwnedSession("alice"), "alice")  # owner ok
    _require_owner(_OwnedSession(None), "alice")  # unowned (legacy) ok
    with pytest.raises(PermissionError, match="another user"):
        _require_owner(_OwnedSession("bob"), "alice")


def test_enforce_user_allowlist() -> None:
    # empty allowlist is open: any user (or none) is fine
    _enforce_user_allowlist("alice", ())
    _enforce_user_allowlist(None, ())
    # configured allowlist admits members and rejects everyone else
    _enforce_user_allowlist("alice", ("alice", "bob"))
    with pytest.raises(PermissionError):
        _enforce_user_allowlist("mallory", ("alice", "bob"))
    with pytest.raises(PermissionError):
        _enforce_user_allowlist(None, ("alice",))


def test_build_shell_ssh_config_tunnels_over_ws_proxy() -> None:
    ws = "wss://lava.example.com/gateway-ssh"
    conf = build_shell_ssh_config("s-abc", "k.key", ws, 45678, "root")
    # the jump host reaches the gateway only over the WebSocket transport, via the
    # python proxy (not websocat)
    assert f"ProxyCommand python3 lava-ws-proxy {ws}" in conf
    assert "websocat" not in conf
    # the config tells the client where to fetch the proxy from the MCP
    assert "gateway-proxy" in conf and "curl -o lava-ws-proxy" in conf
    # ProxyJump then rides the reverse tunnel to the board container's sshd
    assert "ProxyJump gw-s-abc" in conf
    assert "Port 45678" in conf
    assert "User root" in conf
    # no direct-dial SSH port anywhere (WebSocket-only)
    assert "-p " not in conf
    assert "Port 22\n" not in conf


def test_build_console_ssh_command_tunnels_over_ws_proxy() -> None:
    ws = "wss://lava.example.com/gateway-ssh"
    cmd = build_console_ssh_command("s-xyz", "k.key", ws, 33333, "gw.example.com")
    assert f"ProxyCommand=python3 lava-ws-proxy {ws}" in cmd
    assert "websocat" not in cmd
    assert "-W 127.0.0.1:33333" in cmd
    assert "s-xyz@gw.example.com" in cmd
    # WebSocket-only: no `-p <port>` direct gateway dial
    assert "-p " not in cmd


def test_ws_not_configured_message_names_the_env_var() -> None:
    assert "LAVA_MCP_GATEWAY_WS_URL" in _WS_NOT_CONFIGURED


def test_build_console_ready_action_is_valid_and_interactive() -> None:
    import yaml

    block = build_console_ready_action(sentinel="MY_SENTINEL", timeout_minutes=70)
    parsed = yaml.safe_load(block)
    assert isinstance(parsed, list) and len(parsed) == 1
    action = parsed[0]["test"]
    assert action["timeout"]["minutes"] == 70
    steps = action["definitions"][0]["repository"]["run"]["steps"]
    # echoes the (matching) sentinel to unlock the proxy
    assert any("MY_SENTINEL" in s for s in steps)
    # holds with an interactive shell (no tick/keepalive loop)
    assert any("exec" in s and "-i" in s for s in steps)
    assert not any("sleep" in s for s in steps)


def test_console_ready_in_logs_ignores_env_declaration() -> None:
    sentinel = "LAVA_MCP_CONSOLE_WRITABLE"
    # the env var is echoed at job start — not readiness
    env_only = '- {"lvl":"debug","msg":"- CONSOLE_READY_SENTINEL=' + sentinel + '"}\n'
    assert console_ready_in_logs(env_only, sentinel) is False
    # board echoing it as console output = ready
    booted = env_only + '- {"lvl":"target","msg":"' + sentinel + '"}\n'
    assert console_ready_in_logs(booted, sentinel) is True
    # empty / absent
    assert console_ready_in_logs("", sentinel) is False
    assert console_ready_in_logs("no marker here", sentinel) is False


def test_build_console_services_action_is_pasteable_and_uses_configured_repo() -> None:
    import yaml

    repo = "https://github.com/example/lava-mcp.git"
    block = build_console_services_action(repo)
    # valid YAML the agent can paste straight into a job's actions list
    parsed = yaml.safe_load(block)
    assert isinstance(parsed, list) and len(parsed) == 1
    svc = parsed[0]["test"]["services"][0]
    assert svc["name"] == "ser2net-proxy"
    assert svc["repository"] == repo
    assert svc["path"] == "interactive/ser2net-proxy/docker-compose.yml"


def test_server_instructions_describe_both_ways_to_reach_a_board() -> None:
    """The server's instructions (surfaced to MCP clients) must explain both the
    container-beside-the-board and the serial-console ways, and steer agents to base
    the console deploy/boot on an existing job rather than authoring one."""
    server = build_server(Config(url="https://x", gateway_enabled=True))
    ins = server.instructions or ""
    # defines what LAVA is for clients unfamiliar with it
    assert "Linaro Automated Validation Architecture" in ins
    # both ways, and the on-board vs next-to-board distinction
    assert "open_board_session" in ins and "open_console_session" in ins
    assert "next to" in ins and "serial console" in ins.lower()
    # console deploy/boot must be seeded from a previous job whose deploy url matches
    # the target artifacts, keeping its auth headers
    assert "get_job_definition" in ins
    assert "deploy `url`" in ins
    assert "Authorization" in ins
    # board-session container is Debian; includes a build-a-tool example
    assert "Debian" in ins and "linux-msm/qdl" in ins
    # board-session power/recovery is via device commands on the worker
    assert "run_device_command" in ins and "power_on" in ins


def test_deploy_urls_from_definition_extracts_deploy_artifacts() -> None:
    defn = """
device_type: qcs615-ride
actions:
- test:
    services: [{name: x}]
- deploy:
    to: qdl
    socflash:
      headers: {Authorization: SECRET}
      url: https://host/a/b/qcs615-ride/core-image-base.rootfs.tar.gz
- boot:
    method: qdl
"""
    urls = deploy_urls_from_definition(defn)
    assert urls == ["https://host/a/b/qcs615-ride/core-image-base.rootfs.tar.gz"]
    # the Authorization header value is not a URL and must not be collected
    assert all(u.startswith("http") for u in urls)
    assert not deploy_urls_from_definition("not: [valid")


def test_url_match_score_prefers_same_filename_and_path() -> None:
    target = "https://h/x/meta-soc/28624135807-1/nodistro/qcs615-ride/img.rootfs.tar.gz"
    same_img_new_build = (
        "https://h/x/meta-soc/99999999999-2/nodistro/qcs615-ride/img.rootfs.tar.gz"
    )
    other_device = "https://h/x/meta-soc/28624135807-1/nodistro/sa8775p/other.img.gz"
    unrelated = "https://elsewhere/y/z/thing.bin"
    s_same = url_match_score(target, same_img_new_build)
    s_other = url_match_score(target, other_device)
    # same filename + device + host across a different build scores highest
    assert s_same > s_other > url_match_score(target, unrelated)


def test_find_boot_template_registered() -> None:
    server = build_server(Config(url="https://x"))
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert "find_boot_template" in names


@responses.activate
def test_list_jobs_filters_submitter_by_username() -> None:
    # LAVA matches a bare submitter= against the user id (HTTP 400 for a
    # name), so the tool must send submitter__username.
    responses.get(
        "https://lava.example/api/v0.2/jobs/",
        json={"count": 0, "next": None, "results": []},
    )
    server = build_server(Config(url="https://lava.example", token="t"))
    asyncio.run(server.call_tool("list_jobs", {"submitter": "alice"}))
    params = responses.calls[0].request.params
    assert params["submitter__username"] == "alice"
    assert "submitter" not in params


@responses.activate
def test_list_jobs_filters_on_device_and_health_check() -> None:
    responses.get(
        "https://lava.example/api/v0.2/jobs/",
        json={"count": 0, "next": None, "results": []},
    )
    server = build_server(Config(url="https://lava.example", token="t"))
    asyncio.run(
        server.call_tool("list_jobs", {"device": "rb1-08", "health_check": False})
    )
    params = responses.calls[0].request.params
    assert params["actual_device"] == "rb1-08"
    assert params["health_check"] == "false"


@responses.activate
def test_find_boot_template_filters_on_requested_device_type() -> None:
    # TestJob has no device_type field, and LAVA ignores undeclared filters,
    # so the device type must go in requested_device_type.
    responses.get(
        "https://x/api/v0.2/jobs/", json={"count": 0, "next": None, "results": []}
    )
    server = build_server(Config(url="https://x"))
    asyncio.run(
        server.call_tool(
            "find_boot_template",
            {"artifact_url": "https://h/img.gz", "device_type": "qemu"},
        )
    )
    params = responses.calls[0].request.params
    assert params["requested_device_type"] == "qemu"
    assert "device_type" not in params


def test_console_session_follows_a_different_job() -> None:
    # A console session pointed at another job (its job resubmitted onto another
    # board) must re-discover that board's ser2net port, not reuse the old one.
    from lava_mcp.gateway import SessionManager
    from lava_mcp.server import _adopt_console_job

    class _Gw:
        manager = SessionManager()

    session = _Gw.manager.create(kind="console")
    session.job_id, session.console_target = 729754, ("ser2net", "7202")
    _adopt_console_job(_Gw, session, 729754)
    assert session.console_target == ("ser2net", "7202")
    _adopt_console_job(_Gw, session, 729755)
    assert session.job_id == 729755
    assert session.console_target is None


def test_every_tool_has_a_title_and_hints() -> None:
    from lava_mcp.server import _TOOL_INFO

    server = build_server(
        Config(
            url="https://x",
            gateway_enabled=True,
            artifacts_enabled=True,
            artifact_base_url="https://h/mcp/artifacts",
            bug_reports_enabled=True,
        )
    )
    tools = asyncio.run(server.list_tools())
    assert tools
    for t in tools:
        assert t.title, t.name
        assert t.annotations is not None and t.annotations.open_world_hint
    hints = {t.name: t.annotations for t in tools}
    assert hints["list_jobs"].read_only_hint
    assert (
        hints["cancel_job"].destructive_hint and not hints["cancel_job"].read_only_hint
    )
    assert not hints["submit_job"].read_only_hint
    assert set(hints) <= set(_TOOL_INFO)


@responses.activate
def test_tool_failures_keep_lavas_reason() -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    responses.get(
        "https://x/api/v0.2/tags/",
        json={"detail": "Authentication credentials were not provided."},
        status=403,
    )
    server = build_server(Config(url="https://x"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(server.call_tool("list_tags", {}))
    assert "403" in str(exc.value)
    assert "Authentication credentials were not provided" in str(exc.value)


@responses.activate
def test_tool_calls_are_logged_with_outcome_and_duration(caplog) -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    responses.get("https://x/api/v0.2/tags/", json={"results": [], "next": None})
    server = build_server(Config(url="https://x"))
    with caplog.at_level("INFO", logger="lava_mcp"):
        asyncio.run(server.call_tool("list_tags", {}))
        responses.replace(responses.GET, "https://x/api/v0.2/tags/", status=500)
        with pytest.raises(ToolError):
            asyncio.run(server.call_tool("list_tags", {}))
    lines = [m for m in caplog.messages if m.startswith("tool list_tags")]
    assert len(lines) == 2
    assert lines[0].startswith("tool list_tags ok in ")
    assert lines[1].startswith("tool list_tags failed in ")


@responses.activate
def test_token_registration_failure_does_not_log_lava_reply(tmp_path, caplog) -> None:
    responses.get(
        "https://lava.example/api/v0.2/system/whoami/", json={"user": "alice"}
    )
    responses.post(
        "https://lava.example/api/v0.2/remote-artifact-tokens/",
        status=400,
        body="rejected token fake-reply-text",
    )
    server = build_server(
        Config(
            url="https://lava.example",
            token="t",
            artifacts_enabled=True,
            artifact_dir=str(tmp_path),
            artifact_base_url="https://mcp.example/mcp/artifacts",
        )
    )
    with caplog.at_level("WARNING", logger="lava_mcp"):
        asyncio.run(
            server.call_tool(
                "create_artifact_upload", {"filename": "a.bin", "size_bytes": 10}
            )
        )
    assert "token registration failed (HTTP 400)" in caplog.text
    assert "fake-reply-text" not in caplog.text
