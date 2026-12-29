from __future__ import annotations

from typing import Any

import pytest
import responses

from lava_mcp import client as client_module
from lava_mcp.client import (
    LavaClient,
    LavaError,
    client_from,
    device_dict_allows_test_services,
    ser2net_endpoint,
)
from lava_mcp.config import Config


def test_ser2net_endpoint_parses_only_proxyable_ser2net_commands() -> None:
    # proxyable: telnet/nc/ncat to a ser2net endpoint
    assert ser2net_endpoint("telnet ser2net 7095") == ("ser2net", "7095")
    assert ser2net_endpoint("nc ser2net 7010") == ("ser2net", "7010")
    assert ser2net_endpoint("ncat ser2net.lab 7000") == ("ser2net.lab", "7000")
    # NOT proxyable: another lab's tooling / non-ser2net host / malformed
    assert ser2net_endpoint("telnet termserv 4001") is None  # not ser2net
    assert ser2net_endpoint("minicom -D /dev/ttyUSB0") is None
    assert ser2net_endpoint("ssh console@host") is None
    assert ser2net_endpoint("telnet ser2net") is None  # no port
    assert ser2net_endpoint("") is None


def test_device_dict_allows_test_services() -> None:
    assert device_dict_allows_test_services(
        "parameters:\n  allow_test_services: True\n"
    )
    # lowercase yaml bool is fine (both parse to Python True)
    assert device_dict_allows_test_services(
        "parameters:\n  allow_test_services: true\n"
    )
    # explicitly disabled, absent, or no parameters block → not allowed
    assert not device_dict_allows_test_services(
        "parameters:\n  allow_test_services: false\n"
    )
    assert not device_dict_allows_test_services("parameters:\n  interfaces: {}\n")
    assert not device_dict_allows_test_services("actions: {}\n")
    assert not device_dict_allows_test_services("")


def test_client_from_pins_configured_url_but_uses_client_token() -> None:
    # A deployment pinned to a LAVA instance (LAVA_URL set) ignores any client
    # X-Lava-Url, but still authenticates as the client via X-Lava-Token.
    cfg = Config(url="https://pinned.example.com", token="deftok")
    c = client_from(
        cfg, {"x-lava-url": "https://elsewhere.example.com", "x-lava-token": "htok"}
    )
    assert c.base.startswith("https://pinned.example.com/api/")
    assert c.session.headers["Authorization"] == "Token htok"


def test_client_from_uses_header_url_when_not_pinned() -> None:
    # No LAVA_URL configured (fully multi-tenant): the client supplies the target.
    c = client_from(
        Config(url=""),
        {"x-lava-url": "https://chosen.example.com", "x-lava-token": "htok"},
    )
    assert c.base.startswith("https://chosen.example.com/api/")
    assert c.session.headers["Authorization"] == "Token htok"


def test_client_from_falls_back_to_config() -> None:
    cfg = Config(url="https://default.example.com", token="deftok")
    c = client_from(cfg, None)
    assert c.base.startswith("https://default.example.com/api/")


@pytest.mark.parametrize("headers", [None, {}, {"x-lava-url": "https://x.example"}])
def test_client_from_never_uses_server_token_over_http(
    headers: dict[str, str] | None,
) -> None:
    # Over HTTP a client without X-Lava-Token must be anonymous, not act as the
    # server's configured LAVA user.
    cfg = Config(
        url="https://pinned.example.com", token="deftok", transport="streamable-http"
    )
    c = client_from(cfg, headers)
    assert "Authorization" not in c.session.headers


def test_client_from_requires_a_url() -> None:
    with pytest.raises(LavaError):
        client_from(Config(url=""), {})


BASE = "https://lava.example.com/api/v0.2/"


@pytest.fixture
def client() -> LavaClient:
    return LavaClient(Config(url="https://lava.example.com", token="secret"))


@responses.activate
def test_whoami_sets_token_header(client: LavaClient) -> None:
    responses.get(BASE + "system/whoami/", json={"user": "matt"})
    assert client.whoami() == {"user": "matt"}
    assert responses.calls[0].request.headers["Authorization"] == "Token secret"


@responses.activate
def test_version(client: LavaClient) -> None:
    responses.get(BASE + "system/version/", json={"version": "2026.05"})
    assert client.version()["version"] == "2026.05"


