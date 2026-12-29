"""Thin synchronous client for the LAVA REST API (v0.2)."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urljoin

import requests
import yaml

from .config import Config

# Board-session jobs are named "<prefix> <session id>"; job_stats leaves them out
SESSION_JOB_PREFIX = "lava-mcp interactive"

# Log levels find_job_errors reports.
_ERROR_LEVELS = ("error", "exception")


# Admin-editable files: kind -> (v0.2 path, POST field).
ADMIN_FILES: dict[str, tuple[str, str]] = {
    "device_dictionary": ("devices/{name}/dictionary/", "dictionary"),
    "device_type_template": ("devicetypes/{name}/template/", "template"),
    "device_type_health_check": ("devicetypes/{name}/health-check/", "config"),
    "worker_dispatcher_config": ("workers/{name}/config/", "config"),
    "worker_env": ("workers/{name}/env/", "env"),
}


def _admin_file(kind: str, name: str) -> tuple[str, str]:
    """The v0.2 path and POST field for an admin file, after checking kind and name."""
    if kind not in ADMIN_FILES:
        raise ValueError(f"unknown kind {kind!r}; one of {', '.join(ADMIN_FILES)}")
    if not name or "/" in name or name in (".", ".."):
        raise ValueError(f"invalid name: {name!r}")
    path, field = ADMIN_FILES[kind]
    return path.format(name=name), field


def _log_entry(line: str) -> dict[str, Any] | None:
    """One LAVA log line (``- {"dt": ..., "lvl": ..., "msg": ...}``) as a dict."""
    if not line.startswith("- "):
        return None
    text = line[2:]
    try:
        entry = json.loads(text)
    except ValueError:
        try:
            entry = yaml.safe_load(text)
        except yaml.YAMLError:
            return None
    return entry if isinstance(entry, dict) else None


# Bounds the log-length probe on instances without logs/count/.
_MAX_LOG_LINES = 1 << 24
_STARTED_JOB_STATES = ("Running", "Canceling", "Finished")


class LavaError(RuntimeError):
    """Raised when a LAVA REST call fails."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def client_from(cfg: Config, headers: Mapping[str, str] | None = None) -> LavaClient:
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
    token = header_token or (cfg.token if cfg.transport == "stdio" else None)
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
        """Send one request to the REST API and return the response.

        A failed connection or an HTTP error status raises LavaError.
        """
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
        """GET a path and return its decoded JSON body."""
        return self._request("GET", path, params=params).json()

    def _list(self, path: str, limit: int, **params: Any) -> dict[str, Any]:
        """Return a single page: {count, results} (LimitOffsetPagination)."""
        data = self._get_json(path, limit=limit, **params)
        if isinstance(data, dict) and "results" in data:
            return {"count": data.get("count"), "results": data["results"]}
        return {"count": len(data), "results": data}

    # -- system ------------------------------------------------------------
    def whoami(self) -> Any:
        """The username the token authenticates as."""
        return self._get_json("system/whoami/")

    def version(self) -> Any:
        """The LAVA server version."""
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
        raise LavaError(f"GET {url} -> HTTP {resp.status_code}: {resp.text[:200]}")

    # -- inventory ---------------------------------------------------------
    def list_devices(self, limit: int = 50, **filters: Any) -> dict[str, Any]:
        """One page of devices, optionally filtered."""
        return self._list("devices/", limit, **filters)

    def get_device(self, hostname: str) -> Any:
        """One device's record."""
        return self._get_json(f"devices/{hostname}/")

    def get_device_dictionary(self, hostname: str, render: bool = False) -> str:
        """A device's dictionary, as stored or rendered with its device-type template."""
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
        """One page of device types, optionally filtered."""
        return self._list("devicetypes/", limit, **filters)

    def list_workers(self, limit: int = 100) -> dict[str, Any]:
        """One page of workers, without their tokens."""
        page = self._list("workers/", limit)
        page["results"] = [_without_worker_token(w) for w in page["results"]]
        return page

    # -- jobs --------------------------------------------------------------
    def list_jobs(
        self, limit: int = 25, *, include_definition: bool = True, **filters: Any
    ) -> dict[str, Any]:
        """One page of jobs, optionally filtered, without their tokens. With
        ``include_definition`` false, also without their job YAML."""
        page = self._list("jobs/", limit, **filters)
        page["results"] = [
            _without_list_only_fields(_without_job_token(job), include_definition)
            for job in page["results"]
        ]
        return page

    def get_job(self, job_id: int | str) -> Any:
        """One job's record, without its token."""
        return _without_job_token(self._get_json(f"jobs/{job_id}/"))

    def get_job_definition(self, job_id: int | str) -> str:
        """The YAML a job was submitted with."""
        job = self.get_job(job_id)
        return job.get("original_definition") or job.get("definition") or ""

    def get_job_logs(
        self, job_id: int | str, start: int | None = None, end: int | None = None
    ) -> str:
        """A job's log, or the lines from start up to end."""
        return self._request(
            "GET", f"jobs/{job_id}/logs/", params={"start": start, "end": end}
        ).text

    def get_job_log_count(self, job_id: int | str) -> int:
        """The number of lines in a job's log.

        Uses v0.2 ``logs/count/`` where the instance has it; otherwise the end is
        found by probing one-line ``logs/`` ranges.
        """
        try:
            return int(self._get_json(f"jobs/{job_id}/logs/count/")["lines"])
        except LavaError as exc:
            if exc.status != 404:
                raise
        self.get_job(job_id)  # an unknown job raises here; else no count endpoint
        return self._probe_log_count(job_id)

    def _log_line_exists(self, job_id: int | str, line: int) -> bool:
        """Whether a job's log has a line at this index."""
        try:
            resp = self._request(
                "GET", f"jobs/{job_id}/logs/", params={"start": line, "end": line + 1}
            )
        except LavaError as exc:
            if exc.status == 404:
                return False
            raise
        return bool(resp.text)

    def _probe_log_count(self, job_id: int | str) -> int:
        """Find how many lines a job's log has by probing single lines.

        Doubles until a line is missing, then bisects.
        """
        if not self._log_line_exists(job_id, 0):
            return 0
        low, high = 0, 1  # line `low` exists; find the first missing one
        while self._log_line_exists(job_id, high):
            low, high = high, high * 2
            if high > _MAX_LOG_LINES:
                return low + 1
        while high - low > 1:
            mid = (low + high) // 2
            if self._log_line_exists(job_id, mid):
                low = mid
            else:
                high = mid
        return high

    def get_job_tail(self, job_id: int | str, lines: int) -> str:
        """The last ``lines`` lines of a job's log."""
        count = self.get_job_log_count(job_id)
        if count == 0 or lines <= 0:
            return ""
        return self.get_job_logs(job_id, start=max(0, count - lines), end=count)

    def get_job_configuration(self, job_id: int | str) -> dict[str, Any]:
        """The configuration files a job ran with: definition, device, dispatcher,
        env and env_dut (each a YAML string or None)."""
        try:
            files = self._get_json(f"jobs/{job_id}/configuration/")
            if isinstance(files, dict) and isinstance(files.get("definition"), str):
                files["definition"] = redact_private_keys(files["definition"])
            return files
        except LavaError as exc:
            if exc.status != 404:
                raise
        job = self.get_job(job_id)  # an unknown job raises here
        if job.get("state") not in _STARTED_JOB_STATES:
            raise LavaError(f"job {job_id} has not started yet", status=404)
        definition = job.get("original_definition") or job.get("definition") or None
        return {
            "definition": definition,
            "device": None,
            "dispatcher": None,
            "env": None,
            "env_dut": None,
            "note": "this LAVA has no jobs/<id>/configuration/; "
            "only the definition is available",
        }

    def get_job_results(self, job_id: int | str, limit: int = 200) -> dict[str, Any]:
        """One page of a job's test cases."""
        return self._list(f"jobs/{job_id}/tests/", limit)

    def job_error(self, job_id: int | str) -> dict[str, Any] | None:
        """The error_type and error_msg of a failed job's ``lava/job`` result.

        A job failed by its test shell (lava-test-raise, a session closed as
        incomplete) gets its reason here, not in its failure comment.
        """
        rows = self._list(f"jobs/{job_id}/tests/", 20, name="job", result="fail")
        for row in rows["results"]:
            try:
                meta = yaml.safe_load(row.get("metadata") or "") or {}
            except yaml.YAMLError:
                continue
            if isinstance(meta, dict) and meta.get("definition") == "lava":
                return {
                    "error_type": meta.get("error_type"),
                    "error_msg": meta.get("error_msg"),
                }
        return None

    def find_job_errors(self, job_id: int | str, limit: int = 50) -> dict[str, Any]:
        """Where a job went wrong: its failure comment, error and exception log
        entries (with their line numbers), and failed test cases by suite."""
        job = self.get_job(job_id)
        errors: list[dict[str, Any]] = []
        error_count = 0
        log = ""
        try:
            log = self.get_job_logs(job_id)
        except LavaError as exc:
            if exc.status != 404:
                raise
        for line_no, line in enumerate(log.splitlines()):
            entry = _log_entry(line)
            if entry is None or entry.get("lvl") not in _ERROR_LEVELS:
                continue
            error_count += 1
            if len(errors) < limit:
                errors.append(
                    {
                        "line": line_no,
                        "dt": entry.get("dt"),
                        "lvl": entry.get("lvl"),
                        "msg": entry.get("msg"),
                    }
                )
        failed = self._list(f"jobs/{job_id}/tests/", limit, result="fail")
        suite_rows = self._list(f"jobs/{job_id}/suites/", 500)["results"]
        suite_names = {suite.get("id"): suite.get("name") for suite in suite_rows}
        return {
            "job_id": job.get("id", job_id),
            "state": job.get("state"),
            "health": job.get("health"),
            "failure_comment": job.get("failure_comment"),
            "error_count": error_count,
            "errors": errors,
            "failed_test_count": failed["count"],
            "failed_tests": [
                {
                    "suite": suite_names.get(test.get("suite"), test.get("suite")),
                    "name": test.get("name"),
                    "id": test.get("id"),
                }
                for test in failed["results"]
            ],
        }

    def job_stats(
        self,
        hours: float = 24,
        device_type: str | None = None,
        device: str | None = None,
        submitter: str | None = None,
        health_check: bool | None = None,
        include_sessions: bool = False,
    ) -> dict[str, Any]:
        """Job counts: what is queued and running now, and how the jobs that
        finished in the last ``hours`` ended.

        Board-session jobs end however the session was closed, not by how the
        board did, so they are left out of the finished counts unless
        ``include_sessions`` is set; ``sessions_finished`` gives their counts.
        """
        filters: dict[str, Any] = {}
        if device_type:
            filters["requested_device_type__name"] = device_type
        if device:
            filters["actual_device__hostname__in"] = device
        if submitter:
            filters["submitter__username"] = submitter
        if health_check is not None:
            filters["health_check"] = str(health_check).lower()

        def count(**extra: Any) -> int | None:
            """How many jobs match the filters plus these extra ones."""
            return self._list("jobs/", 1, **filters, **extra)["count"]

        since = datetime.now(UTC) - timedelta(hours=hours)
        healths = ("Complete", "Incomplete", "Canceled")
        recent = {"state": "Finished", "end_time__gt": since.isoformat()}
        finished = {health: count(**recent, health=health) for health in healths}
        sessions: dict[str, int | None] = {}
        # health checks are never sessions, so there is nothing to take out
        if health_check is not True:
            sessions = {
                health: count(
                    **recent, health=health, description__startswith=SESSION_JOB_PREFIX
                )
                for health in healths
            }
        if not include_sessions:
            for health, n in sessions.items():
                if finished[health] is not None and n:
                    finished[health] = max(finished[health] - n, 0)
        total = sum(n or 0 for n in finished.values())
        return {
            "filters": {
                "device_type": device_type,
                "device": device,
                "submitter": submitter,
                "health_check": health_check,
                "include_sessions": include_sessions,
            },
            "queued": count(state__in="Submitted,Scheduling,Scheduled"),
            "running": count(state__in="Running,Canceling"),
            "finished_since": since.isoformat(),
            "finished": finished,
            "sessions_finished": sessions,
            "complete_rate": round(finished["Complete"] / total, 3) if total else None,
        }

    def list_tags(self, limit: int = 200, **filters: Any) -> dict[str, Any]:
        """One page of device tags."""
        return self._list("tags/", limit, **filters)

    # -- dashboards ---------------------------------------------------------
    # Queue, running and lab health come from plain v0.2 calls where the
    # instance has devicetypes/summary/ (it lands with priority ordering and
    # the device health__in filter). Without it, the same figures are built
    # from job and device listings.
    def dashboard_mode(self) -> str:
        """ "summary" or "listing", probed once per instance."""
        key = self.config.url.rstrip("/")
        cached = _DASHBOARD_MODES.get(key)
        if cached and time.monotonic() - cached[1] < _DASHBOARD_MODE_TTL:
            return cached[0]
        mode = "summary" if self._probe("devicetypes/summary/") else "listing"
        _DASHBOARD_MODES[key] = (mode, time.monotonic())
        return mode

    def _probe(self, path: str) -> bool:
        """Whether the instance serves this path (False on 404 or 405)."""
        try:
            self._request("GET", path)
        except LavaError as exc:
            if exc.status in (404, 405):
                return False
            raise
        return True

    def _all(self, path: str, **params: Any) -> list[Any]:
        """Every record of a listing, a page at a time (capped)."""
        out: list[Any] = []
        offset = 0
        while len(out) < _LISTING_CAP:
            data = self._get_json(path, limit=_PAGE, offset=offset, **params)
            rows = data.get("results", []) if isinstance(data, dict) else data
            out.extend(rows)
            if not isinstance(data, dict) or not data.get("next") or not rows:
                break
            offset += len(rows)
        return out[:_LISTING_CAP]

    def dashboard_queue(self, limit: int = 500) -> Any:
        """Jobs waiting for a device, in the order they would run."""
        # Without priority ordering the server drops it and orders by
        # submit_time only, so positions follow submission order there.
        page = self._get_json(
            "jobs/",
            state="Submitted",
            ordering="-priority,submit_time",
            limit=limit,
        )
        rows = page.get("results", []) if isinstance(page, dict) else page
        results = []
        for position, job in enumerate(rows, start=1):
            if not isinstance(job, dict):
                continue
            entry = {field: job.get(field) for field in _QUEUE_FIELDS}
            entry["queue_position"] = position
            results.append(entry)
        count = page.get("count") if isinstance(page, dict) else len(results)
        return {"count": count, "results": results}

    def dashboard_running(self) -> Any:
        """Per device type: running jobs and running and reserved devices."""
        mode = self.dashboard_mode()
        if mode == "summary":
            return self._get_json("devicetypes/summary/")
        rows: dict[str, dict[str, int]] = {}

        def row(name: Any) -> dict[str, int]:
            """The counts row for a device type, created empty on first use."""
            return rows.setdefault(
                str(name),
                {"running_jobs": 0, "running_devices": 0, "reserved_devices": 0},
            )

        for dt in self._all("devicetypes/"):
            if isinstance(dt, dict) and dt.get("display", True):
                row(dt.get("name"))
        # older servers' state__in takes numbers, not names, so list them all
        for dev in self._all("devices/"):
            if not isinstance(dev, dict) or str(dev.get("device_type")) not in rows:
                continue
            if dev.get("state") == "Running":
                row(dev["device_type"])["running_devices"] += 1
            elif dev.get("state") == "Reserved":
                row(dev["device_type"])["reserved_devices"] += 1
        for job in self._all("jobs/", state="Running"):
            name = job.get("requested_device_type") if isinstance(job, dict) else None
            if name is not None and str(name) in rows:
                row(name)["running_jobs"] += 1
        return [{"name": name, **counts} for name, counts in sorted(rows.items())]

    def dashboard_lab_health(self) -> Any:
        """Health and state of every device that isn't retired."""
        mode = self.dashboard_mode()
        # health__in by name comes with the summary; older servers take numbers
        filters = {"health__in": _LIVE_HEALTH} if mode == "summary" else {}
        devices = self._all("devices/", **filters)
        return [
            {k: dev.get(k) for k in _LAB_HEALTH_FIELDS}
            for dev in devices
            if isinstance(dev, dict) and dev.get("health") != "Retired"
        ]

    # -- writes ------------------------------------------------------------
    def validate_job(self, definition: str) -> Any:
        """Ask LAVA to validate a job definition without submitting it."""
        return self._request(
            "POST", "jobs/validate/", json={"definition": definition}
        ).json()

    # -- admin files ---------------------------------------------------------
    def get_admin_file(self, kind: str, name: str) -> str | None:
        """The text of an admin-editable file, or None if it doesn't exist yet."""
        path, _field = _admin_file(kind, name)
        try:
            return self._request("GET", path).text
        except LavaError as exc:
            # LAVA answers 404, or 400 "... does not have a configuration"
            if exc.status == 404 or (exc.status == 400 and "does not have" in str(exc)):
                return None
            raise

    def set_admin_file(self, kind: str, name: str, content: str) -> Any:
        """Replace an admin file's content."""
        path, field = _admin_file(kind, name)
        return self._request("POST", path, json={field: content}).json()

    def set_device_health(self, hostname: str, health: str, reason: str) -> Any:
        """Set a device's health, with a reason."""
        return self._request(
            "POST",
            f"devices/{hostname}/set_health/",
            json={"health": health, "reason": reason},
        ).json()

    def set_worker_health(self, hostname: str, health: str, reason: str) -> Any:
        """Set a worker's health, with a reason."""
        return self._request(
            "POST",
            f"workers/{hostname}/set_health/",
            json={"health": health, "reason": reason},
        ).json()

    def submit_job(self, definition: str) -> Any:
        """Submit a job definition and return the new job ids."""
        return self._request("POST", "jobs/", json={"definition": definition}).json()

    def cancel_job(self, job_id: int | str) -> Any:
        """Cancel a queued or running job."""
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
        """Submit a finished job again with the same definition."""
        return _maybe_json(self._request("POST", f"jobs/{job_id}/resubmit/"))

    # -- remote artifact tokens -------------------------------------------
    # LAVA stores per-user named download tokens (RemoteArtifactsAuth). When a
    # deploy/test action's header VALUE matches a token name the *submitter* owns,
    # LAVA substitutes the secret at download time — so the value never appears in
    # the stored job definition or logs. We register the artifact-store secret under
    # a name and reference that name in the deploy block.
    def add_remote_artifact_token(self, name: str, token: str) -> None:
        """Register a named remote artifact token for the caller."""
        self._request(
            "POST", "remote-artifact-tokens/", json={"name": name, "token": token}
        )

    def delete_remote_artifact_token(self, name: str) -> None:
        """Remove one of the caller's remote artifact tokens."""
        self._request("DELETE", f"remote-artifact-tokens/{name}/")

    def list_remote_artifact_tokens(self) -> Any:
        """The caller's remote artifact tokens, as LAVA lists them."""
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
    """The params without None values, or None if nothing is left."""
    if not params:
        return None
    return {k: v for k, v in params.items() if v is not None}


