"""Thin synchronous client for the LAVA REST API (v0.2/v0.3)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from urllib.parse import urljoin

import requests
import yaml

from .config import Config


class LavaError(RuntimeError):
    """Raised when a LAVA REST call fails."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def client_from(cfg: Config, headers: Mapping[str, str] | None = None) -> "LavaClient":
    """Build a LavaClient for one request.

    The LAVA *target* is normally pinned server-side: a deployment sets
    ``LAVA_URL`` to the instance it fronts, so that URL is authoritative and
    clients only send their own ``X-Lava-Token`` (acting as their own LAVA user).
    Only when no ``LAVA_URL`` is configured (fully multi-tenant) does the client
    supply the target via an ``X-Lava-Url`` header. The token likewise falls back
    to the server's configured ``LAVA_TOKEN`` for local stdio use.
    """
    header_url = headers.get("x-lava-url") if headers else None
    header_token = headers.get("x-lava-token") if headers else None
    url = cfg.url or header_url
    token = header_token or cfg.token
    if not url:
        raise LavaError(
            "No LAVA URL: set LAVA_URL on the server to pin it to a LAVA "
            "instance, or send an 'X-Lava-Url' header (with 'X-Lava-Token')."
        )
    return LavaClient(replace(cfg, url=url, token=token))