@responses.activate
def test_is_admin_true_when_superuser_endpoint_allows(client: LavaClient) -> None:
    # 200 from the superuser-only users/ viewset => caller is a LAVA admin
    responses.get(BASE + "users/", json={"count": 0, "results": []}, status=200)
    assert client.is_admin() is True


@responses.activate
def test_is_admin_false_on_forbidden(client: LavaClient) -> None:
    # 403 => authenticated but not a superuser
    responses.get(BASE + "users/", json={"detail": "forbidden"}, status=403)
    assert client.is_admin() is False


@responses.activate
def test_is_admin_raises_on_other_status(client: LavaClient) -> None:
    # anything else (e.g. 401 bad token) must raise so a gate fails closed
    responses.get(BASE + "users/", json={"detail": "bad token"}, status=401)
    with pytest.raises(LavaError):
        client.is_admin()


@responses.activate
def test_list_devices_pagination(client: LavaClient) -> None:
    responses.get(
        BASE + "devices/",
        json={
            "count": 2,
            "next": None,
            "results": [{"hostname": "a"}, {"hostname": "b"}],
        },
    )
    out = client.list_devices(limit=50, health="Good")
    assert out["count"] == 2
    assert [d["hostname"] for d in out["results"]] == ["a", "b"]
    # filters + limit are passed as query params, None values dropped
    assert responses.calls[0].request.params == {"limit": "50", "health": "Good"}


@responses.activate
def test_list_jobs_forwards_metadata_filters(client: LavaClient) -> None:
    responses.get(BASE + "jobs/", json={"count": 0, "next": None, "results": []})
    # a hyphenated, django-lookup'd metadata key (as the server tool builds) reaches
    # LAVA verbatim as a query param — matches the real prod key `build-commit`.
    client.list_jobs(limit=10, state="Finished", **{"metadata__build-commit": "abc123"})
    params = responses.calls[0].request.params
    assert params["metadata__build-commit"] == "abc123"
    assert params["state"] == "Finished"
    assert params["limit"] == "10"


@responses.activate
def test_list_workers_drops_token(client: LavaClient) -> None:
    # LAVA returns each worker's token to superusers; it must not reach agents.
    worker = {"hostname": "w1", "state": "Online", "token": "secret"}
    responses.get(
        BASE + "workers/", json={"count": 1, "next": None, "results": [worker]}
    )
    listed = client.list_workers()["results"][0]
    assert "token" not in listed and listed["hostname"] == "w1"


@responses.activate
def test_list_remote_artifact_tokens(client: LavaClient) -> None:
    responses.get(
        BASE + "remote-artifact-tokens/",
        json={
            "count": 2,
            "results": [
                {"name": "gitlab", "token": "S1"},
                {"name": "osf", "token": "S2"},
            ],
        },
    )
    out = client.list_remote_artifact_tokens()
    assert [t["name"] for t in out["results"]] == ["gitlab", "osf"]
    assert responses.calls[0].request.method == "GET"


@responses.activate
def test_get_job_definition_uses_original(client: LavaClient) -> None:
    responses.get(
        BASE + "jobs/42/",
        json={"id": 42, "original_definition": "job_name: x", "definition": None},
    )
    assert client.get_job_definition(42) == "job_name: x"


@responses.activate
def test_get_job_logs_returns_text(client: LavaClient) -> None:
    responses.get(BASE + "jobs/42/logs/", body="- {lvl: info, msg: hello}\n")
    assert "hello" in client.get_job_logs(42, start=0, end=10)


@responses.activate
def test_submit_job(client: LavaClient) -> None:
    responses.post(BASE + "jobs/", json={"message": "ok", "job_ids": [7]}, status=201)
    assert client.submit_job("job_name: x")["job_ids"] == [7]
    assert responses.calls[0].request.body is not None


@responses.activate
def test_cancel_job_uses_post(client: LavaClient) -> None:
    # Current LAVA's cancel action is POST-only.
    responses.post(BASE + "jobs/7/cancel/", json={"message": "Job cancel signal sent."})
    assert "cancel" in client.cancel_job(7)["message"].lower()
    assert [c.request.method for c in responses.calls] == ["POST"]