def _without_job_token(job: Any) -> Any:
    """Drop the job's dispatcher ``token`` and any private keys in its definitions.

    LAVA includes the token for superusers only. lava-mcp never needs it, and it
    is a credential for that job, so keep it out of what agents see. Session jobs
    carry their tunnel's private key in the definition; see redact_private_keys.
    """
    if isinstance(job, dict):
        job.pop("token", None)
        for field in _DEFINITION_FIELDS:
            if isinstance(job.get(field), str):
                job[field] = redact_private_keys(job[field])
    return job


def redact_private_keys(text: str) -> str:
    """Replace PEM private key blocks and SESSION_PRIVATE_KEY_B64 values in text.

    lava-mcp's own session jobs pass their tunnel key this way. The key is only
    valid while its session is open, but nothing reading a job should see it.
    """
    text = _PEM_PRIVATE_KEY.sub("<private key removed>", text)
    return _SESSION_KEY_B64.sub(r"\1<private key removed>", text)


_DEFINITION_FIELDS = ("definition", "original_definition", "multinode_definition")
# a PEM block, also when YAML has re-indented or blank-line-folded its lines
_PEM_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S
)
_SESSION_KEY_B64 = re.compile(
    r"(SESSION_PRIVATE_KEY_B64[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9+/=]+"
)


_DASHBOARD_MODES: dict[str, tuple[str, float]] = {}
# re-probe now and then, so an instance upgraded under a running server is noticed
_DASHBOARD_MODE_TTL = 600.0
_PAGE = 500
_LISTING_CAP = 5000
_LIVE_HEALTH = "Good,Unknown,Maintenance,Bad,Looping"
_QUEUE_FIELDS = (
    "id",
    "description",
    "submitter",
    "requested_device_type",
    "priority",
    "state",
    "submit_time",
    "health_check",
)
_LAB_HEALTH_FIELDS = (
    "hostname",
    "device_type",
    "worker_host",
    "state",
    "health",
    "last_health_report_job",
)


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
    """A response's JSON body, or its status and the start of its text if it isn't JSON."""
    try:
        return resp.json()
    except ValueError:
        return {"status": resp.status_code, "text": resp.text[:200]}