class LavaClient:
    """Wraps the LAVA REST API with the operations lava-mcp exposes.

    Authentication uses ``Authorization: Token <secret>`` when a token is set;
    a few endpoints (version, dashboards) work anonymously.
    """

    def __init__(self, config: Config, session: requests.Session | None = None):
        self.config = config
        self.session = session or requests.Session()
        # base ends with a slash so urljoin appends relative paths correctly
        self.base = f"{config.url.rstrip('/')}/api/{config.api_version}/"
        if config.token:
            self.session.headers["Authorization"] = f"Token {config.token}"

    # -- low level ---------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> requests.Response:
        url = urljoin(self.base, path.lstrip("/"))
        try:
            resp = self.session.request(
                method,
                url,
                params=_clean(params),
                json=json,
                timeout=self.config.timeout,
            )
        except requests.RequestException as exc:
            raise LavaError(f"request to {url} failed: {exc}") from exc
        if resp.status_code >= 400:
            raise LavaError(
                f"{method} {url} -> HTTP {resp.status_code}: {resp.text[:500]}",
                status=resp.status_code,
            )
        return resp

    def _get_json(self, path: str, **params: Any) -> Any:
        return self._request("GET", path, params=params).json()

    def _list(self, path: str, limit: int, **params: Any) -> dict[str, Any]:
        """Return a single page: {count, results} (LimitOffsetPagination)."""
        data = self._get_json(path, limit=limit, **params)
        if isinstance(data, dict) and "results" in data:
            return {"count": data.get("count"), "results": data["results"]}
        return {"count": len(data), "results": data}

    # -- system ------------------------------------------------------------
    def whoami(self) -> Any:
        return self._get_json("system/whoami/")

    def version(self) -> Any:
        return self._get_json("system/version/")

    def is_admin(self) -> bool:
        """Whether the caller's token authenticates as a LAVA superuser (admin).

        LAVA exposes no self-service admin flag — ``system/whoami/`` returns the
        username only, and the ``users/`` records that carry ``is_superuser`` are
        behind a superuser-only viewset. So this probes that viewset: ``GET users/``
        answers 200 for a superuser and 403 for anyone else. 200 -> True, 403 ->
        False; any other status (e.g. 401 for a bad token) raises, so a gate built on
        this fails closed rather than silently granting or denying.
        """
        url = urljoin(self.base, "users/")
        try:
            resp = self.session.request(
                "GET", url, params={"limit": 1}, timeout=self.config.timeout
            )
        except requests.RequestException as exc:
            raise LavaError(f"request to {url} failed: {exc}") from exc
        if resp.status_code == 200:
            return True
        if resp.status_code == 403:
            return False
        raise LavaError(
            f"GET {url} -> HTTP {resp.status_code}: {resp.text[:200]}"
        )

    # -- inventory ---------------------------------------------------------
    def list_devices(self, limit: int = 50, **filters: Any) -> dict[str, Any]:
        return self._list("devices/", limit, **filters)

    def get_device(self, hostname: str) -> Any:
        return self._get_json(f"devices/{hostname}/")

    def get_device_dictionary(self, hostname: str, render: bool = False) -> str:
        params = {"render": "true"} if render else None
        return self._request(
            "GET", f"devices/{hostname}/dictionary/", params=params
        ).text

    def get_qdl_info(self, hostname: str) -> dict[str, Any]:
        """Summarise a device's QDL/flash capability from its rendered config."""
        data = yaml.safe_load(self.get_device_dictionary(hostname, render=True)) or {}
        actions = data.get("actions", {}) if isinstance(data, dict) else {}
        deploy = actions.get("deploy", {}).get("methods", {}) or {}
        boot = actions.get("boot", {}).get("methods", {}) or {}
        return {
            "hostname": hostname,
            "supports_qdl": "qdl" in deploy or "qdl" in boot,
            "qdl_deploy": deploy.get("qdl"),
            "qdl_boot": boot.get("qdl"),
            "deploy_methods": sorted(deploy.keys()),
            "boot_methods": sorted(boot.keys()),
        }

    def console_connection_command(self, hostname: str) -> str | None:
        """The device's primary serial-console connect command, verbatim from its
        rendered dictionary (e.g. ``telnet ser2net 7095``). Returns None if none.

        This is per-board — the port in particular is fixed to the physical board — so
        it is only meaningful for a specific device, not a device-type.
        """
        data = yaml.safe_load(self.get_device_dictionary(hostname, render=True)) or {}
        commands = data.get("commands", {}) if isinstance(data, dict) else {}
        conns = commands.get("connections", {}) or {}
        cmd: Any = None
        for conn in conns.values():
            if isinstance(conn, dict) and "primary" in (conn.get("tags") or []):
                cmd = conn.get("connect")
                break
        if cmd is None and conns:
            first = next(iter(conns.values()))
            cmd = first.get("connect") if isinstance(first, dict) else None
        if cmd is None:
            cmd = commands.get("connect")
        return cmd if isinstance(cmd, str) else None

    def console_endpoint(self, hostname: str) -> tuple[str, str] | None:
        """(host, port) of the device's serial console IF it is a proxyable ser2net
        endpoint (see ``ser2net_endpoint``), else None."""
        return ser2net_endpoint(self.console_connection_command(hostname) or "")

    def allows_test_services(self, hostname: str) -> bool:
        """True if the device opts into LAVA Test Services (``allow_test_services``).

        Needed for the serial-console proxy, which runs as a Test Services container
        on the worker; LAVA only permits that on opted-in devices.
        """
        return device_dict_allows_test_services(
            self.get_device_dictionary(hostname, render=True)
        )

    def list_device_types(self, limit: int = 100, **filters: Any) -> dict[str, Any]:
        return self._list("devicetypes/", limit, **filters)

    def list_workers(self, limit: int = 100) -> dict[str, Any]:
        page = self._list("workers/", limit)
        page["results"] = [_without_worker_token(w) for w in page["results"]]
        return page

    # -- jobs --------------------------------------------------------------
    def list_jobs(
        self, limit: int = 25, *, include_definition: bool = True, **filters: Any
    ) -> dict[str, Any]:
        page = self._list("jobs/", limit, **filters)
        page["results"] = [
            _without_list_only_fields(_without_job_token(job), include_definition)
            for job in page["results"]
        ]
        return page

    def get_job(self, job_id: int | str) -> Any:
        return _without_job_token(self._get_json(f"jobs/{job_id}/"))

    def get_job_definition(self, job_id: int | str) -> str:
        job = self.get_job(job_id)
        return job.get("original_definition") or job.get("definition") or ""

    def get_job_logs(
        self, job_id: int | str, start: int | None = None, end: int | None = None
    ) -> str:
        return self._request(
            "GET", f"jobs/{job_id}/logs/", params={"start": start, "end": end}
        ).text

    def get_job_results(self, job_id: int | str, limit: int = 200) -> dict[str, Any]:
        return self._list(f"jobs/{job_id}/tests/", limit)

    # -- dashboards (v0.3) -------------------------------------------------
    def dashboard_queue(self) -> Any:
        return self._get_json("dashboard/queue/")

    def dashboard_running(self) -> Any:
        return self._get_json("dashboard/running/")

    def dashboard_lab_health(self) -> Any:
        return self._get_json("dashboard/lab-health/")

    # -- writes ------------------------------------------------------------
    def validate_job(self, definition: str) -> Any:
        return self._request(
            "POST", "jobs/validate/", json={"definition": definition}
        ).json()

    def submit_job(self, definition: str) -> Any:
        return self._request("POST", "jobs/", json={"definition": definition}).json()

    def cancel_job(self, job_id: int | str) -> Any:
        # Current LAVA registers jobs/<id>/cancel/ as POST-only; older
        # releases exposed it as GET-only. Try POST and fall back to GET
        # on 405 so either kind of instance can be cancelled.
        path = f"jobs/{job_id}/cancel/"
        try:
            return _maybe_json(self._request("POST", path))
        except LavaError as exc:
            if exc.status != 405:
                raise
        return _maybe_json(self._request("GET", path))

    def resubmit_job(self, job_id: int | str) -> Any:
        return _maybe_json(self._request("POST", f"jobs/{job_id}/resubmit/"))

    # -- remote artifact tokens -------------------------------------------
    # LAVA stores per-user named download tokens (RemoteArtifactsAuth). When a
    # deploy/test action's header VALUE matches a token name the *submitter* owns,
    # LAVA substitutes the secret at download time — so the value never appears in
    # the stored job definition or logs. We register the artifact-store secret under
    # a name and reference that name in the deploy block.
    def add_remote_artifact_token(self, name: str, token: str) -> None:
        self._request(
            "POST", "remote-artifact-tokens/", json={"name": name, "token": token}
        )

    def delete_remote_artifact_token(self, name: str) -> None:
        self._request("DELETE", f"remote-artifact-tokens/{name}/")

    def list_remote_artifact_tokens(self) -> Any:
        return self._get_json("remote-artifact-tokens/")