@responses.activate
def test_cancel_job_falls_back_to_get_on_405(client: LavaClient) -> None:
    # Older LAVA exposed cancel as GET-only and answers a POST with 405.
    responses.post(BASE + "jobs/7/cancel/", status=405)
    responses.get(BASE + "jobs/7/cancel/", json={"message": "Job cancel signal sent."})
    assert "cancel" in client.cancel_job(7)["message"].lower()
    assert [c.request.method for c in responses.calls] == ["POST", "GET"]


@responses.activate
def test_cancel_job_does_not_retry_other_errors(client: LavaClient) -> None:
    responses.post(BASE + "jobs/7/cancel/", status=404)
    with pytest.raises(LavaError):
        client.cancel_job(7)
    assert len(responses.calls) == 1


@responses.activate
def test_resubmit_job_uses_post(client: LavaClient) -> None:
    responses.post(BASE + "jobs/7/resubmit/", json={"message": "ok", "job_ids": [8]})
    assert client.resubmit_job(7)["job_ids"] == [8]
    assert responses.calls[0].request.method == "POST"


@responses.activate
def test_http_error_raises_lavaerror(client: LavaClient) -> None:
    responses.get(BASE + "jobs/999/", json={"detail": "Not found"}, status=404)
    with pytest.raises(LavaError) as exc:
        client.get_job(999)
    assert "404" in str(exc.value)


@pytest.fixture(autouse=True)
def _fresh_dashboard_modes() -> None:
    client_module._DASHBOARD_MODES.clear()


def _mode(summary: int) -> None:
    responses.get(BASE + "devicetypes/summary/", json=[], status=summary)


@responses.activate
def test_anonymous_dashboard_no_auth_header() -> None:
    client = LavaClient(Config(url="https://lava.example.com"))  # no token
    _mode(404)
    responses.get(BASE + "jobs/", json={"count": 0, "results": []})
    client.dashboard_queue()
    assert all("Authorization" not in c.request.headers for c in responses.calls)


@responses.activate
def test_dashboards_use_v02_where_the_summary_exists(client: LavaClient) -> None:
    _mode(200)
    summary = [{"name": "qemu", "running_jobs": 1, "queued_jobs": 2}]
    responses.replace(responses.GET, BASE + "devicetypes/summary/", json=summary)
    responses.get(
        BASE + "jobs/",
        json={
            "count": 2,
            "results": [
                {"id": 7, "priority": 100, "state": "Submitted", "definition": "x"},
                {"id": 5, "priority": 50, "state": "Submitted"},
            ],
        },
    )
    responses.get(
        BASE + "devices/",
        json={
            "count": 2,
            "next": None,
            "results": [
                {"hostname": "a", "health": "Good", "device_type": "qemu"},
                {"hostname": "b", "health": "Retired", "device_type": "qemu"},
            ],
        },
    )
    assert client.dashboard_running() == summary
    queue = client.dashboard_queue()
    assert queue["count"] == 2
    assert [(j["id"], j["queue_position"]) for j in queue["results"]] == [
        (7, 1),
        (5, 2),
    ]
    assert "definition" not in queue["results"][0]
    jobs_call = next(c for c in responses.calls if "/jobs/" in c.request.url)
    assert jobs_call.request.params["ordering"] == "-priority,submit_time"
    assert jobs_call.request.params["state"] == "Submitted"
    health = client.dashboard_lab_health()
    assert [d["hostname"] for d in health] == ["a"]
    assert not any("/v0.3/" in c.request.url for c in responses.calls)


@responses.activate
def test_dashboard_mode_is_probed_once(client: LavaClient) -> None:
    _mode(404)
    responses.get(BASE + "devices/", json={"count": 0, "next": None, "results": []})
    client.dashboard_lab_health()
    client.dashboard_lab_health()
    probes = [c for c in responses.calls if "summary" in c.request.url]
    assert len(probes) == 1
    assert not any("/v0.3/" in c.request.url for c in responses.calls)


