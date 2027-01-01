"""Configuration for the lava-mcp server."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit, urlunsplit


def _env_bool(name: str, default: bool = False) -> bool:
    """Read an env var as a boolean (1, true, yes or on), or default if unset."""
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name: str) -> tuple[str, ...]:
    """Parse a comma/space-separated env var into a tuple (empty if unset)."""
    value = os.environ.get(name)
    if not value:
        return ()
    return tuple(item for item in value.replace(",", " ").split() if item)


def lavacli_identity(name: str) -> tuple[str, str | None]:
    """The (url, token) of a lavacli identity, from $XDG_CONFIG_HOME/lavacli.yaml
    (default ~/.config/lavacli.yaml).

    lavacli stores an XML-RPC ``uri`` (``https://host/RPC2``) per identity, with the
    token either as its own key or as the password in the uri. LAVA accepts the same
    token for REST, so the uri is reduced to the instance's base URL. Raises
    ``ValueError`` if the file or the identity is missing.
    """
    import yaml

    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    path = os.path.join(base, "lavacli.yaml")
    try:
        with open(path, encoding="utf-8") as fh:
            identities = yaml.safe_load(fh) or {}
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc.strerror}") from None
    entry = identities.get(name) if isinstance(identities, dict) else None
    if not isinstance(entry, dict) or not entry.get("uri"):
        raise ValueError(f"no lavacli identity {name!r} with a uri in {path}")
    return lavacli_entry_url_and_token(entry)


def lavacli_entry_url_and_token(entry: dict) -> tuple[str, str | None]:
    """The (url, token) of one lavacli identity entry: its ``uri`` reduced to the
    instance's base URL, and its ``token`` key or the password in the uri."""
    uri = urlsplit(str(entry["uri"]))
    rpc_path = uri.path.rstrip("/")
    if rpc_path.endswith("/RPC2"):
        rpc_path = rpc_path[: -len("/RPC2")]
    netloc = uri.hostname or ""
    if uri.port:
        netloc += f":{uri.port}"
    url = urlunsplit((uri.scheme, netloc, rpc_path, "", ""))
    token = entry.get("token") or (unquote(uri.password) if uri.password else None)
    return url, (str(token) if token else None)


def server_version() -> str:
    """The running lava-mcp version (its installed package version), or '' if unknown.

    A deployment runs a versioned image whose tag equals the package version — a PEP 440
    release or prerelease, e.g. ``1.0a1`` — which equals the git tag it was built from.
    So this single string is the image tag, the package version, and the git ref the
    interactive job assets pin themselves to, with no config to repeat. Empty (an
    uninstalled dev checkout) means "don't pin": fall back to the repo default branch /
    ``:latest``.
    """
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version("lava-mcp")
        except PackageNotFoundError:
            return ""
    except Exception:  # pragma: no cover - importlib is always present on 3.8+
        return ""


def build_commit() -> str:
    """The git commit the running server image was built from, or '' if unknown.

    Set as ``LAVA_MCP_BUILD_COMMIT`` by the server image build on master pushes, where
    every image is also published as ``sha-<commit>``. It identifies a master build
    exactly, which the package version (unchanged between releases) does not.
    """
    return os.environ.get("LAVA_MCP_BUILD_COMMIT", "").strip()


@dataclass
class Config:
    """Connection + behaviour settings for the LAVA REST client and server.

    ``url`` normally pins the server to the LAVA instance it fronts (set
    ``LAVA_URL`` per deployment); it is then authoritative and connecting clients
    only send their own ``X-Lava-Token`` to act as their own LAVA user. Left
    empty, the server is fully multi-tenant and clients supply the target via an
    ``X-Lava-Url`` header. ``token`` is a fallback used for local stdio.
    """

    url: str = ""
    token: str | None = None
    api_version: str = "v0.2"
    read_only: bool = False
    # Admin write tools (device dictionaries, device-type templates and health
    # checks, worker config and env, device and worker health). Off by default;
    # never offered when read_only.
    admin_tools: bool = False
    timeout: float = 30.0
    # where the deployed LAVA's source lives, so an agent can read the exact code
    # running behind this instance when the docs don't answer a question. Set both to
    # the git repo URL and the ref (tag/branch/commit) the deployment was built from.
    # git repo + ref the deployed LAVA was built from. Surfaced to agents, and read by
    # read_lava_docs to fetch the exact version's docs (Markdown under doc/content/) and
    # let agents read the running code when the docs don't answer a question.
    # lava_source_ref is optional: when empty the server derives it from the LAVA API's
    # reported version (a release tag upstream, or the deployed commit for a describe
    # build). Set it explicitly to override.
    lava_source_repo: str = ""
    lava_source_ref: str = ""
    # local checkout dir for the source mirror (empty -> a temp subdir) and how often
    # (seconds) the background poller re-reads the version and updates the checkout.
    lava_source_dir: str = ""
    lava_source_poll_interval: float = 300.0
    # With no LAVA_SOURCE_REPO, read_lava_docs fetches files from this GitLab project
    # instead (LAVA_DOCS_FALLBACK; empty disables). Off unless set: from_env turns it
    # on with upstream LAVA.
    lava_docs_fallback_url: str = ""
    # serving (hostable mode)
    transport: str = "stdio"  # "stdio" | "streamable-http"
    host: str = "127.0.0.1"
    port: int = 8000
    # HTTP transport: plain-JSON responses are the most proxy- and client-friendly
    # for a hosted service. Keep sessions stateful so the gateway lifespan (the SSH
    # listener) starts once, not per request.
    json_response: bool = True
    stateless_http: bool = False
    # interactive SSH gateway (only used in hosted mode). The gateway is
    # WebSocket-only: the asyncssh listener binds loopback (internal) and is reached
    # exclusively through the WebSocket bridge served on the MCP app.
    gateway_enabled: bool = False
    # gateway_port is the internal loopback asyncssh port the bridge relays to.
    gateway_port: int = 2222
    # host the in-job container's ssh user@host label uses (advertised in jobs)
    gateway_advertise_host: str | None = None
    gateway_advertise_port: int | None = None
    # WebSocket transport for the SSH gateway. The dial-out/consumer SSH streams are
    # carried over wss://.../mcp/gateway-ssh (443, via Caddy) — the only supported
    # transport. The bridge is a WebSocket route on the MCP app itself (same port as
    # /mcp) at <streamable_http_path>/gateway-ssh, relaying bytes to the loopback
    # asyncssh listener. gateway_ws_url is the advertised wss:// URL handed to jobs
    # and humans; the interactive tools refuse when it is unset (there is no
    # direct-dial fallback).
    gateway_ws_url: str = ""
    # optional gateway access control (all empty = open). The general LAVA-proxy tools
    # are never gated here — they are equivalent to using one's own LAVA token.
    #  - allow_ips: source IPs/CIDRs permitted to reach the gateway (checked at the WS
    #    bridge against Caddy's forwarded client IP)
    #  - http_allow_users: LAVA usernames (via whoami) permitted to use the interactive
    #    "use" tools (open/run/close/list session, open console, support check)
    #  - ssh_allow_users: usernames permitted to use the "attach" tools that hand out
    #    SSH/gateway keys (attach_shell, attach_console)
    gateway_allow_ips: tuple[str, ...] = ()
    http_allow_users: tuple[str, ...] = ()
    ssh_allow_users: tuple[str, ...] = ()
    # LAVA device tag a device must carry to host interactive/remote-access jobs.
    # open_board_session requires it and pins the job to it. Empty disables the gate.
    remote_access_tag: str = "allow-remote-access"
    # how long an ephemeral human access key (from attach_*) stays valid, in seconds
    gateway_human_key_ttl: float = 3600.0
    # Where board/console sessions (and the gateway host key) are saved, so live
    # sessions survive a restart. Empty -> kept in memory only, lost on restart.
    session_dir: str = ""
    # interactive session assets (container image + test definition location).
    # Override via LAVA_MCP_INTERACTIVE_* if you host the image/repo elsewhere.
    interactive_image: str = "ghcr.io/lava-mcp/lava-mcp/interactive:latest"
    interactive_repo: str = "https://github.com/lava-mcp/lava-mcp.git"
    interactive_path: str = "interactive/ssh-gateway.yaml"
    # Git revision (tag/branch/SHA) the interactive assets a job carries are pinned to,
    # so a versioned deployment submits job content matching the running server. It is
    # passed as the ``revision`` of each ``from: git`` fetch (the board test definition
    # and the ser2net-proxy services compose) and injected as ``SER2NET_PROXY_TAG`` so
    # the proxy compose pulls the matching image. ``from_env`` DEFAULTS it to the running
    # server version (see ``server_version``) — a versioned container pins itself with no
    # config — and ``LAVA_MCP_INTERACTIVE_REF`` overrides. Empty = unpinned (repo default
    # branch, proxy image's own default tag), e.g. an uninstalled dev checkout.
    interactive_ref: str = ""
    # Image tag of the interactive and ser2net-proxy images matching interactive_ref
    # (``sha-<commit>`` for a master build, the version for a release). Empty = use
    # interactive_ref, the release case where tag and git ref are the same string.
    interactive_tag: str = ""
    # temporary artifact store (hosted mode). Agents upload a build product here and
    # LAVA (or a job) fetches it back over the same 443/Caddy path as the gateway. The
    # external base URL is derived from gateway_ws_url unless artifact_base_url is set.
    # A capability id + bearer token guards each artifact; retention is TTL-bounded and
    # disk-guarded. See lava_mcp/artifacts.py.
    artifacts_enabled: bool = False
    artifact_dir: str = ""  # empty -> a temp subdir chosen at runtime
    artifact_base_url: str = ""  # empty -> derived from gateway_ws_url
    artifact_ttl_default: float = 6 * 3600.0
    artifact_ttl_max: float = 7 * 24 * 3600.0
    artifact_max_bytes: int = 6 * 1024**3  # per-artifact cap
    artifact_min_free_fraction: float = 0.10  # reject uploads that cross this free line
    artifact_user_quota_bytes: int = 64 * 1024**3  # per-user total; 0 -> no quota
    # size-bounded, text-only bug-report inbox: agents file short reports about
    # lava-mcp/LAVA behaviour for an operator to review periodically. Strictly capped
    # (per-report bytes, whole-inbox bytes, max count) so it never eats disk. See
    # lava_mcp/bugs.py.
    bug_reports_enabled: bool = True
    bug_report_dir: str = ""  # empty -> a temp subdir chosen at runtime
    bug_report_max_bytes: int = 8 * 1024  # per report (summary + details + fields text)
    bug_report_total_max_bytes: int = 4 * 1024**2  # whole inbox on disk
    bug_report_max_count: int = 1000  # hard cap on number of open reports
    # Reviewing the inbox (list/respond/resolve/purge) requires a LAVA ADMIN
    # (superuser) account — detected via the REST API, not self-asserted. This optional
    # allowlist narrows further: when set, a reviewer must be a LAVA admin AND named
    # here. Empty means any LAVA admin may review. Filing a report, and reading your own
    # (my_bug_reports), are always open. Independent of http_allow_users.
    bug_admin_users: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> Config:
        """Build the configuration from the environment."""
        # url/token are optional: in hosted mode clients supply them via headers.
        url = os.environ.get("LAVA_URL", "")
        gw_port = int(os.environ.get("LAVA_MCP_GATEWAY_PORT", "2222"))
        adv_port = os.environ.get("LAVA_MCP_GATEWAY_ADVERTISE_PORT")
        # The interactive job assets pin themselves to the running server build by
        # default, so a deployed container needs no asset config: the board/ser2net
        # images and the git-fetched definitions all follow it. A master build pins to
        # its commit (images ``sha-<commit>``), a release to its version. Each piece is
        # still individually overridable by its own env var.
        commit = build_commit()
        ver = server_version()
        pin_ref, pin_tag = (commit, f"sha-{commit}") if commit else (ver, ver)
        interactive_ref = os.environ.get("LAVA_MCP_INTERACTIVE_REF")
        interactive_tag = os.environ.get("LAVA_MCP_INTERACTIVE_TAG")
        if interactive_ref is None:
            interactive_ref = pin_ref
            if interactive_tag is None:
                interactive_tag = pin_tag
        elif interactive_tag is None:
            interactive_tag = interactive_ref  # an explicit ref names a release tag
        interactive_image = os.environ.get("LAVA_MCP_INTERACTIVE_IMAGE") or (
            f"ghcr.io/lava-mcp/lava-mcp/interactive:{interactive_tag}"
            if interactive_tag
            else "ghcr.io/lava-mcp/lava-mcp/interactive:latest"
        )
        return cls(
            url=url,
            token=os.environ.get("LAVA_TOKEN"),
            api_version=os.environ.get("LAVA_API_VERSION", "v0.2"),
            lava_source_repo=os.environ.get("LAVA_SOURCE_REPO", ""),
            lava_source_ref=os.environ.get("LAVA_SOURCE_REF", ""),
            lava_source_dir=os.environ.get("LAVA_SOURCE_DIR", ""),
            lava_docs_fallback_url=os.environ.get(
                "LAVA_DOCS_FALLBACK", "https://gitlab.com/lava/lava"
            ),
            lava_source_poll_interval=float(
                os.environ.get("LAVA_SOURCE_POLL_INTERVAL", "300")
            ),
            read_only=_env_bool("LAVA_MCP_READ_ONLY"),
            admin_tools=_env_bool("LAVA_MCP_ADMIN_TOOLS"),
            timeout=float(os.environ.get("LAVA_MCP_TIMEOUT", "30")),
            transport=os.environ.get("LAVA_MCP_TRANSPORT", "stdio"),
            host=os.environ.get("LAVA_MCP_HOST", "127.0.0.1"),
            port=int(os.environ.get("LAVA_MCP_PORT", "8000")),
            json_response=_env_bool("LAVA_MCP_JSON_RESPONSE", True),
            stateless_http=_env_bool("LAVA_MCP_STATELESS", False),
            gateway_enabled=_env_bool("LAVA_MCP_GATEWAY_ENABLED"),
            gateway_port=gw_port,
            gateway_advertise_host=os.environ.get("LAVA_MCP_GATEWAY_ADVERTISE_HOST"),
            gateway_advertise_port=int(adv_port) if adv_port else None,
            gateway_ws_url=os.environ.get("LAVA_MCP_GATEWAY_WS_URL", ""),
            gateway_allow_ips=_env_list("LAVA_MCP_GATEWAY_ALLOW_IPS"),
            http_allow_users=_env_list("LAVA_MCP_HTTP_ALLOW_USERS"),
            ssh_allow_users=_env_list("LAVA_MCP_SSH_ALLOW_USERS"),
            remote_access_tag=os.environ.get(
                "LAVA_MCP_REMOTE_ACCESS_TAG", "allow-remote-access"
            ),
            gateway_human_key_ttl=float(
                os.environ.get("LAVA_MCP_GATEWAY_HUMAN_KEY_TTL", "3600")
            ),
            interactive_image=interactive_image,
            interactive_repo=os.environ.get(
                "LAVA_MCP_INTERACTIVE_REPO",
                "https://github.com/lava-mcp/lava-mcp.git",
            ),
            interactive_path=os.environ.get(
                "LAVA_MCP_INTERACTIVE_PATH", "interactive/ssh-gateway.yaml"
            ),
            interactive_ref=interactive_ref,
            interactive_tag=interactive_tag,
            artifacts_enabled=_env_bool("LAVA_MCP_ARTIFACTS_ENABLED"),
            artifact_dir=os.environ.get("LAVA_MCP_ARTIFACT_DIR", ""),
            artifact_base_url=os.environ.get("LAVA_MCP_ARTIFACT_BASE_URL", ""),
            artifact_ttl_default=float(
                os.environ.get("LAVA_MCP_ARTIFACT_TTL_DEFAULT", str(6 * 3600))
            ),
            artifact_ttl_max=float(
                os.environ.get("LAVA_MCP_ARTIFACT_TTL_MAX", str(7 * 24 * 3600))
            ),
            artifact_max_bytes=int(
                os.environ.get("LAVA_MCP_ARTIFACT_MAX_BYTES", str(6 * 1024**3))
            ),
            artifact_min_free_fraction=float(
                os.environ.get("LAVA_MCP_ARTIFACT_MIN_FREE_FRACTION", "0.10")
            ),
            artifact_user_quota_bytes=int(
                os.environ.get("LAVA_MCP_ARTIFACT_USER_QUOTA_BYTES", str(64 * 1024**3))
            ),
            bug_reports_enabled=_env_bool("LAVA_MCP_BUG_REPORTS_ENABLED", True),
            bug_report_dir=os.environ.get("LAVA_MCP_BUG_REPORT_DIR", ""),
            session_dir=os.environ.get("LAVA_MCP_SESSION_DIR", ""),
            bug_report_max_bytes=int(
                os.environ.get("LAVA_MCP_BUG_REPORT_MAX_BYTES", str(8 * 1024))
            ),
            bug_report_total_max_bytes=int(
                os.environ.get("LAVA_MCP_BUG_REPORT_TOTAL_MAX_BYTES", str(4 * 1024**2))
            ),
            bug_report_max_count=int(
                os.environ.get("LAVA_MCP_BUG_REPORT_MAX_COUNT", "1000")
            ),
            bug_admin_users=_env_list("LAVA_MCP_BUG_ADMIN_USERS"),
        )