def ser2net_endpoint(cmd: str) -> tuple[str, str] | None:
    """(host, port) if ``cmd`` is a ser2net-style TCP console command we can proxy,
    else None.

    The console proxy opens a raw TCP connection to host:port and only reaches the
    lab's ``ser2net`` container on the worker's docker network, so only ser2net telnet
    consoles are proxyable. Other labs may drive the console with different tooling
    (a terminal server, a custom script, LXC, etc.) — those are NOT proxyable and the
    caller should tell the agent the serial console is unavailable.
    """
    parts = (cmd or "").split()
    if len(parts) >= 3 and parts[0] in ("telnet", "nc", "ncat") and "ser2net" in cmd:
        return parts[1], parts[2]
    return None


def device_dict_allows_test_services(dict_text: str) -> bool:
    """True if a rendered device dictionary sets ``parameters.allow_test_services``.

    Mirrors LAVA's own gate (dispatcher requires the value to be exactly ``True``),
    so a positive result here means a Test Services container will be accepted.
    """
    data = yaml.safe_load(dict_text) or {}
    if not isinstance(data, dict):
        return False
    params = data.get("parameters") or {}
    return isinstance(params, dict) and params.get("allow_test_services") is True


def _without_worker_token(worker: Any) -> Any:
    """Drop the worker's ``token`` from a Worker record.

    LAVA includes it for superusers only. It is the credential the worker
    uses to talk to the server, and lava-mcp never needs it, so keep it
    out of what agents see.
    """
    if isinstance(worker, dict):
        worker.pop("token", None)
    return worker


def _clean(params: dict[str, Any] | None) -> dict[str, Any] | None:
    if not params:
        return None
    return {k: v for k, v in params.items() if v is not None}


def _without_job_token(job: Any) -> Any:
    """Drop the job's dispatcher ``token`` from a TestJob record.

    LAVA includes it for superusers only. lava-mcp never needs it, and it
    is a credential for that job, so keep it out of what agents see.
    """
    if isinstance(job, dict):
        job.pop("token", None)
    return job


# Large TestJob fields left out of list_jobs records. get_job and
# get_job_definition still return them for a single job.
_JOB_LIST_DROPPED_FIELDS = ("original_definition", "multinode_definition")


def _without_list_only_fields(job: Any, include_definition: bool = True) -> Any:
    """Drop the bulky definition copies from a TestJob record in a list.

    Each job's ``original_definition`` (and ``multinode_definition`` for
    MultiNode jobs) roughly doubles its size next to ``definition``, so a
    page of 25 jobs runs to well over 100k characters. With
    ``include_definition`` false, ``definition`` goes too, which leaves
    mostly the job's state and metadata.
    """
    if isinstance(job, dict):
        for field in _JOB_LIST_DROPPED_FIELDS:
            job.pop(field, None)
        if not include_definition:
            job.pop("definition", None)
    return job


def _maybe_json(resp: requests.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return {"status": resp.status_code, "text": resp.text[:200]}