@responses.activate
def test_running_is_counted_from_listings_on_stock_lava(client: LavaClient) -> None:
    _mode(404)
    responses.get(
        BASE + "devicetypes/",
        json={
            "count": 2,
            "next": None,
            "results": [{"name": "qemu"}, {"name": "hidden", "display": False}],
        },
    )
    responses.get(
        BASE + "devices/",
        json={
            "count": 3,
            "next": None,
            "results": [
                {"hostname": "a", "device_type": "qemu", "state": "Running"},
                {"hostname": "b", "device_type": "qemu", "state": "Reserved"},
                {"hostname": "c", "device_type": "hidden", "state": "Running"},
            ],
        },
    )
    responses.get(
        BASE + "jobs/",
        json={
            "count": 1,
            "next": None,
            "results": [{"id": 1, "requested_device_type": "qemu"}],
        },
    )
    assert client.dashboard_running() == [
        {
            "name": "qemu",
            "running_jobs": 1,
            "running_devices": 1,
            "reserved_devices": 1,
        }
    ]


@responses.activate
def test_allows_test_services_reads_device_dictionary(client: LavaClient) -> None:
    responses.get(
        BASE + "devices/rb3g2-01/dictionary/",
        body="parameters:\n  allow_test_services: True\n",
    )
    assert client.allows_test_services("rb3g2-01") is True
    assert responses.calls[0].request.params == {"render": "true"}


@responses.activate
def test_allows_test_services_false_when_unset(client: LavaClient) -> None:
    responses.get(
        BASE + "devices/rb3g2-02/dictionary/",
        body="parameters:\n  interfaces: {}\n",
    )
    assert client.allows_test_services("rb3g2-02") is False


@responses.activate
def test_remote_artifact_token_add_and_delete(client: LavaClient) -> None:
    # register a named token (LAVA substitutes it into deploy headers at download)
    responses.post(BASE + "remote-artifact-tokens/", json={}, status=201)
    client.add_remote_artifact_token("lava-mcp-artifact-abc", "s3cret")
    body = responses.calls[0].request.body
    assert b"lava-mcp-artifact-abc" in body and b"s3cret" in body
    # delete by name
    responses.delete(BASE + "remote-artifact-tokens/lava-mcp-artifact-abc/", status=204)
    client.delete_remote_artifact_token("lava-mcp-artifact-abc")
    assert responses.calls[1].request.method == "DELETE"


@responses.activate
def test_get_qdl_info_parses_rendered_dictionary(client: LavaClient) -> None:
    rendered = """
actions:
  deploy:
    methods:
      qdl: {parameters: {flash_cmds_order: [boot]}}
      fastboot: {}
  boot:
    methods:
      qdl: {}
      fastboot: {}
"""
    responses.get(BASE + "devices/rb3g2-01/dictionary/", body=rendered)
    info = client.get_qdl_info("rb3g2-01")
    assert info["supports_qdl"] is True
    assert info["deploy_methods"] == ["fastboot", "qdl"]
    assert responses.calls[0].request.params == {"render": "true"}


@responses.activate
def test_job_records_drop_token(client: LavaClient) -> None:
    # LAVA returns the job token to superusers; it must not reach agents.
    job = {"id": 7, "state": "Finished", "token": "secret"}
    responses.get(BASE + "jobs/", json={"count": 1, "next": None, "results": [job]})
    responses.get(BASE + "jobs/7/", json=job)
    listed = client.list_jobs()["results"][0]
    assert "token" not in listed and listed["id"] == 7
    fetched = client.get_job(7)
    assert "token" not in fetched and fetched["state"] == "Finished"


@responses.activate
def test_log_count_uses_the_count_endpoint(client: LavaClient) -> None:
    responses.get(BASE + "jobs/7/logs/count/", json={"lines": 42})
    assert client.get_job_log_count(7) == 42
    assert len(responses.calls) == 1


@responses.activate
def test_log_count_probes_without_the_count_endpoint(client: LavaClient) -> None:
    lines = 37

    def logs(request):
        start = int(request.params["start"])
        return (200, {}, "- line\n") if start < lines else (404, {}, "")

    responses.get(BASE + "jobs/7/logs/count/", status=404)
    responses.get(BASE + "jobs/7/", json={"id": 7, "state": "Running"})
    responses.add_callback(responses.GET, BASE + "jobs/7/logs/", callback=logs)
    assert client.get_job_log_count(7) == lines


@responses.activate
def test_log_count_of_an_unknown_job_raises(client: LavaClient) -> None:
    responses.get(BASE + "jobs/7/logs/count/", status=404)
    responses.get(BASE + "jobs/7/", status=404)
    with pytest.raises(LavaError):
        client.get_job_log_count(7)


@responses.activate
def test_tail_reads_the_last_lines(client: LavaClient) -> None:
    responses.get(BASE + "jobs/7/logs/count/", json={"lines": 100})
    responses.get(BASE + "jobs/7/logs/", body="tail")
    assert client.get_job_tail(7, 10) == "tail"
    assert responses.calls[-1].request.params == {"start": "90", "end": "100"}


@responses.activate
def test_configuration_from_the_endpoint(client: LavaClient) -> None:
    conf = {"definition": "d", "device": "x", "dispatcher": None, "env": "e"}
    responses.get(BASE + "jobs/7/configuration/", json={**conf, "env_dut": None})
    assert client.get_job_configuration(7)["device"] == "x"


@responses.activate
def test_configuration_falls_back_to_the_definition(client: LavaClient) -> None:
    responses.get(BASE + "jobs/7/configuration/", status=404)
    responses.get(
        BASE + "jobs/7/", json={"id": 7, "state": "Finished", "definition": "d"}
    )
    out = client.get_job_configuration(7)
    assert out["definition"] == "d" and out["device"] is None and "note" in out


@responses.activate
def test_configuration_of_a_queued_job_raises(client: LavaClient) -> None:
    responses.get(BASE + "jobs/7/configuration/", status=404)
    responses.get(BASE + "jobs/7/", json={"id": 7, "state": "Submitted"})
    with pytest.raises(LavaError, match="not started"):
        client.get_job_configuration(7)


@responses.activate
def test_find_job_errors(client: LavaClient) -> None:
    log = "\n".join(
        [
            '- {"dt": "t0", "lvl": "info", "msg": "start"}',
            '- {"dt": "t1", "lvl": "error", "msg": "boom"}',
            "- {dt: t2, lvl: exception, msg: crash}",
            "not a log line",
        ]
    )
    responses.get(
        BASE + "jobs/7/",
        json={
            "id": 7,
            "state": "Finished",
            "health": "Incomplete",
            "failure_comment": "bad",
        },
    )
    responses.get(BASE + "jobs/7/logs/", body=log)
    responses.get(
        BASE + "jobs/7/tests/",
        json={"count": 1, "results": [{"id": 3, "name": "t", "suite": 9}]},
    )
    responses.get(
        BASE + "jobs/7/suites/",
        json={"count": 1, "results": [{"id": 9, "name": "0_smoke"}]},
    )
    out = client.find_job_errors(7)
    assert out["error_count"] == 2
    assert [e["line"] for e in out["errors"]] == [1, 2]
    assert out["failed_tests"] == [{"suite": "0_smoke", "name": "t", "id": 3}]
    assert out["failure_comment"] == "bad"
    tests_call = [c for c in responses.calls if "/tests/" in c.request.url][0]
    assert tests_call.request.params["result"] == "fail"


@responses.activate
def test_job_stats(client: LavaClient) -> None:
    counts = {"Complete": 8, "Incomplete": 2, "Canceled": 0}

    def jobs(request):
        p = request.params
        assert p["requested_device_type__name"] == "qemu"
        if "description__startswith" in p:
            return 200, {}, '{"count": 0, "results": []}'
        if p.get("state") == "Finished":
            assert "end_time__gt" in p
            return 200, {}, '{"count": %d, "results": []}' % counts[p["health"]]
        return 200, {}, '{"count": 1, "results": []}'

    responses.add_callback(responses.GET, BASE + "jobs/", callback=jobs)
    out = client.job_stats(device_type="qemu")
    assert out["finished"] == counts
    assert out["complete_rate"] == 0.8
    assert out["queued"] == 1 and out["running"] == 1


def _stats_with_sessions(request: Any) -> tuple[int, dict, str]:
    counts = {"Complete": 8, "Incomplete": 2, "Canceled": 1}
    sessions = {"Complete": 3, "Incomplete": 1, "Canceled": 0}
    p = request.params
    if p.get("state") != "Finished":
        return 200, {}, '{"count": 0, "results": []}'
    if p.get("description__startswith") == "lava-mcp interactive":
        return 200, {}, '{"count": %d, "results": []}' % sessions[p["health"]]
    return 200, {}, '{"count": %d, "results": []}' % counts[p["health"]]


@responses.activate
def test_job_stats_leaves_out_session_jobs(client: LavaClient) -> None:
    responses.add_callback(responses.GET, BASE + "jobs/", callback=_stats_with_sessions)
    out = client.job_stats()
    assert out["finished"] == {"Complete": 5, "Incomplete": 1, "Canceled": 1}
    assert out["sessions_finished"] == {"Complete": 3, "Incomplete": 1, "Canceled": 0}
    assert out["complete_rate"] == round(5 / 7, 3)


@responses.activate
def test_job_stats_can_include_session_jobs(client: LavaClient) -> None:
    responses.add_callback(responses.GET, BASE + "jobs/", callback=_stats_with_sessions)
    out = client.job_stats(include_sessions=True)
    assert out["finished"] == {"Complete": 8, "Incomplete": 2, "Canceled": 1}


@responses.activate
def test_job_stats_for_health_checks_skips_the_session_count(
    client: LavaClient,
) -> None:
    responses.add_callback(responses.GET, BASE + "jobs/", callback=_stats_with_sessions)
    out = client.job_stats(health_check=True)
    assert out["sessions_finished"] == {}
    assert not any(
        "description__startswith" in c.request.params for c in responses.calls
    )


# built in pieces so the private-key hook doesn't take it for a real key
_PEM_LABEL = "OPENSSH " + "PRIVATE KEY"
FAKE_PEM = (
    f"-----BEGIN {_PEM_LABEL}-----\n\n"
    "          FAKEKEYLINEONE\n\n"
    "          FAKEKEYLINETWO\n\n"
    f"          -----END {_PEM_LABEL}-----"
)


@responses.activate
def test_job_definitions_lose_session_private_keys(client: LavaClient) -> None:
    definition = (
        "environment:\n  SESSION_PRIVATE_KEY_B64: RkFLRUtFWQ==\n"
        f"parameters:\n  SESSION_PRIVATE_KEY: '{FAKE_PEM}\n\n          '\n"
        "  SESSION_PUBLIC_KEY: ssh-ed25519 AAAAFAKE\n"
    )
    job = {"id": 9, "definition": definition, "original_definition": definition}
    responses.get(BASE + "jobs/9/", json=job)
    responses.get(BASE + "jobs/", json={"count": 1, "results": [dict(job)]})
    responses.get(BASE + "jobs/9/configuration/", json={"definition": definition})
    texts = [
        client.get_job_definition(9),
        client.list_jobs()["results"][0]["definition"],
        client.get_job_configuration(9)["definition"],
    ]
    for text in texts:
        assert "FAKEKEY" not in text and "RkFLRUtFWQ" not in text
        assert "<private key removed>" in text
        assert "ssh-ed25519 AAAAFAKE" in text  # public keys stay


@responses.activate
def test_list_jobs_drops_extra_definitions(client: LavaClient) -> None:
    # list_jobs leaves the large definition copies to get_job/get_job_definition.
    job = {
        "id": 7,
        "definition": "job_name: x",
        "original_definition": "job_name: x",
        "multinode_definition": "job_name: x",
    }
    responses.get(BASE + "jobs/", json={"count": 1, "next": None, "results": [job]})
    responses.get(BASE + "jobs/7/", json=dict(job))
    listed = client.list_jobs()["results"][0]
    assert "original_definition" not in listed
    assert "multinode_definition" not in listed
    assert listed["definition"] == "job_name: x"
    fetched = client.get_job(7)
    assert fetched["original_definition"] == "job_name: x"
    assert client.get_job_definition(7) == "job_name: x"


@responses.activate
def test_list_jobs_can_leave_out_definition(client: LavaClient) -> None:
    job = {
        "id": 7,
        "definition": "job_name: x",
        "original_definition": "job_name: x",
        "multinode_definition": "job_name: x",
    }
    responses.get(BASE + "jobs/", json={"count": 1, "next": None, "results": [job]})
    page = client.list_jobs(include_definition=False, definition__contains="x")
    listed = page["results"][0]
    assert listed == {"id": 7}
    # definition* query filters still reach LAVA alongside the flag.
    params = responses.calls[0].request.params
    assert params["definition__contains"] == "x"
    assert "include_definition" not in params
