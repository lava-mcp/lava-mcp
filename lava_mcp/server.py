"""Build the MCP server and register LAVA tools.

The LAVA target is normally pinned server-side (``LAVA_URL``) to the instance the
deployment fronts; connecting clients then send only their own ``X-Lava-Token`` to
act as their own LAVA user. Left unpinned, the server is multi-tenant and clients
also supply the target via ``X-Lava-Url``. Both fall back to the server's env
config for local stdio use.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import inspect
import logging
import re
import shlex
import time
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlparse

import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .artifacts import ArtifactError, ArtifactStore
from .bugs import BugReportError, BugReportStore
from .client import LavaClient, LavaError, client_from, ser2net_endpoint
from .config import Config, server_version
from .gateway import Gateway, GatewayError
from .jobs import build_downloads_action, build_interactive_job, download_label
from .prompts import register_prompts
from .source import LavaSourceMirror, RemoteLavaDocs
from .tickets import TicketStore
from .wsproxy import PROXY_SCRIPT, build_connect_script

logger = logging.getLogger("lava_mcp")

# The MCP endpoint path; the gateway, proxy-helper and artifact routes hang off it.
MCP_PATH = "/mcp"

# Headers of the HTTP request being served, for per-client X-Lava-Url/X-Lava-Token.
# Set by build_http_app's middleware; None on stdio, which uses the server's config.
_request_headers: ContextVar[Any] = ContextVar("lava_mcp_request_headers", default=None)

# The interactive gateway is WebSocket-only: the dial-out containers and human
# clients reach it exclusively over wss://.../gateway-ssh (via the lava-ws-proxy
# ProxyCommand, served by this MCP at /mcp/gateway-proxy). Without an
# advertised URL there is no way to connect, so the tools that hand out connect
# details refuse rather than emit something unusable.
_WS_NOT_CONFIGURED = (
    "interactive gateway WebSocket URL is not configured; set "
    "LAVA_MCP_GATEWAY_WS_URL (e.g. wss://host/gateway-ssh)"
)

# Surfaced to MCP clients (via the server's initialize response) so an agent
# understands the two distinct ways to reach a board and when to use each.
_SERVER_INSTRUCTIONS = """\
LAVA (Linaro Automated Validation Architecture) is a system for automated testing on
real hardware: it schedules jobs onto physical devices ("boards") in a lab, deploys
or flashes an OS image, boots it, and runs tests — all described by a YAML job
definition. Boards are grouped by device-type; a job queues until a matching board is
free. Results and logs are retrievable per job.

This server proxies one LAVA instance: query devices/jobs, submit and manage test
jobs, and open interactive sessions to a board. General LAVA tools grant exactly what
your own LAVA token grants.

THE STANDARD WAY TO USE LAVA — reach for this first — is a non-interactive job: a YAML
definition with an `actions:` list that DEPLOYS an image to the board (fetch/flash),
BOOTS it, then runs one or more TEST definitions that record pass/fail results. You
submit it, it queues for a free board of the requested `device_type`, and you read its
logs and results once it runs. The great majority of LAVA use is exactly this
deploy/boot/test shape; the interactive sessions described later are a smaller,
special-case feature — do not assume a task needs them.

Building a job: deploy/boot parameters — flash method, storage/media,
partitioning/rawprogram and artifact auth — are image- and device-specific and easy to
get wrong, so do your homework first. The EASIEST path is to adapt a previous SUCCESSFUL
job whose deploy `url` matches the artifacts you want: find_boot_template(artifact_url,
device_type) (or list_jobs + get_job_definition) returns one; keep its deploy+boot
actions, swap in your URL, and KEEP its artifact authentication (Authorization/token
headers), and don't base it on an unrelated job (e.g. a health-check). You CAN instead
craft a job yourself — that's fine — but before you do, study several recent jobs on
that device_type (their definitions via get_job_definition, and their `metadata` via
get_job — submitters often record the build/source/artifact context there); do not
guess blind. If this server offers the read_lava_docs tool (the required-reading note
above says so when it does), also read the action reference for the deploy/boot methods
you use. Either way, validate_job before submitting.

Job priority: a normal deploy/boot/test job runs to completion on its own, so the default
(medium) `priority` is fine — leave it unless a human asks otherwise. Only the
INTERACTIVE-session jobs this server builds are submitted at `priority: low`, because they
hold a board for a whole manual session and low priority keeps that agentic board-holding
from displacing regular CI; that is automatic and you do not set it.

Targeting a device: by default the scheduler picks any free board of `device_type`. To
pin a job to ONE exact board, add a top-level `device: <hostname>` (single-node jobs
only; the hostname must be of the requested `device_type`, and the scheduler then uses
only that board with no fallback). Use `worker: <hostname>` to restrict to boards on one
worker. Do NOT abuse `tags:` for this — tags select a capability SUBSET of a device_type
(the board must carry every listed tag), not a named device; `device:` is the correct,
direct way to reach a specific board.

Job lifecycle tools: validate_job (check without submitting) -> submit_job (returns the
job id) -> poll get_job for state and health, and read get_job_logs / get_job_results;
cancel_job stops a queued or running job; list_jobs / get_job / get_job_definition
inspect earlier jobs (also your templates). A finished job's health is Complete (all
passed) or Incomplete (something failed).

The lab is shared and jobs are independent — do NOT assume continuity across jobs. The
scheduler picks a free board per job, so the board you land on is not yours to keep:
the job that ran on it before (or runs next) is very likely someone else's, and a board
you just used is not necessarily the one you get next time. CRITICAL: jobs are NOT
guaranteed to run concurrently, nor one-after-another, nor on the same board — each
queues independently for a free device, may wait an arbitrary time, and other users'
jobs interleave. You therefore CANNOT carry device status between jobs: power state,
boot/bootloader state, flashed contents, uptime, plugged peripherals, or anything you
left on a board in one job must NEVER be assumed present in another. If several steps
depend on a board's state, they MUST be in a SINGLE job. Nothing persists on a board
between jobs — a flashed image, files, or leftover state from one job must not be relied
on by another; re-establish what you need within your own job. Likewise, artifacts a job
downloads (deploy URLs — including from the artifact store — and test-definition repos)
are fetched into that job's own workspace on the worker and deleted when it ends; they
are NOT shared with or reused by other jobs, so every job that needs a file must fetch
it itself. And a file another job used is not automatically fetchable by you: when LAVA
downloaded it with an auth header (e.g. an Authorization/token header), the URL alone
will not work — your job must fetch it the same way, through a LAVA deploy download
carrying that same header, and if the header names a LAVA token, that token must be
registered under your own user (LAVA only substitutes the submitter's own tokens). This
holds even when the lab's cache (kisscache) already has the artifact: a cache hit still
requires the auth header, and only LAVA can substitute the token — you cannot pull it
yourself. So to use such an artifact, add a deploy `download` action (to: downloads)
carrying the URL and its header to your job, before the step that consumes it, and let
LAVA fetch it. Within the SAME job this is all you need: a file an earlier action
downloads stays in that job's workspace and IS available to later actions — including a
docker test container running later in the job — so download it once up front, then use
it. (What does not carry over is between separate jobs.)

LAVA can also MODIFY a downloaded file server-side, so you can transform files you
cannot even fetch locally (no auth/token, or private network): add a
`postprocess: {docker: {image: ..., steps: [...]}}` to a `deploy: to: downloads`
action. LAVA runs those shell steps in that docker image with the downloaded files at
/lava-downloads (the working directory) — decompress, patch, repack, sign, inject a
config, etc. — and the modified files are then used by later actions in the job. So the
pattern "LAVA fetches (with a token you hold) -> LAVA modifies in a container -> the job
uses the result" needs nothing on your machine. ($HTTP_CACHE is exported into the
postprocess env too.)

Beyond that standard flow, for hands-on work that a batch job can't express you can
open an INTERACTIVE session. This is the exception, not the default — prefer a normal
deploy/boot/test job unless you specifically need live, manual control. There are two
kinds, for different needs:

1. Board session — a shell in a container running *next to* the board (on the
   worker), NOT a shell on the board itself. Use it for host-side work against the
   device: flashing, fastboot/adb, qdl, and bring-up. It needs the board's USB
   exposed to the container. Reach for it when you need to control *how* the board is
   driven from the host rather than the fixed deploy LAVA would run — e.g. trying
   different flashing software or versions, custom fastboot/qdl/adb sequences, or
   deeper hands-on debugging over USB (a board that won't boot, recovery mode). The
   sweet spot is an ITERATIVE loop on one held board — e.g. bisecting a regression —
   where you repeatedly flash and/or boot changing artifacts from the container and
   inspect the result, without re-queuing (and re-waiting for) a fresh job each round.
   For a single fixed run, prefer a normal deploy/boot/test job: LAVA is good at
   driving the board itself (power, flash, boot) and you avoid tying up a board.
   Tools: open_board_session -> run_in_session (run one command) or attach_shell
   (interactive ssh). Only devices tagged for remote access can host one.

   open_board_session(console=true) ALSO gives you the board's serial console beside
   the shell. Serial-console access — in ANY job, not just this one — is bridged by a
   ser2net-proxy Test Services container: the container LAVA runs your test/session in
   generally can't reach the lab's ser2net endpoint, so a sibling Test Services
   container on the dispatcher network relays the UART out (it is the same proxy
   open_console_session adds to a deploy+boot job). That is why console access needs a
   device that allows Test Services. For console=true the server adds and wires the
   proxy automatically; you just call attach_console(console_session_id). Only ser2net
   (telnet) consoles can be proxied.

   The container is Debian and runs as root, so you can apt-get or build any tooling
   at runtime. E.g. build qdl from source and detect the attached board (in EDL mode
   it enumerates as vendor HS-USB QDLoader 05c6:9008):
     apt-get update && apt-get install -y git build-essential pkg-config \\
       libusb-1.0-0-dev libxml2-dev
     git clone https://github.com/linux-msm/qdl && make -C qdl
     lsusb | grep -i '05c6:9008'   # board present in EDL mode; qdl can now flash it

   Power/recovery control. A board session runs in a container next to the board and
   has no direct power over it — the LAVA_*_COMMAND values in its env call
   dispatcher-host tools that aren't in the container. Instead it asks the dispatcher
   to run the device's LAVA command on the worker: call
   run_device_command(session_id, name), or inside a shell run `lava-device-command
   <name>` (aliases: lava-power-on, lava-power-off, lava-hard-reset). Names: power_on,
   power_off, hard_reset, recovery_mode, recovery_exit, pre_power_command,
   pre_os_command, and any device user_commands (e.g. USB-port toggles). This is how
   you power-cycle a board into EDL for flashing, or recover one that has wedged. It
   returns the command's exit status (0 = ran). Two things: (a) a power cycle makes
   the DUT re-enumerate over USB, so wait for its lsusb entry / device nodes to
   reappear before adb/fastboot/qdl rather than assuming they're there; (b) it needs a
   LAVA instance that supports the device-command relay — a non-zero/unavailable
   result means the instance lacks it. (A session can likewise record LAVA results
   with `lava-signal 'TESTCASE TEST_CASE_ID=x RESULT=pass'`.)

2. Serial console — the board's *own* serial console (UART): boot/kernel logs, the
   login prompt, a shell on the booted board. Use it when you need what's actually on
   the board, or console access with no DUT networking. Reach for it to interact with
   the booted board directly — drive tests and run commands live at the console
   WITHOUT writing a LAVA test definition, watch the boot, or work with the
   bootloader/login prompt. Unlike a board session, this path uses LAVA to DEPLOY and
   BOOT an image first; the server then adds a test action that bridges the console
   out. Tools: check_serial_console_support -> open_console_session -> attach_console.

   You supply the deploy+boot job — build it exactly as in the standard workflow above
   (adapt a find_boot_template match, keep its artifact auth), then add the console
   proxy on top. You do NOT need an example anywhere: open_console_session returns (in
   its `add_to_job` field) the exact `services` test action to paste in as the first
   action, plus the `environment:` values to set. After submitting, poll
   check_console_ready(job_id) until ready:true (instead of reading logs), then call
   attach_console.

Serving your own files to LAVA: when you have a build product (kernel, rootfs, DTB,
script) you want a job to deploy/flash or a booted device to fetch, but no URL to host
it at, use create_artifact_upload -> HTTP PUT -> reference it from your job. The
temporary token it returns is registered as a LAVA *remote artifact token*, so a
deploy action can carry the token NAME (LAVA swaps in the secret at download, keeping
it out of the job) — the tool hands back a deploy_block and a full example snippet. It
also returns a fetch_command (plain curl) you can run from a test action ON a booted
device with working networking to land the file on the device itself. Artifacts
auto-expire within hours. Referencing an artifact by its URL and remote-artifact token
NAME is NOT a secret (LAVA substitutes the name for the real token at download, so the
job text leaks nothing), so it needs no visibility change; set `visibility: personal`
only if a job carries a RAW secret inline — e.g. the artifact's token value because it
could not be registered as a named token (the tool's deploy_note says when that happens).
(Only offered in hosted mode.) For a BOARD SESSION, pass such artifacts as
open_board_session(downloads=[{"url","headers"}]) (open_console_session takes downloads
too): the server adds the LAVA download action so LAVA fetches them with your
header/token and mounts them at /lava-downloads in the container — the container itself
cannot substitute a token. To reuse a token your LAVA user already holds,
list_remote_artifact_tokens returns your token NAMES (the secret values are never
shown) so you can reference one by name in a header. When you DO download inside a
container yourself and $HTTP_CACHE is set (a URL template containing %s), fetch through
it — that is the lab's cache (kisscache) and it speeds up repeat/large downloads.

Connecting to a session (attach_shell/attach_console): the result never contains the
ssh key. Save connect_script to a file and run it: its first run fetches the
short-lived key once from a one-time URL into <file>.key, owner-only. Do not print or
paste the .key file.

Hit a bug? If this server offers report_bug, use it to file a short, TEXT-ONLY report
about a defect, a wrong/confusing tool result, a gap in these instructions, or LAVA
behaviour that seems broken — the maintainers review them periodically. Keep it brief
(reports are size-capped and are not for logs or large output; summarise). Your LAVA
user is recorded automatically as the reporter.
"""


def build_shell_ssh_config(
    session_id: str,
    key_file: str,
    ws_url: str,
    reverse_port: int,
    container_user: str,
) -> str:
    """ssh config for a container shell over the WebSocket transport.

    The jump host tunnels to the gateway over wss:// via the ``lava-ws-proxy``
    ProxyCommand (a python3 + ``websockets`` stdio<->wss relay fetched from this MCP —
    see the header comment the config carries, and the ``ws_proxy`` field); ProxyJump
    then reaches the board container's sshd on its loopback reverse port. ``ssh -F
    <conf> board-<id>`` gives the shell.
    """
    proxy_url = gateway_proxy_url(ws_url)
    return (
        "# Fetch the WebSocket ProxyCommand first (needs python3 + the websockets\n"
        "# package: apt install python3-websockets, or pip install websockets):\n"
        f"#   curl -o lava-ws-proxy {proxy_url}\n"
        "# then run ssh from the directory holding lava-ws-proxy.\n"
        f"Host gw-{session_id}\n"
        f"    User {session_id}\n"
        f"    IdentityFile {key_file}\n"
        f"    ProxyCommand python3 lava-ws-proxy {ws_url}\n"
        f"    StrictHostKeyChecking no\n"
        f"    UserKnownHostsFile /dev/null\n"
        f"Host board-{session_id}\n"
        f"    HostName 127.0.0.1\n"
        f"    Port {reverse_port}\n"
        f"    User {container_user}\n"
        f"    IdentityFile {key_file}\n"
        f"    ProxyJump gw-{session_id}\n"
        f"    StrictHostKeyChecking no\n"
        f"    UserKnownHostsFile /dev/null\n"
    )


def gateway_proxy_url(ws_url: str) -> str:
    """The HTTP URL the Python ProxyCommand helper is served at, from the gateway WS URL.

    ``wss://host/mcp/gateway-ssh`` -> ``https://host/mcp/gateway-proxy`` (and ws->http).
    Empty in, empty out.
    """
    if not ws_url:
        return ""
    url = ws_url
    if url.startswith("wss://"):
        url = "https://" + url[len("wss://") :]
    elif url.startswith("ws://"):
        url = "http://" + url[len("ws://") :]
    if url.endswith("/gateway-ssh"):
        url = url[: -len("/gateway-ssh")] + "/gateway-proxy"
    return url


def connect_file_url(ws_url: str, ticket: str) -> str:
    """The one-time URL a ticket's file is served at, next to the gateway proxy."""
    base = gateway_proxy_url(ws_url)
    if base.endswith("/gateway-proxy"):
        base = base[: -len("/gateway-proxy")]
    return f"{base}/connect/{ticket}"


def fetch_command(url: str, filename: str) -> str:
    """A shell command that downloads url to filename, readable by its owner only."""
    return f"(umask 077 && curl -fsS -o {filename} '{url}')"


def ws_proxy_hint(ws_url: str) -> dict[str, str]:
    """How to fetch and use lava-ws-proxy: the drop-in websocat replacement.

    ``lava-ws-proxy`` is a dependency-light python3 ProxyCommand (a stdio<->wss relay)
    that stands in for websocat one-for-one: anywhere ssh used
    ``ProxyCommand=websocat -b <wss-url>`` it now uses
    ``ProxyCommand=python3 lava-ws-proxy <wss-url>``. The returned ssh_config /
    ssh_command already do this; a client just fetches the script from this MCP and
    makes python3 + the ``websockets`` package available.
    """
    return {
        "url": gateway_proxy_url(ws_url),
        "replaces": "websocat, as a drop-in: use `python3 lava-ws-proxy <wss-url>` as "
        "the ssh ProxyCommand exactly where you used `websocat -b <wss-url>` — same "
        "final URL argument, same role.",
        "requires": "python3 and the 'websockets' package "
        "(Debian/Ubuntu: apt install python3-websockets; else pip install websockets)",
        "usage": "Fetch it once with `curl -o lava-ws-proxy <url>`; the ssh_config / "
        "ssh_command already invoke it as the ProxyCommand (run ssh from the directory "
        "you saved it in).",
    }


def build_console_ssh_command(
    session_id: str,
    key_file: str,
    ws_url: str,
    reverse_port: int,
    gateway_host: str,
) -> str:
    """``ssh -W`` command that tunnels to a console session over the WebSocket transport.

    Uses the ``lava-ws-proxy`` ProxyCommand (python3 + ``websockets``, fetched from this
    MCP — see the ``ws_proxy`` field) to reach the gateway, then ``-W`` to the reverse
    port. Run it from the directory holding the fetched ``lava-ws-proxy``."""
    return (
        f"ssh -i {key_file} -o StrictHostKeyChecking=no "
        f"-o UserKnownHostsFile=/dev/null "
        f"-o 'ProxyCommand=python3 lava-ws-proxy {ws_url}' "
        f"-W 127.0.0.1:{reverse_port} {session_id}@{gateway_host}"
    )


def build_console_services_action(
    interactive_repo: str, timeout_minutes: int = 70, revision: str = ""
) -> str:
    """The LAVA ``services`` test action that runs the ser2net-proxy console bridge.

    Returned by open_console_session so an agent can paste it straight into its
    deploy+boot job (as the first action) — no need to hunt for an example in the
    lava-mcp repo. The proxy image/scripts are fetched from ``interactive_repo``.
    """
    return (
        "- test:\n"
        "    namespace: console\n"
        "    timeout:\n"
        f"      minutes: {timeout_minutes}\n"
        "    services:\n"
        "    - name: ser2net-proxy\n"
        "      from: git\n"
        f"      repository: {interactive_repo}\n"
        "      path: interactive/ser2net-proxy/docker-compose.yml\n"
        + (f"      revision: {revision}\n" if revision else "")
    )


def build_console_ready_action(
    sentinel: str = "LAVA_MCP_CONSOLE_WRITABLE",
    timeout_minutes: int = 60,
    namespace: str = "boot",
) -> str:
    """LAVA test action that signals console-ready then hands the console to the user.

    Add as the LAST action, after deploy+boot brings the board to a shell. It echoes
    ``sentinel`` to the console (which unlocks the ser2net-proxy from read-only) and
    then execs an interactive shell that blocks — holding the job open so the user can
    work. LAVA tolerates a silent console (a test-shell expect timeout just loops), so
    NO keepalive/tick output is needed; the action ``timeout`` (set it to your job
    length) bounds the hold. The user ends the session by exiting the shell (Ctrl-D).
    ``namespace``/``connection-namespace`` MUST match your boot action's namespace so
    the step runs over the booted serial console.
    """
    return (
        "- test:\n"
        f"    namespace: {namespace}\n"
        f"    connection-namespace: {namespace}\n"
        "    timeout:\n"
        f"      minutes: {timeout_minutes}\n"
        "    definitions:\n"
        "    - from: inline\n"
        "      name: console-ready\n"
        "      path: inline/console-ready.yaml\n"
        "      repository:\n"
        "        metadata:\n"
        "          format: Lava-Test Test Definition 1.0\n"
        "          name: console-ready\n"
        "          description: signal console-ready, then hand the console to the user\n"
        "        run:\n"
        "          steps:\n"
        "          - lava-test-case console-ready --result pass\n"
        f"          - 'echo \"{sentinel}\"'\n"
        "          - 'exec \"$(command -v bash || command -v sh)\" -i'\n"
    )


def _collect_urls(node: Any, out: list[str]) -> None:
    """Append every http(s) URL found anywhere in a parsed job definition to out."""
    if isinstance(node, str):
        if node.startswith("http://") or node.startswith("https://"):
            out.append(node)
    elif isinstance(node, dict):
        for v in node.values():
            _collect_urls(v, out)
    elif isinstance(node, list):
        for v in node:
            _collect_urls(v, out)


def deploy_urls_from_definition(definition_text: str) -> list[str]:
    """Every http(s) artifact URL under the deploy actions of a job definition."""
    try:
        job = yaml.safe_load(definition_text)
    except yaml.YAMLError:
        return []
    if not isinstance(job, dict):
        return []
    urls: list[str] = []
    for action in job.get("actions", []) or []:
        if isinstance(action, dict) and "deploy" in action:
            _collect_urls(action["deploy"], urls)
    return urls


def url_match_score(target: str, candidate: str) -> int:
    """Similarity of two artifact URLs: same filename dominates, then shared path
    segments, then same host. Build-number path segments differ between builds, so a
    good template scores high on the (build-independent) filename and device segments.
    """
    t, c = urlparse(target), urlparse(candidate)
    tseg = [s for s in t.path.split("/") if s]
    cseg = [s for s in c.path.split("/") if s]
    score = 0
    if t.netloc and t.netloc == c.netloc:
        score += 2
    if tseg and cseg and tseg[-1] == cseg[-1]:  # same artifact filename
        score += 5
    score += len(set(tseg) & set(cseg))  # shared path segments (device, image family)
    return score


def console_ready_in_logs(logs_text: str, sentinel: str) -> bool:
    """True once the board has echoed the console-ready ``sentinel`` in the job log.

    The proxy flips the console from read-only to writable when it sees the sentinel
    on the console; the same string lands in the job log as board output. Ignore the
    ``CONSOLE_READY_SENTINEL=<sentinel>`` env declaration echoed at job start, which
    is present from the very beginning and does not mean the board is up.
    """
    if not sentinel:
        return False
    for line in logs_text.splitlines():
        if sentinel in line and "CONSOLE_READY_SENTINEL" not in line:
            return True
    return False


def _lava_username(whoami: Any) -> str | None:
    """Pull the LAVA username out of a ``system/whoami/`` response."""
    if isinstance(whoami, dict):
        for key in ("user", "username"):
            value = whoami.get(key)
            if value:
                return str(value)
        return None
    if isinstance(whoami, str):
        return whoami.strip() or None
    return None


def _enforce_user_allowlist(username: str | None, allow: tuple[str, ...]) -> None:
    """Raise ``PermissionError`` if an allowlist is set and ``username`` is off it."""
    if allow and (username is None or username not in allow):
        raise PermissionError(
            f"LAVA user {username!r} is not permitted to use interactive board "
            "sessions on this server"
        )


def _require_remote_access_device(
    client: LavaClient, device_type: str, tag: str
) -> None:
    """Ensure at least one device of ``device_type`` carries the remote-access tag.

    Interactive sessions may only run on devices an admin has opted in by tagging.
    Fail fast with an actionable message rather than submitting a job that would
    queue forever against a device-type with no permitted device.
    """
    if not tag:
        return
    result = client.list_devices(
        device_type=device_type, limit=1, **{"tags__name": tag}
    )
    count = result.get("count")
    if count is None:
        count = len(result.get("results") or [])
    if not count:
        raise PermissionError(
            f"Remote access is not enabled for device-type {device_type!r}: no device "
            f"carries the {tag!r} tag. Ask a lab admin to tag a device of this type "
            "for remote access, or choose a different device-type."
        )


# LAVA schedules onto a board only in these health states.
_SCHEDULABLE_HEALTH = ("Good", "Unknown")


def _has_proxyable_console(client: LavaClient, hostname: str) -> bool:
    """Whether the console proxy can reach the serial console of ``hostname``."""
    return client.console_endpoint(hostname) is not None


def _require_proxyable_console(
    client: LavaClient,
    device_type: str,
    hostname: str | None = None,
    remote_access_tag: str = "",
) -> None:
    """Refuse a console session that no board could serve.

    Looks at ``hostname`` if given, else at the boards of ``device_type`` that carry
    ``remote_access_tag`` (all of them if it is empty). The board is only known once
    LAVA schedules the job, so this raises only if it is certain: every candidate was
    read, and none has a console the proxy can reach.
    """
    unproxyable: list[str] = []
    try:
        if hostname:
            hosts = [hostname]
        else:
            filters = {"tags__name": remote_access_tag} if remote_access_tag else {}
            page = client.list_devices(device_type=device_type, limit=50, **filters)
            hosts = [row["hostname"] for row in page["results"]]
            if page.get("count", len(hosts)) > len(hosts):
                return
        for host in hosts:
            if _has_proxyable_console(client, host):
                return
            unproxyable.append(host)
        if not unproxyable:
            return
        command = client.console_connection_command(unproxyable[0])
    except Exception:  # noqa: BLE001 - can't tell, so let LAVA's answer decide
        return
    note = _unproxyable_console_note({"hostname": unproxyable[0], "command": command})
    if not hostname:
        note = f"no {device_type!r} device has a serial console to proxy. E.g. {note}"
    raise ValueError(note)


def _require_session_device(
    client: LavaClient, device_type: str, hostname: str, tag: str
) -> None:
    """Ensure ``hostname`` can host an interactive session of ``device_type``.

    The board must exist, be of ``device_type``, be in a health state LAVA
    schedules onto, and carry the remote-access tag. Otherwise the job would be
    refused or queue forever.
    """
    try:
        dev = client.get_device(hostname)
    except LavaError as exc:
        if exc.status == 404:
            raise ValueError(f"No device {hostname!r} on this LAVA instance.") from exc
        raise
    dev_type = dev.get("device_type")
    if dev_type != device_type:
        raise ValueError(
            f"Device {hostname!r} is a {dev_type!r}, not a {device_type!r}. "
            f"Pass device_type={dev_type!r}."
        )
    health = dev.get("health")
    if health not in _SCHEDULABLE_HEALTH:
        raise PermissionError(
            f"Device {hostname!r} has health {health!r}, so LAVA will not schedule "
            "a session on it. Ask a lab admin, or choose another board."
        )
    if not tag:
        return
    result = client.list_devices(hostname=hostname, limit=1, **{"tags__name": tag})
    if not result.get("count"):
        raise PermissionError(
            f"Remote access is not enabled for device {hostname!r}: it does not "
            f"carry the {tag!r} tag. Ask a lab admin to tag it for remote access."
        )


def _require_test_services_device(client: LavaClient, hostname: str) -> None:
    """Ensure ``hostname`` opts into LAVA Test Services, needed for the serial console.

    The console proxy runs as a Test Services container on the worker, which LAVA only
    permits on devices whose dictionary sets ``allow_test_services: true``. Fail with an
    actionable message rather than submitting a job LAVA would reject at validation.
    """
    if not client.allows_test_services(hostname):
        raise PermissionError(
            f"Serial console needs 'allow_test_services' enabled in the device "
            f"dictionary for {hostname!r}, but it is not set — a console proxy cannot "
            "be started on this device. Ask a lab admin to enable it."
        )


def _require_test_services_device_type(
    client: LavaClient, device_type: str, remote_access_tag: str = ""
) -> None:
    """Pre-flight for a device_type console: at least ONE schedulable board must allow
    Test Services.

    ``allow_test_services`` is per-board (like the ser2net console port), NOT uniform
    across a device-type, so we must not refuse just because the first-listed board
    lacks it — some boards of the type may enable it while others don't. We scan the
    candidate boards (those carrying the remote-access tag the job pins to, since LAVA
    only schedules the session onto one of those) and pass as soon as one enables it;
    we refuse only when we could read at least one candidate and none did. The board
    LAVA finally assigns is resolved at runtime. Best-effort: skips silently if the
    inventory can't be read (or no candidate is readable)."""
    filters = {"tags__name": remote_access_tag} if remote_access_tag else {}
    try:
        page = client.list_devices(device_type=device_type, limit=50, **filters)
    except Exception:  # noqa: BLE001 - pre-flight is best-effort
        return
    checked = False
    for row in page.get("results", []) or []:
        host = row.get("hostname")
        if not host:
            continue
        try:
            allowed = client.allows_test_services(host)
        except Exception:  # noqa: BLE001 - skip a device we can't read
            continue
        checked = True
        if allowed:
            return  # at least one candidate board enables Test Services
    if checked:
        raise PermissionError(
            f"no {device_type!r} device (tagged for remote access) enables "
            "'allow_test_services', which the serial console needs. The board-session "
            "container cannot reach the lab's ser2net endpoint directly, so the console "
            "is only available via the Test Services proxy (console=true) — there is no "
            "manual workaround from inside the container. Open the board session "
            "without console=true for host-side access, or ask a lab admin to enable "
            "'allow_test_services' on a board of this type."
        )


def _discover_console_target(client: LavaClient, job_id: int | str | None) -> dict:
    """Resolve the serial console for the board a job actually landed on.

    The ser2net port is per-board and only known once LAVA schedules the job onto a
    specific device, so it cannot be discovered up-front from a representative device.
    This reads the job's ``actual_device`` (set at scheduling) and inspects that board's
    connection command. Works for both a board session (Mode 1) and a standalone console
    job (Mode 2) — both have a job on a real board. Returns a status dict:

      {"status": "pending"}                     job not scheduled / device unknown yet
      {"status": "unsupported", "command": ...} console command is not a ser2net telnet
                                                we can proxy (another lab's tooling)
      {"status": "ok", "host": ..., "port": ...} proxyable ser2net endpoint
    """
    if job_id is None:
        return {"status": "pending"}
    try:
        job = client.get_job(job_id)
        host = job.get("actual_device") if isinstance(job, dict) else None
        if not host:
            return {"status": "pending"}
        cmd = client.console_connection_command(host)
    except Exception:  # noqa: BLE001 - discovery is best-effort
        return {"status": "pending"}
    endpoint = ser2net_endpoint(cmd or "")
    if endpoint is None:
        return {"status": "unsupported", "command": cmd, "hostname": host}
    return {"status": "ok", "host": endpoint[0], "port": endpoint[1], "hostname": host}


def _unproxyable_console_note(res: dict) -> str:
    """Agent-facing explanation when a board's console cannot be proxied."""
    cmd = res.get("command")
    if not cmd:
        return (
            f"serial console unavailable: the device dictionary of "
            f"{res.get('hostname')} has no command to connect to a serial console, so "
            "there is nothing to proxy. This is normal for emulated devices such as "
            "QEMU, where LAVA talks to the emulator directly."
        )
    return (
        f"serial console unavailable: this lab reaches board {res.get('hostname')}'s "
        f"console via {cmd!r}, but lava-mcp can only proxy ser2net (telnet) consoles. Use a "
        "board session (open_board_session without console) for host-side access."
    )


def _find_session_job(client: LavaClient, session_id: str) -> int | None:
    """The live LAVA job carrying ``session_id``, or None.

    A standalone console session only learns its job when the caller passes job_id;
    without it the proxy is never told which ser2net port to relay. The session id is
    in the job's environment, so look the job up by it instead.
    """
    try:
        page = client.list_jobs(
            limit=2,
            definition__contains=f"SESSION_ID: {session_id}",
            state__in="Submitted,Scheduling,Scheduled,Running",
        )
    except LavaError:
        return None
    jobs = page.get("results") or []
    return jobs[0].get("id") if len(jobs) == 1 else None


_CONSOLE_NOT_WIRED = (
    "the console proxy has not been told which ser2net port to relay yet, so it will "
    "carry no bytes: pass job_id (the LAVA job running the proxy) to attach_console or "
    "check_console_ready, once the job has been scheduled"
)


_CONSOLE_PROXY_NOT_CONNECTED = (
    "the board's console is known, but the console proxy in the job has not dialled "
    "in to the gateway yet, so it could not be told; call attach_console or "
    "check_console_ready again once the job is running"
)


def _adopt_console_job(gateway: Any, session: Any, job_id: int | str) -> None:
    """Point a console session at ``job_id``. A different job (e.g. the session's job
    resubmitted onto another board) may sit on another board, so the cached ser2net
    target is dropped and re-discovered from that job."""
    if session.job_id is not None and str(session.job_id) == str(job_id):
        return
    if session.job_id is not None:
        session.console_target = None
    session.job_id = job_id
    gateway.manager.save(session)


async def _ensure_console_target(
    client: LavaClient, gateway: Any, session: Any, job_id: int | str | None
) -> dict:
    """Resolve a console session's ser2net endpoint (from the assigned board) and push
    it to the proxy over the reverse tunnel. Idempotent — safe to call repeatedly as a
    job schedules; re-pushes an already-known target. Returns the status dict from
    _discover_console_target (or an "ok" dict for an already-known target)."""
    if session.console_target is not None:
        host, port = session.console_target
        pushed = await asyncio.to_thread(
            gateway.set_console_target, session.session_id, host, port
        )
        return {"status": "ok", "host": host, "port": port, "pushed": pushed}
    res = await asyncio.to_thread(_discover_console_target, client, job_id)
    if res.get("status") == "ok":
        session.console_target = (res["host"], res["port"])
        res["pushed"] = await asyncio.to_thread(
            gateway.set_console_target, session.session_id, res["host"], res["port"]
        )
    return res


async def _wire_console(
    client: LavaClient,
    gateway: Any,
    session: Any,
    console_session: Any,
    board_connected: bool,
    wait_seconds: int,
) -> str:
    """Wire a board session's paired console proxy to the assigned board's ser2net
    endpoint. Returns a note for the caller/agent."""
    if not board_connected:
        return (
            "board session has not connected yet; the serial console will be wired "
            "when you call attach_console(console_session_id)"
        )
    # wait for the proxy to dial in, then push the endpoint the board actually got
    await gateway.wait_connected(
        console_session.session_id, timeout=min(wait_seconds, 60)
    )
    res = await _ensure_console_target(client, gateway, console_session, session.job_id)
    if res.get("status") == "unsupported":
        return _unproxyable_console_note(res)
    if res.get("status") != "ok":
        return (
            "could not resolve the board's console endpoint yet (job may still be "
            "scheduling) — retry with attach_console(console_session_id)"
        )
    return (
        "call attach_console(console_session_id) for the live serial console "
        f"(endpoint {res['host']}:{res['port']})"
    )


def _require_owner(session: Any, username: str) -> None:
    """Raise ``PermissionError`` unless ``username`` owns ``session``.

    Sessions grant access to lab hardware, so only the LAVA user who opened one may
    operate on it — otherwise any allowlisted user could pivot into another user's
    board or console.
    """
    owner = getattr(session, "owner", None)
    if owner is not None and owner != username:
        raise PermissionError(f"session {session.session_id} belongs to another user")


def _artifact_base_url(config: Config, streamable_path: str) -> str:
    """External ``.../artifacts`` base for artifact URLs handed to jobs.

    Uses ``artifact_base_url`` when set, else derives it from the gateway WebSocket
    URL (same host/scheme, same ``/mcp`` prefix Caddy already routes here). Empty when
    neither is configured — the store cannot advertise a fetch URL, so it stays off.
    """
    if config.artifact_base_url:
        return config.artifact_base_url.rstrip("/")
    if not config.gateway_ws_url:
        return ""
    parsed = urlparse(config.gateway_ws_url)
    scheme = "https" if parsed.scheme in ("wss", "https") else "http"
    return f"{scheme}://{parsed.netloc}{streamable_path.rstrip('/')}/artifacts"


def _presented_token(request: Any) -> str | None:
    """Extract the bearer token from an artifact request's Authorization header.

    LAVA's remote-artifact-token substitution replaces the header VALUE with the raw
    secret, so the value is usually the token itself; humans/containers may prefix it
    with ``Bearer``/``Token``. Accept both.
    """
    value = request.headers.get("authorization")
    if not value:
        return None
    parts = value.split(None, 1)
    if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
        return parts[1]
    return value


_TERMINAL_JOB_STATES = {"Finished", "Canceling", "Canceled"}

# How long close_*_session waits for a job it asked to end before cancelling it. The
# dispatcher needs a few seconds, then powers the board off before reporting.
SESSION_END_WAIT = 180.0
SESSION_END_POLL = 5.0


def _session_end_request(result: str, reason: str) -> tuple[str, str]:
    """Check a close request's result and reason, returning them cleaned up."""
    if result not in ("complete", "incomplete"):
        raise ValueError("result must be 'complete' or 'incomplete'")
    reason = " ".join(reason.replace("'", "").replace(">", "").split())
    if result == "incomplete" and not reason:
        reason = "closed by lava-mcp"
    return result, reason


async def _wait_for_job_end(cl: LavaClient, job_id: int) -> dict[str, Any] | None:
    """Poll a job until it has finished, for up to SESSION_END_WAIT seconds.

    Returns the finished job, or None if it is still going (or can't be read).
    """
    deadline = time.monotonic() + SESSION_END_WAIT
    while time.monotonic() < deadline:
        await asyncio.sleep(SESSION_END_POLL)
        try:
            job = await asyncio.to_thread(cl.get_job, job_id)
        except LavaError:
            continue
        if (job or {}).get("state") == "Finished":
            return job
    return None


async def _end_session_job(
    cl: LavaClient, job_id: int, ask_to_end: Any
) -> dict[str, Any]:
    """End a session's job by asking it to finish, cancelling only as a fallback.

    ``ask_to_end`` is a coroutine function that signals the job and returns whether
    the signal was delivered. Returns how the job ended and its final state; a
    failed cancel raises LavaError so the caller can keep the session.
    """
    asked = False
    try:
        asked = bool(await ask_to_end())
    except (GatewayError, OSError, TimeoutError) as exc:
        logger.info("gateway: could not ask job %s to end: %s", job_id, exc)
    job = await _wait_for_job_end(cl, job_id) if asked else None
    ended_by = "session"
    if job is None:
        ended_by = "cancel"
        await asyncio.to_thread(cl.cancel_job, job_id)
        job = await _wait_for_job_end(cl, job_id)
    job = job or {}
    ending = {
        "ended_by": ended_by,
        "job_state": job.get("state"),
        "job_health": job.get("health"),
        "failure_comment": job.get("failure_comment"),
    }
    if job.get("health") == "Incomplete":
        # a reason given by the job itself is on its lava/job result instead
        try:
            ending["job_error"] = await asyncio.to_thread(cl.job_error, job_id)
        except LavaError:
            ending["job_error"] = None
    return ending


def _ref_from_version(version: Any) -> str:
    """Best-effort git ref from a LAVA ``system/version`` string.

    LAVA reports a git-describe-style version, e.g.
    ``2026.07-qualcomm-2026.07-42-7bca805b9`` — the trailing ``-<count>-<sha>`` gives
    the exact deployed commit, which we use as the ref. A plain release like ``2026.07``
    is returned as-is (a tag). Empty if unusable. The derived ref must exist in the
    configured LAVA_SOURCE_REPO (i.e. the repo the running LAVA was actually built from).
    """
    text = version.strip() if isinstance(version, str) else ""
    if not text:
        return ""
    match = re.search(r"-\d+-g?([0-9a-f]{7,40})$", text)
    return match.group(1) if match else text


def _docs_preamble(config: Config) -> str:
    """Doc-reading preamble prepended to the server instructions — ONLY when the
    deployment declares its LAVA source (LAVA_SOURCE_REPO), because read_lava_docs
    fetches the docs from that repo. With no source configured there is nothing to
    read, so we emit nothing and never tell the agent to read docs."""
    if not config.lava_source_repo:
        if not config.lava_docs_fallback_url:
            return ""
        return (
            "DOCUMENTATION IS AVAILABLE — the read_lava_docs tool fetches LAVA's docs "
            f"(and source) from {config.lava_docs_fallback_url} at the ref closest to "
            "this instance's version (each answer names the ref, and notes when it is "
            "not the exact build). Read SELECTIVELY: list a directory such as "
            "read_lava_docs('doc/content/technical-references/') and read only the "
            "pages for the deploy and boot methods your job uses.\n\n"
        )
    ref = config.lava_source_ref or "the deployed version"
    lines = [
        "DOCUMENTATION IS AVAILABLE — the read_lava_docs tool serves LAVA's docs (and "
        "source) from a local mirror of the deployed build, so you can confirm behaviour "
        "rather than guess it. Read SELECTIVELY, not wholesale: the technical reference "
        "has dozens of pages (one per boot method, one per deploy method, one per "
        "service), and reading them all wastes your context. Instead: if unfamiliar with "
        "LAVA, read the few core pages that explain the model "
        "(read_lava_docs('doc/content/technical-references/architecture.md'), then "
        "job-definition/job.md and results.md); then, before a job that deploys, LIST the "
        "section (read_lava_docs('doc/content/technical-references/')) and read ONLY the "
        "page(s) for the specific deploy/boot method(s) your job uses (e.g. "
        "deploy/to-fastboot.md, boot/method-u-boot.md). Do not guess at a method's "
        "parameters when its page is one read away. (If read_lava_docs says the mirror is "
        "not ready, the server is still starting or the LAVA API is unreachable — retry "
        "shortly.)",
        "You can also READ THE DEPLOYED LAVA SOURCE with the same read_lava_docs tool — "
        "it mirrors the exact build behind this instance "
        f"({config.lava_source_repo} at ref {ref}), so when the docs don't settle a "
        "question you can check the code itself (e.g. read_lava_docs('lava_dispatcher/"
        "actions/deploy/'), or a specific module) and be certain it matches what is "
        "running. Source is even larger than the docs, so reading it also consumes your "
        "context — reach for it only when the docs don't answer, and read the specific "
        "module in question, not whole directories. Docs and source are served only once "
        "the mirror has checked out; if read_lava_docs reports it is not ready, retry "
        "shortly.",
    ]
    return "\n\n".join(lines) + "\n\n"


def _metadata_filters(metadata: dict | None) -> dict[str, Any]:
    """Turn a {key: value} metadata filter into LAVA ``metadata__<key>`` query params.

    The key may be nested and/or carry a Django lookup with ``__`` (e.g. ``build__id``,
    ``branch__startswith``); LAVA's MetadataFilterMixin resolves it against the job's
    metadata dict. Non-dict input yields no filter.
    """
    if not isinstance(metadata, dict):
        return {}
    return {f"metadata__{key}": value for key, value in metadata.items()}


def _token_names_only(rows: Any) -> list[dict]:
    """Reduce a LAVA remote-artifact-tokens listing to names only.

    The REST endpoint returns each token as ``{"name", "token"}``; the token value is
    secret, so we drop it and expose only the name (paginated or bare-list responses
    both handled).
    """
    results = rows.get("results", rows) if isinstance(rows, dict) else rows
    return [
        {"name": r["name"]}
        for r in (results or [])
        if isinstance(r, dict) and r.get("name")
    ]


def _log_tool_call(name: str, outcome: str, start: float) -> None:
    """Log a tool call's name, outcome (ok, failed or error) and duration."""
    logger.info("tool %s %s in %.2fs", name, outcome, time.monotonic() - start)


def _client_address(request: Any) -> str:
    """The client's address: Caddy's X-Real-Ip if set, else the peer address."""
    real = request.headers.get("x-real-ip", "").strip()
    if real:
        return real[:64]
    return request.client.host if request.client else "?"


class _TimedDownload:
    """Wrap an ASGI response to log how many bytes it sent, and how fast."""

    def __init__(
        self, inner: Any, artifact_id: str, client: str, agent: str, ranged: bool
    ) -> None:
        self.inner = inner
        self.artifact_id = artifact_id
        self.client = client
        self.agent = agent
        self.ranged = ranged

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Send the response, counting body bytes, and log when it ends."""
        status, sent, start = 0, 0, time.monotonic()

        async def counting_send(message: Any) -> None:
            """Note the status and body size of each message on its way out."""
            nonlocal status, sent
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                sent += len(message.get("body", b""))
            await send(message)

        try:
            await self.inner(scope, receive, counting_send)
        finally:
            elapsed = time.monotonic() - start
            logger.info(
                "artifact GET %s status=%s bytes=%d seconds=%.1f rate=%.2fMB/s "
                "client=%s range=%s ua=%r",
                self.artifact_id,
                status,
                sent,
                elapsed,
                sent / elapsed / 1e6 if elapsed > 0 else 0.0,
                self.client,
                "yes" if self.ranged else "no",
                self.agent[:80],
            )


def _register_artifact_routes(
    mcp: MCPServer, config: Config, artifacts: ArtifactStore
) -> None:
    """Mount the artifact PUT (upload) / GET (fetch) routes on the MCP app.

    Siblings of the gateway WebSocket route under ``/mcp/artifacts`` — Caddy already
    routes ``/mcp*`` here, so uploads/downloads ride the same 443 path the dispatcher,
    a device-connected container, or the DUT can reach. Access is by capability id +
    bearer token; a bound job that has finished 410s and drops the artifact.
    """
    from starlette.responses import FileResponse, JSONResponse
    from starlette.routing import Route

    def _server_client() -> LavaClient | None:
        """A client for the server's own LAVA lookups, or None if no LAVA is pinned."""
        # For best-effort job-binding checks only; works when the server is pinned to
        # a LAVA instance. Over HTTP it is anonymous, so a job the anonymous user
        # can't see is not checked. Multi-tenant (no LAVA_URL) skips the check.
        try:
            return client_from(config, None)
        except LavaError:
            return None

    def _authorized(request: Any) -> Any:
        """The artifact a request may access, or an error response."""
        artifact_id = request.path_params["artifact_id"]
        art = artifacts.get(artifact_id)
        if art is None:
            return None, JSONResponse({"error": "not found"}, status_code=404)
        if not artifacts.verify_token(art, _presented_token(request)):
            return None, JSONResponse({"error": "unauthorized"}, status_code=401)
        return art, None

    async def _put(request: Any) -> Any:
        """Store an artifact's upload."""
        art, err = _authorized(request)
        if err is not None:
            return err
        if art.state != "await_upload":
            return JSONResponse({"error": "already uploaded"}, status_code=409)
        length = request.headers.get("content-length")
        try:
            await artifacts.write_stream(
                art, request.stream(), int(length) if length is not None else None
            )
        except ArtifactError as exc:
            return JSONResponse(
                {"error": str(exc), "reason": exc.reason, **exc.details},
                status_code=413,
            )
        return JSONResponse(
            {"stored": True, "artifact_id": art.artifact_id, "size": art.size_actual}
        )

    async def _get(request: Any) -> Any:
        """Serve a stored artifact, unless its bound job has finished."""
        art, err = _authorized(request)
        if err is not None:
            return err
        if art.state != "stored":
            return JSONResponse({"error": "not uploaded yet"}, status_code=409)
        if art.bind_job_id is not None:
            lava = _server_client()
            if lava is not None:
                try:
                    # off the event loop, which is also sending other downloads
                    job = await asyncio.to_thread(lava.get_job, art.bind_job_id)
                    state = (job or {}).get("state")
                except LavaError:
                    state = None
                if state in _TERMINAL_JOB_STATES:
                    artifacts.delete(art.artifact_id)
                    return JSONResponse(
                        {"error": "bound job finished"}, status_code=410
                    )
        return _TimedDownload(
            FileResponse(
                artifacts.blob_path(art),
                filename=art.filename,
                media_type="application/octet-stream",
            ),
            art.artifact_id,
            _client_address(request),
            request.headers.get("user-agent", ""),
            "range" in request.headers,
        )

    async def _endpoint(request: Any) -> Any:
        """Route an artifact request to upload or download by its method."""
        return await (_put(request) if request.method == "PUT" else _get(request))

    base = MCP_PATH + "/artifacts"
    for path in (
        f"{base}/{{artifact_id}}",
        f"{base}/{{artifact_id}}/{{filename:path}}",
    ):
        mcp._custom_starlette_routes.append(
            Route(path, _endpoint, methods=["GET", "PUT"])
        )


# Title and behaviour hints for each tool, so clients can show a readable name
# and tell reads from writes. Kinds: "read" changes nothing; "write" changes
# state in LAVA or this server but can be repeated or undone; "destructive"
# removes something for good. Every tool talks to an outside LAVA instance.
_TOOL_INFO: dict[str, tuple[str, str]] = {
    "whoami": ("Who am I", "read"),
    "version": ("LAVA version", "read"),
    "list_remote_artifact_tokens": ("List remote artifact tokens", "read"),
    "read_lava_docs": ("Read LAVA docs and source", "read"),
    "list_devices": ("List devices", "read"),
    "get_device": ("Get device", "read"),
    "get_device_dictionary": ("Get device dictionary", "read"),
    "get_qdl_info": ("Get QDL flashing info", "read"),
    "list_device_types": ("List device types", "read"),
    "list_workers": ("List workers", "read"),
    "list_jobs": ("List jobs", "read"),
    "get_job": ("Get job", "read"),
    "get_job_definition": ("Get job definition", "read"),
    "find_boot_template": ("Find a boot template job", "read"),
    "get_job_logs": ("Get job logs", "read"),
    "get_job_log_count": ("Count job log lines", "read"),
    "get_job_configuration": ("Get job configuration", "read"),
    "get_job_results": ("Get job results", "read"),
    "find_job_errors": ("Find job errors", "read"),
    "get_job_stats": ("Job statistics", "read"),
    "list_tags": ("List tags", "read"),
    "get_queue": ("Job queue", "read"),
    "get_running": ("Running jobs per device type", "read"),
    "get_lab_health": ("Lab health", "read"),
    "validate_job": ("Validate a job definition", "read"),
    "submit_job": ("Submit a job", "write"),
    "cancel_job": ("Cancel a job", "destructive"),
    "resubmit_job": ("Resubmit a job", "write"),
    "open_board_session": ("Open a board session", "write"),
    "run_in_session": ("Run a command in a board session", "write"),
    "run_device_command": ("Run a device power or recovery command", "write"),
    "close_board_session": ("Close a board session", "destructive"),
    "list_board_sessions": ("List board sessions", "read"),
    "attach_shell": ("Attach to a board session shell", "write"),
    "check_serial_console_support": ("Check serial console support", "read"),
    "open_console_session": ("Open a serial console session", "write"),
    "check_console_ready": ("Check console readiness", "read"),
    "attach_console": ("Attach to the serial console", "write"),
    "close_console_session": ("Close a serial console session", "destructive"),
    "create_artifact_upload": ("Create an artifact upload slot", "write"),
    "delete_artifact": ("Delete an artifact", "destructive"),
    "list_artifacts": ("List my artifacts", "read"),
    "get_admin_file": ("Read an admin file", "read"),
    "set_admin_file": ("Replace an admin file", "destructive"),
    "set_device_health": ("Set device health", "write"),
    "set_worker_health": ("Set worker health", "write"),
    "report_bug": ("Report a lava-mcp bug", "write"),
    "my_bug_reports": ("My bug reports", "read"),
    "list_bug_reports": ("List bug reports", "read"),
    "respond_bug_report": ("Reply to a bug report", "write"),
    "resolve_bug_report": ("Resolve a bug report", "write"),
    "purge_bug_report": ("Delete a bug report", "destructive"),
}


# Failures whose message is meant for the caller: LAVA's answer, a refused
# permission, a bad argument, or a gateway, artifact or bug-report problem.
_EXPECTED_ERRORS = (
    LavaError,
    PermissionError,
    ValueError,
    GatewayError,
    ArtifactError,
    BugReportError,
)


def _sha256(text: str | None) -> str:
    """Content hash for the admin files; "absent" for a file that doesn't exist."""
    if text is None:
        return "absent"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tool_annotations(name: str) -> tuple[str | None, ToolAnnotations | None]:
    """The title and MCP annotations for a tool, from _TOOL_INFO."""
    info = _TOOL_INFO.get(name)
    if info is None:
        return None, None
    title, kind = info
    return title, ToolAnnotations(
        title=title,
        read_only_hint=kind == "read",
        destructive_hint=kind == "destructive",
        idempotent_hint=kind == "read",
        open_world_hint=True,
    )


def build_server(config: Config) -> MCPServer:
    """Create an MCP server exposing LAVA operations as tools.

    Read/observe tools are always registered. Write tools are registered unless
    ``read_only``. Interactive board-session tools are registered when the SSH
    gateway is enabled (hosted mode).
    """
    gateway = Gateway(config) if config.gateway_enabled else None
    connect_tickets = TicketStore(ttl=900.0)

    if gateway is not None and not config.gateway_allow_ips:
        # The gateway still requires a valid per-session key, but with no source-IP
        # allowlist anyone on the network may attempt to connect. Strongly recommend
        # restricting it to the lab (and any human/VPN ranges).
        logger.warning(
            "gateway enabled with no LAVA_MCP_GATEWAY_ALLOW_IPS: the SSH gateway "
            "accepts connections from any source IP. Set an allowlist for the lab "
            "(and human/VPN) networks."
        )

    # NOTE: the gateway is a process-lifetime singleton running in its own thread.
    # It is deliberately NOT started/stopped via the MCP server lifespan: in stateful
    # streamable-HTTP the lifespan tears down per session, which would stop the
    # gateway's event loop while its listening socket stays open (handshakes then
    # hang). The gateway tools call ensure_started(); the daemon thread exits with
    # the process.
    mcp = MCPServer(
        "lava",
        instructions=_docs_preamble(config) + _SERVER_INSTRUCTIONS,
        version=server_version(),
    )

    def tool() -> Any:
        """``mcp.tool()`` with the title and hints from ``_TOOL_INFO``, and with
        the reason for an expected failure passed back to the caller (mcp hides
        the message of any exception that isn't a ToolError)."""

        def register(fn: Any) -> Any:
            """Register fn as a tool, with its annotations and errors passed back as text."""
            title, annotations = _tool_annotations(fn.__name__)
            if inspect.iscoroutinefunction(fn):

                @functools.wraps(fn)
                async def run(*args: Any, **kwargs: Any) -> Any:
                    """Call the tool, turning an expected error into a ToolError."""
                    start, outcome = time.monotonic(), "error"
                    try:
                        result = await fn(*args, **kwargs)
                        outcome = "ok"
                        return result
                    except _EXPECTED_ERRORS as exc:
                        outcome = "failed"
                        raise ToolError(str(exc)) from exc
                    finally:
                        _log_tool_call(fn.__name__, outcome, start)

            else:

                @functools.wraps(fn)
                def run(*args: Any, **kwargs: Any) -> Any:
                    """Call the tool, turning an expected error into a ToolError."""
                    start, outcome = time.monotonic(), "error"
                    try:
                        result = fn(*args, **kwargs)
                        outcome = "ok"
                        return result
                    except _EXPECTED_ERRORS as exc:
                        outcome = "failed"
                        raise ToolError(str(exc)) from exc
                    finally:
                        _log_tool_call(fn.__name__, outcome, start)

            return mcp.tool(title=title, annotations=annotations)(run)

        return register

    if gateway is not None:
        # Serve the gateway's SSH-over-WebSocket bridge as a route on this same app
        # (one port), at a sub-path of the MCP endpoint: <streamable_http_path>/
        # gateway-ssh, i.e. /mcp/gateway-ssh. Caddy already routes /mcp* here and
        # bypasses anubis, so the dial-out/consumer SSH streams ride wss:// on 443.
        from starlette.routing import WebSocketRoute

        async def _gateway_ws_endpoint(websocket: Any) -> None:
            """Bridge a WebSocket to the ssh gateway."""
            await asyncio.to_thread(gateway.ensure_started)
            await gateway.bridge_websocket(websocket)

        ws_path = MCP_PATH + "/gateway-ssh"
        # MCPServer folds _custom_starlette_routes into the Starlette app it builds for
        # the streamable-HTTP transport; a WebSocketRoute rides along fine (the list is
        # typed for HTTP Routes, but Starlette's router accepts WebSocketRoute too).
        mcp._custom_starlette_routes.append(
            WebSocketRoute(ws_path, _gateway_ws_endpoint)  # type: ignore[arg-type]
        )

        # Serve the dependency-light Python ProxyCommand helper next to the gateway WS,
        # so a client can `curl <mcp>/gateway-proxy` and point ssh at it. This generic
        # copy is also what the interactive/ser2net images bake in as lava-ws-proxy; the
        # attach tools hand back a per-session variant that embeds the key. Needs only
        # python3 + the `websockets` package. See lava_mcp/wsproxy.py.
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route

        async def _gateway_proxy_endpoint(request: Any) -> Any:
            """Serve the lava-ws-proxy script."""
            return PlainTextResponse(
                PROXY_SCRIPT,
                media_type="text/x-python; charset=utf-8",
                headers={"Content-Disposition": 'inline; filename="lava-ws-proxy"'},
            )

        proxy_path = MCP_PATH + "/gateway-proxy"
        mcp._custom_starlette_routes.append(
            Route(proxy_path, _gateway_proxy_endpoint, methods=["GET"])
        )

        # attach_shell/attach_console hand their key-bearing files out through
        # one-time tickets, so the key never appears in a tool result.
        async def _connect_file_endpoint(request: Any) -> Any:
            """Serve a ticket's file once; 404 if the ticket is unknown, used or expired."""
            found = connect_tickets.redeem(request.path_params["ticket"])
            if found is None:
                return PlainTextResponse("no such ticket\n", status_code=404)
            content, filename = found
            return PlainTextResponse(
                content,
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "no-store",
                },
            )

        mcp._custom_starlette_routes.append(
            Route(
                MCP_PATH + "/connect/{ticket}", _connect_file_endpoint, methods=["GET"]
            )
        )
        # exposed for tests/introspection; the tools capture `gateway` via closure
        mcp._lava_gateway = gateway  # type: ignore[attr-defined]
        mcp._lava_connect_tickets = connect_tickets  # type: ignore[attr-defined]

    artifacts: ArtifactStore | None = None
    if config.artifacts_enabled:
        base_url = _artifact_base_url(config, MCP_PATH)
        if not base_url:
            logger.warning(
                "artifacts enabled but no base URL resolvable; set "
                "LAVA_MCP_ARTIFACT_BASE_URL or LAVA_MCP_GATEWAY_WS_URL — store disabled"
            )
        else:
            artifacts = ArtifactStore(
                config.artifact_dir or None,
                base_url=base_url,
                ttl_default=config.artifact_ttl_default,
                ttl_max=config.artifact_ttl_max,
                max_bytes=config.artifact_max_bytes,
                min_free_fraction=config.artifact_min_free_fraction,
            )
            _register_artifact_routes(mcp, config, artifacts)
            mcp._lava_artifacts = artifacts  # type: ignore[attr-defined]

    bugs: BugReportStore | None = None
    if config.bug_reports_enabled:
        bugs = BugReportStore(
            config.bug_report_dir or None,
            max_report_bytes=config.bug_report_max_bytes,
            total_max_bytes=config.bug_report_total_max_bytes,
            max_count=config.bug_report_max_count,
        )
        mcp._lava_bug_reports = bugs  # type: ignore[attr-defined]

    def client() -> LavaClient:
        """Resolve the LAVA client for the current request (per-client creds)."""
        return client_from(config, _request_headers.get())

    def require_user(allow: tuple[str, ...]) -> str:
        """Resolve the caller's LAVA user (via whoami) and enforce ``allow``.

        Discovers the username with the caller's own token and raises
        ``PermissionError`` when ``allow`` is set and excludes them. Returns the
        resolved username (empty string if none reported). General LAVA-proxy tools
        do not call this — they are open to any token holder.
        """
        username = _lava_username(client().whoami())
        _enforce_user_allowlist(username, allow)
        return username or ""

    def require_bug_admin() -> str:
        """Gate the bug-review tools on LAVA admin (superuser) status.

        Reviewing the inbox means reading other users' reports, so the caller must
        authenticate as a LAVA admin — detected via the REST API (see
        ``LavaClient.is_admin``), not self-asserted. When ``bug_admin_users`` is also
        set it narrows further: the caller must be a LAVA admin *and* named in it.
        Raises ``PermissionError`` otherwise. Returns the resolved username.
        """
        c = client()
        username = _lava_username(c.whoami()) or ""
        if not c.is_admin():
            raise PermissionError(
                "reviewing bug reports requires a LAVA admin (superuser) account"
            )
        if config.bug_admin_users and username not in config.bug_admin_users:
            raise PermissionError(
                f"LAVA user {username!r} is not permitted to review bug reports"
            )
        return username

    # -- system / identity -------------------------------------------------
    @tool()
    def whoami() -> Any:
        """Return the LAVA user your token authenticates as."""
        return client().whoami()

    @tool()
    def version() -> Any:
        """Return the version of the connected LAVA server."""
        return client().version()

    @tool()
    def list_remote_artifact_tokens() -> Any:
        """List the NAMES of your LAVA remote artifact tokens (secret values hidden).

        LAVA stores per-user named tokens that it substitutes into a deploy/test
        action's header (by matching the header value to a token NAME you own) when it
        downloads an artifact — so an authenticated download never carries the secret in
        the job. Use this to discover which token names your user already has, then
        reference one by name in a download/deploy `headers:` value (or in
        open_board_session(downloads=...)). The token VALUES are secret and are never
        returned — only their names (and any non-secret metadata).
        """
        return {"tokens": _token_names_only(client().list_remote_artifact_tokens())}

    # Offer read_lava_docs when the deployment declares its LAVA source. The mirror
    # clones the repo in the background at the deployed ref; the tool only serves once
    # that clone succeeds (the mirror returns a "not ready yet" error until then), so
    # the MCP server can start before LAVA and pick the docs up on a later poll.
    if config.lava_source_repo or config.lava_docs_fallback_url:

        def _mirror_version() -> str:
            """The LAVA version the source mirror should follow, or empty if unknown."""
            # server-side (no request context in the poller thread): use the pinned
            # instance. Empty when the API is unreachable -> mirror stays not-ready.
            try:
                reply = client_from(config, None).version()
                if isinstance(reply, dict):
                    return reply.get("version", "")
                return str(reply or "")
            except LavaError:
                return ""

        _source_mirror: LavaSourceMirror | RemoteLavaDocs
        if config.lava_source_repo:
            _source_mirror = LavaSourceMirror(
                repo=config.lava_source_repo,
                explicit_ref=config.lava_source_ref,
                clone_dir=config.lava_source_dir or None,
                version_fn=_mirror_version,
                ref_from_version=_ref_from_version,
                poll_interval=config.lava_source_poll_interval,
            )
        else:
            _source_mirror = RemoteLavaDocs(
                project_url=config.lava_docs_fallback_url,
                version_fn=lambda: config.lava_source_ref or _mirror_version(),
                ref_from_version=_ref_from_version,
            )
        _source_mirror.ensure_started()
        mcp._lava_source_mirror = _source_mirror  # type: ignore[attr-defined]

        @tool()
        def read_lava_docs(
            path: str = "doc/content/technical-references/architecture.md",
        ) -> Any:
            """Read LAVA documentation (Markdown) or source from the deployed version.

            The server keeps a local mirror of the deployed LAVA's git repo
            (LAVA_SOURCE_REPO) checked out at the deployed ref — LAVA_SOURCE_REF, or the
            ref derived from the LAVA API version (a release tag upstream, the exact
            commit for a git-describe build) — refreshed periodically. Reads come from
            that checkout, so they match the running code exactly. If the mirror is not
            ready yet (server just started, or the LAVA API is unreachable so the version
            is unknown) this returns an error and serves nothing — retry shortly.

            `path` is repo-relative. LAVA's docs are Markdown under `doc/content/`; the
            technical reference is the directory `doc/content/technical-references/`.
            Pass a directory path ending in '/' to LIST the files under it (recursively)
            — e.g. read_lava_docs('doc/content/technical-references/') to enumerate the
            section — then read only the pages you need. The section is large (a page per
            boot method, deploy method and service); read SELECTIVELY (the method(s) your
            job uses), not the whole tree. You can also read any source file. Returns
            {path, ref, text} for a file, {dir, ref, files} for a directory, or {error}.
            """
            if path.rstrip().endswith("/"):
                return _source_mirror.list(path)
            return _source_mirror.read(path)

    # -- inventory ---------------------------------------------------------
    @tool()
    def list_devices(
        device_type: str | None = None,
        health: str | None = None,
        state: str | None = None,
        limit: int = 50,
    ) -> Any:
        """List devices, optionally filtered by device_type, health or state.

        Returns {count, results}. health is e.g. Good/Bad/Maintenance/Unknown;
        state is Idle/Reserved/Running.
        """
        return client().list_devices(
            limit=limit, device_type=device_type, health=health, state=state
        )

    @tool()
    def get_device(hostname: str) -> Any:
        """Get the full record for one device by hostname."""
        return client().get_device(hostname)

    @tool()
    def get_device_dictionary(hostname: str) -> str:
        """Get a device's rendered configuration dictionary (Jinja2/YAML text)."""
        return client().get_device_dictionary(hostname)

    @tool()
    def get_qdl_info(hostname: str) -> Any:
        """Summarise a device's QDL/flash capability (qdl/fastboot deploy + boot params).

        Useful before flashing a vendor board: reports whether the device supports
        qdl, the qdl deploy/boot method parameters, and all available deploy/boot
        methods, derived from the device's rendered configuration.
        """
        return client().get_qdl_info(hostname)

    @tool()
    def list_device_types(limit: int = 100) -> Any:
        """List the device types known to this LAVA instance."""
        return client().list_device_types(limit=limit)

    @tool()
    def list_workers() -> Any:
        """List the dispatcher workers and their health/state."""
        return client().list_workers()

    # -- jobs --------------------------------------------------------------
    @tool()
    def list_jobs(
        state: str | None = None,
        health: str | None = None,
        submitter: str | None = None,
        device_type: str | None = None,
        metadata: dict | None = None,
        limit: int = 25,
        device: str | None = None,
        health_check: bool | None = None,
    ) -> Any:
        """List test jobs, newest first, with optional filters.

        state is e.g. Submitted/Scheduling/Scheduled/Running/Canceling/Finished;
        health is Unknown/Complete/Incomplete/Canceled. device is the hostname of
        the board a job ran on; health_check=true lists only health checks, false
        leaves them out.

        metadata filters on the job's metadata dict (what submitters record about a
        build/source — see get_job): pass {key: value}, each becomes a LAVA
        `metadata__<key>` query. The key may be nested and/or carry a Django lookup with
        `__`, e.g. {"build.id"...} -> use "__": {"build__id": "1234"},
        {"branch__startswith": "release/"}, {"source__icontains": "linux"}. Default
        lookup is exact. This is the way to FIND jobs by what they built/tested (e.g. a
        boot template for a specific branch or build) rather than scanning definitions.

        submitter is a LAVA username, e.g. the user whoami returns.
        """
        return client().list_jobs(
            limit=limit,
            state=state,
            health=health,
            # LAVA's submitter filter is a related filter on User, so a bare
            # value is matched against the user id; match the name instead.
            submitter__username=submitter,
            requested_device_type=device_type,
            actual_device=device,
            health_check=None if health_check is None else str(health_check).lower(),
            **_metadata_filters(metadata),
        )

    @tool()
    def get_job(job_id: int) -> Any:
        """Get the full record for one job: state, health, assigned device, times, and
        its `metadata` — a free-form dict submitters use to record build/source context
        (image build id, git ref, artifact URLs, CI links). Read the metadata when
        studying a job (e.g. choosing a template or debugging) — it often explains what
        the job actually built/tested better than the definition alone."""
        return client().get_job(job_id)

    @tool()
    def get_job_definition(job_id: int) -> str:
        """Get the original submitted YAML job definition for a job."""
        return client().get_job_definition(job_id)

    @tool()
    def find_boot_template(
        artifact_url: str,
        device_type: str | None = None,
        limit: int = 25,
        top: int = 3,
    ) -> Any:
        """Find the best previous job to use as a deploy+boot template for an image.

        Searches this LAVA instance's recent successful (Complete) jobs, extracts each
        job's deploy URL(s), and ranks them by similarity to ``artifact_url`` (same
        artifact filename dominates, then shared path segments, then same host).
        Returns the top matches with their full job ``definition`` so you can adapt it
        directly: swap in your artifact_url, KEEP that job's artifact authentication
        (Authorization headers/credentials), and add the console proxy. Pass
        ``device_type`` to narrow the search. Only ``limit`` recent jobs are scanned
        (reported as ``jobs_scanned``).
        """
        cl = client()
        filters: dict[str, Any] = {"health": "Complete", "ordering": "-id"}
        if device_type:
            filters["requested_device_type"] = device_type
        page = cl.list_jobs(limit=limit, **filters)
        scored: list[dict[str, Any]] = []
        scanned = 0
        for row in page.get("results", []) or []:
            jid = row.get("id")
            if jid is None:
                continue
            try:
                job = cl.get_job(jid)
            except Exception:  # noqa: BLE001 - skip an unreadable job
                continue
            scanned += 1
            defn = job.get("original_definition") or job.get("definition") or ""
            urls = deploy_urls_from_definition(defn)
            if not urls:
                continue
            best_url = max(urls, key=lambda u: url_match_score(artifact_url, u))
            best = url_match_score(artifact_url, best_url)
            if best <= 0:
                continue
            scored.append(
                {
                    "job_id": jid,
                    "device_type": job.get("requested_device_type"),
                    "deploy_url": best_url,
                    "score": best,
                    "definition": defn,
                }
            )
        scored.sort(key=lambda m: m["score"], reverse=True)
        return {
            "artifact_url": artifact_url,
            "jobs_scanned": scanned,
            "matches": scored[:top],
            "note": (
                "Use the top match's `definition` as your deploy+boot base: swap in "
                "artifact_url, KEEP its Authorization/artifact auth, then add the "
                "console proxy (see open_console_session). If matches is empty or "
                "scores are low, raise limit or drop device_type."
            ),
        }

    @tool()
    def get_job_logs(
        job_id: int,
        start: int | None = None,
        end: int | None = None,
        tail: int | None = None,
    ) -> str:
        """Get a job's logs (YAML). Optionally limit to the [start, end) line range,
        or pass ``tail`` for just the last N lines (start/end are then ignored)."""
        if tail is not None:
            return client().get_job_tail(job_id, tail)
        return client().get_job_logs(job_id, start=start, end=end)

    @tool()
    def get_job_log_count(job_id: int) -> Any:
        """How many lines a job's log has so far (use with get_job_logs start/end)."""
        return {"lines": client().get_job_log_count(job_id)}

    @tool()
    def get_job_configuration(job_id: int) -> Any:
        """Get the configuration a started job ran with, as YAML strings: the job
        definition, the rendered device dictionary, and the dispatcher, env and
        env_dut files (None when the job did not use one). Errors until the job
        starts. The device and env files can carry lab credentials: read what you
        need, and do not paste them anywhere else."""
        return client().get_job_configuration(job_id)

    @tool()
    def get_job_results(job_id: int, limit: int = 200) -> Any:
        """Get a job's test-case results (pass/fail per case)."""
        return client().get_job_results(job_id, limit=limit)

    @tool()
    def find_job_errors(job_id: int, limit: int = 50) -> Any:
        """Find where a job went wrong: its failure comment, the error and
        exception entries in its log (with line numbers, for get_job_logs
        start/end), and its failed test cases grouped by suite. Start here when
        a job is Incomplete or has failures."""
        return client().find_job_errors(job_id, limit=limit)

    @tool()
    def get_job_stats(
        hours: float = 24,
        device_type: str | None = None,
        device: str | None = None,
        submitter: str | None = None,
        health_check: bool | None = None,
        include_sessions: bool = False,
    ) -> Any:
        """Job counts, optionally for one device type, device or submitter, or
        only health checks: queued and running now, and how jobs that finished in
        the last ``hours`` ended (Complete/Incomplete/Canceled, with the complete
        rate). Board-session jobs end however the session was closed, so they are
        left out of the finished counts and the rate unless include_sessions is
        true; sessions_finished counts them separately."""
        return client().job_stats(
            hours=hours,
            device_type=device_type,
            device=device,
            submitter=submitter,
            health_check=health_check,
            include_sessions=include_sessions,
        )

    @tool()
    def list_tags(limit: int = 200) -> Any:
        """List device tags (id, name, description). Devices and jobs refer to
        tags by id; a job's `tags:` list uses the names."""
        return client().list_tags(limit=limit)

    # -- dashboards (v0.2 devicetypes/summary/, or built from listings) --
    @tool()
    def get_queue() -> Any:
        """Get the queue of submitted jobs waiting for a device."""
        return client().dashboard_queue()

    @tool()
    def get_running() -> Any:
        """Get per-device-type running/reserved counts."""
        return client().dashboard_running()

    @tool()
    def get_lab_health() -> Any:
        """Get per-device health across the lab."""
        return client().dashboard_lab_health()

    # -- validate (no mutation, always available) --------------------------
    @tool()
    def validate_job(definition: str) -> Any:
        """Validate a YAML job definition without submitting it."""
        return client().validate_job(definition)

    # -- resources (read-only data the client can fetch by URI) ------------
    @mcp.resource("lava://devices")
    def devices_resource() -> Any:
        """The current device inventory."""
        return client().list_devices(limit=500)

    @mcp.resource("lava://job/{job_id}/definition")
    def job_definition_resource(job_id: str) -> str:
        """The submitted YAML definition for a job."""
        return client().get_job_definition(job_id)

    @mcp.resource("lava://job/{job_id}/log")
    def job_log_resource(job_id: str) -> str:
        """The logs for a job (YAML)."""
        return client().get_job_logs(job_id)

    if not config.read_only:

        @tool()
        def submit_job(definition: str) -> Any:
            """Submit a YAML job definition. Returns the new job id(s).

            STRONGLY SUGGESTED before submitting a job that deploys: for each
            `deploy: to:` method it uses, read that method's LAVA technical reference —
            or, if the docs don't cover it, check the deployed LAVA source
            (LAVA_SOURCE_REPO/REF, when the deployment declares it). If neither is
            available, go ahead. This is not enforced, but a board's time is scarce and
            deploy parameters differ per method, so confirm rather than guess.

            To run on one specific board, add a top-level `device: <hostname>`
            (single-node jobs; the board must be of the job's `device_type`).
            `worker: <hostname>` limits it to the boards on one worker. Don't use
            `tags:` for this: tags pick boards by capability, not by name.
            """
            return client().submit_job(definition)

        @tool()
        def cancel_job(job_id: int) -> Any:
            """Request cancellation of a running or queued job."""
            return client().cancel_job(job_id)

        @tool()
        def resubmit_job(job_id: int) -> Any:
            """Resubmit a finished job with the same definition."""
            return client().resubmit_job(job_id)

    # -- interactive board sessions (hosted gateway mode) ------------------
    # -- admin writes (off unless LAVA_MCP_ADMIN_TOOLS) ---------------------
    if config.admin_tools and not config.read_only:

        @tool()
        def get_admin_file(kind: str, name: str) -> Any:
            """Read an admin-editable LAVA file, with the sha256 that
            set_admin_file needs to change it. ``kind`` is one of
            device_dictionary (name = device hostname), device_type_template and
            device_type_health_check (name = device type), worker_dispatcher_config
            and worker_env (name = worker hostname). A file that doesn't exist yet
            has text null and sha256 "absent". Worker files can hold lab
            credentials: do not paste them anywhere else."""
            text = client().get_admin_file(kind, name)
            return {"kind": kind, "name": name, "sha256": _sha256(text), "text": text}

        @tool()
        def set_admin_file(
            kind: str, name: str, content: str, expected_sha256: str
        ) -> Any:
            """Replace an admin-editable LAVA file (kinds as for get_admin_file).
            ``expected_sha256`` must be the sha256 get_admin_file returned for the
            current file ("absent" to create one): if the file changed since, nothing
            is written and the current sha256 is returned, so re-read and merge
            instead of overwriting someone else's edit."""
            lava = client()
            current = _sha256(lava.get_admin_file(kind, name))
            if current != expected_sha256:
                raise ValueError(
                    f"{kind} {name!r} changed since it was read (sha256 now "
                    f"{current}); nothing written. Re-read it with get_admin_file."
                )
            result = lava.set_admin_file(kind, name, content)
            return {
                "kind": kind,
                "name": name,
                "previous_sha256": current,
                "sha256": _sha256(content),
                "lava": result,
            }

        @tool()
        def set_device_health(hostname: str, health: str, reason: str) -> Any:
            """Set a device's health (Good, Unknown, Looping, Bad, Maintenance or
            Retired), recording ``reason``. Maintenance takes a board out of
            scheduling; Unknown or Good returns it."""
            return client().set_device_health(hostname, health, reason)

        @tool()
        def set_worker_health(hostname: str, health: str, reason: str) -> Any:
            """Set a worker's health (Active, Maintenance or Retired), recording
            ``reason``. Maintenance stops scheduling onto all its devices."""
            return client().set_worker_health(hostname, health, reason)

    if gateway is not None and not config.read_only:

        @tool()
        async def open_board_session(
            device_type: str,
            tags: list[str] | None = None,
            image: str | None = None,
            wait_seconds: int = 120,
            timeout_minutes: int = 60,
            console: bool = False,
            downloads: list[dict] | None = None,
            private: bool = True,
            device: str | None = None,
        ) -> Any:
            """Open a shell in a container running *next to* the board (not on it).

            Way 1 of 2 (see also open_console_session for the board's own serial
            console). Submits a LAVA job (as your LAVA user) that runs a
            device-attached container on the worker, with the board's USB/serial
            exposed — for flashing, fastboot/adb, qdl and bring-up. The container
            dials back to this gateway over SSH; waits up to wait_seconds for it to
            connect, then the session is usable via run_in_session / attach_shell.
            Only devices tagged for remote access can host one.

            Set console=true to ALSO get the board's serial console alongside the
            session (for bring-up: flash over USB while watching the UART). The console
            does NOT come from inside this container — your session container can't reach
            the lab's ser2net endpoint. As for ANY job that wants the serial console
            bridged out (e.g. open_console_session's deploy+boot job), the same
            ser2net-proxy Test Services container runs beside the job on the dispatcher
            network and relays the board's UART out over the gateway; that is why console
            access needs a device that allows Test Services (check_serial_console_support).
            For console=true the server adds and wires that proxy for you automatically.
            The result includes a console_session_id — call
            attach_console(console_session_id) for the live console. Closing the board
            session closes the console too. Only ser2net (telnet) consoles are proxyable;
            for any other lab console tooling the console_note says it is unavailable.

            Pass `downloads` to pre-stage artifacts inside the session container: a list
            of {"url", "headers"?} items. LAVA downloads each first (applying the header
            — including substituting a remote-artifact token NAME for your secret, which
            the container itself cannot do) and mounts them read-only at /lava-downloads
            in the container. This is THE way to get a token-guarded artifact (e.g. one
            from create_artifact_upload — pass its deploy_block url + headers) into a
            board session; the container can't fetch it directly. Files land under
            /lava-downloads by filename (the result lists the expected paths).

            `private` (default True) submits the job with `visibility: personal`. The
            job embeds this session's SSH private key in its text, which other LAVA users
            could read in a public job, so keeping it personal is STRONGLY recommended.
            It is not forced: pass private=False only if you deliberately want the job at
            the instance's default visibility and accept that the key is then exposed.

            Pass `device` (a board hostname of `device_type`) to open the session on
            that one board instead of any free board of the type. It must be in Good
            or Unknown health and tagged for remote access; the job then waits for
            that board only.
            """
            user = require_user(config.http_allow_users)
            if not config.gateway_ws_url:
                return {"error": _WS_NOT_CONFIGURED}
            if device:
                _require_session_device(
                    client(), device_type, device, config.remote_access_tag
                )
            else:
                _require_remote_access_device(
                    client(), device_type, config.remote_access_tag
                )
            if console:
                await asyncio.to_thread(
                    _require_proxyable_console,
                    client(),
                    device_type,
                    device,
                    config.remote_access_tag,
                )
            await asyncio.to_thread(gateway.ensure_started)
            console_session = None
            if console:
                if device:
                    _require_test_services_device(client(), device)
                else:
                    _require_test_services_device_type(
                        client(), device_type, config.remote_access_tag
                    )
                console_session = gateway.manager.create(
                    device_type=device_type, kind="console", owner=user
                )
            session = gateway.manager.create(device_type=device_type, owner=user)
            if console_session is not None:
                session.console_session_id = console_session.session_id
            # Default to personal (strongly recommended — the per-session SSH key is in
            # the job text), but honour an explicit private=False opt-out.
            job_yaml = build_interactive_job(
                config,
                session,
                device_type=device_type,
                tags=tags,
                image=image,
                timeout_minutes=timeout_minutes,
                console_session=console_session,
                downloads=downloads,
                private=private,
                device=device,
            )
            result = client().submit_job(job_yaml)
            job_ids = result.get("job_ids") if isinstance(result, dict) else None
            session.job_id = job_ids[0] if job_ids else None
            if console_session is not None:
                console_session.job_id = session.job_id
                gateway.manager.save(console_session)
            gateway.manager.save(session)
            connected = await gateway.wait_connected(
                session.session_id, timeout=wait_seconds
            )
            view = session.public_view()
            view["connected"] = connected
            view["visibility"] = "personal" if private else "default"
            if not private:
                view["visibility_warning"] = (
                    "Submitted at the instance default visibility (private=False). This "
                    "job's text contains the session SSH private key — other LAVA users "
                    "may be able to read it. Re-open with private=True (the default) to "
                    "keep it personal."
                )
            if console_session is not None:
                view["console_session_id"] = console_session.session_id
                view["console_note"] = await _wire_console(
                    client(), gateway, session, console_session, connected, wait_seconds
                )
            if downloads:
                view["downloads_path"] = "/lava-downloads"
                view["downloads"] = [
                    {
                        "url": d["url"],
                        "expected_path": f"/lava-downloads/{download_label(d['url'])}",
                    }
                    for d in downloads
                    if isinstance(d, dict) and d.get("url")
                ]
                view["downloads_note"] = (
                    "LAVA fetches these before the container starts (applying your "
                    "headers/token) and mounts them at /lava-downloads. `ls "
                    "/lava-downloads` to confirm exact filenames."
                )
            return view

        @tool()
        async def run_in_session(
            session_id: str, command: str, timeout: int = 120
        ) -> Any:
            """Run a shell command in the board session's container (next to the
            board), returning output. The command runs in the device-attached
            container, not on the board itself."""
            user = require_user(config.http_allow_users)
            session = gateway.manager.get(session_id)
            if session is None:
                return {"error": f"unknown session {session_id}"}
            _require_owner(session, user)
            if session.kind != "container":
                return {"error": f"session {session_id} is not a container session"}
            await asyncio.to_thread(gateway.ensure_started)
            return await gateway.run(session_id, command, timeout=timeout)

        @tool()
        async def run_device_command(session_id: str, name: str) -> Any:
            """Run a LAVA device command on the worker for a board session.

            Lets you drive the DUT's power/recovery from outside the board — e.g.
            power-cycle it into EDL for flashing — without shelling in. ``name`` is a
            device command: power_on, power_off, hard_reset, recovery_mode,
            recovery_exit, pre_power_command, pre_os_command, or one of the device's
            user_commands (e.g. USB-port toggles). Runs `lava-device-command` in the
            container, which relays the request to the dispatcher (the session's job is
            submitted with device_commands enabled). Returns the command's exit status
            (ok = ran successfully). Requires a LAVA instance with DEVICECMD support.
            """
            user = require_user(config.http_allow_users)
            session = gateway.manager.get(session_id)
            if session is None:
                return {"error": f"unknown session {session_id}"}
            _require_owner(session, user)
            if session.kind != "container":
                return {"error": f"session {session_id} is not a container session"}
            if not name or any(c.isspace() for c in name) or ">" in name:
                return {"error": "invalid device command name (no whitespace or '>')"}
            await asyncio.to_thread(gateway.ensure_started)
            # give the relay's own ack wait (~90s) room to return before gateway.run
            res = await gateway.run(
                session_id, f"lava-device-command {name}", timeout=150
            )
            rc = res.get("exit_status")
            return {
                "name": name,
                "exit_status": rc,
                "ok": rc == 0,
                "stdout": res.get("stdout"),
                "stderr": res.get("stderr"),
            }

        @tool()
        async def close_board_session(
            session_id: str, result: str = "complete", reason: str = ""
        ) -> Any:
            """Close a board session and end its LAVA job (releases the board).

            The job ends with ``result``: "complete" (the default) lets it finish
            normally, "incomplete" fails it with ``reason`` as its failure comment.
            The session's container ends the job itself; only if that doesn't happen
            within a few minutes is the job cancelled. The reply gives ``ended_by``
            ("session" or "cancel") and the job's final state and health. This can
            take up to a few minutes while the board is powered off.
            """
            user = require_user(config.http_allow_users)
            result, reason = _session_end_request(result, reason)
            session = gateway.manager.get(session_id)
            if session is None:
                return {"closed": False, "reason": "unknown session"}
            _require_owner(session, user)
            await asyncio.to_thread(gateway.ensure_started)
            command = f"lava-session-end {result}"
            if result == "incomplete":
                command += " " + shlex.quote(reason)

            async def ask_to_end() -> bool:
                """Run lava-session-end in the container; True if it answered ok."""
                if session.status != "connected":
                    return False
                try:
                    out = await gateway.run(session_id, command, timeout=60)
                except GatewayError:
                    # the tunnel can drop as the job ends, before the reply arrives
                    return True
                return out.get("exit_status") in (0, None)

            # if ending the job fails the session must stay so the close can be
            # retried, otherwise the job holds the board until its timeout
            ending: dict[str, Any] = {}
            if session.job_id:
                try:
                    ending = await _end_session_job(
                        client(), session.job_id, ask_to_end
                    )
                except LavaError as exc:
                    return {
                        "closed": False,
                        "job_id": session.job_id,
                        "reason": f"cancelling the job failed, session kept: {exc}",
                    }
            gateway.manager.remove(session_id)
            session.revoke_human_keys()
            # a paired console session shares the same job; drop it too so it doesn't
            # linger (the job cancel above tears its proxy down)
            if session.console_session_id:
                console = gateway.manager.remove(session.console_session_id)
                if console is not None:
                    console.revoke_human_keys()
                    console.status = "closed"
            session.status = "closed"
            return {
                "closed": True,
                "job_id": session.job_id,
                **ending,
                "console_session_closed": session.console_session_id,
            }

        def _prune_finished_sessions(user: str) -> None:
            """Drop the caller's sessions whose LAVA job has finished.

            A job can end without close_* (timeout, cancelled in LAVA, crash), which
            would otherwise leave its session listed, and saved, until the age limit.
            Board and console sessions are checked alike; a job that can't be read
            is left alone.
            """
            cl = client()
            states: dict[int, Any] = {}
            for s in gateway.manager.list():
                if s.owner not in (None, user) or not s.job_id:
                    continue
                if s.job_id not in states:
                    try:
                        states[s.job_id] = (cl.get_job(s.job_id) or {}).get("state")
                    except LavaError:
                        states[s.job_id] = None
                if states[s.job_id] in _TERMINAL_JOB_STATES:
                    gateway.manager.remove(s.session_id)
                    s.revoke_human_keys()
                    s.status = "closed"
                    logger.info(
                        "gateway: dropped %s, its job %s has finished",
                        s.session_id,
                        s.job_id,
                    )

        @tool()
        async def list_board_sessions() -> Any:
            """List the interactive board sessions you own."""
            user = require_user(config.http_allow_users)
            await asyncio.to_thread(gateway.ensure_started)
            await asyncio.to_thread(_prune_finished_sessions, user)
            return [
                s.public_view()
                for s in gateway.manager.list()
                if s.owner in (None, user)
            ]

        @tool()
        async def attach_shell(session_id: str) -> Any:
            """Get an ssh command for an interactive shell in the board's container.

            The interactive form of a board session (Way 1): a shell in the container
            running *next to* the board, not on the board itself (use attach_console
            for the board's serial console). Mints a short-lived key, authorises it
            both at the gateway and inside the container, and returns an ``ssh``
            command that jumps through the gateway into the container's shell. The
            container's own key is never disclosed; the gateway itself offers no shell.
            """
            user = require_user(config.ssh_allow_users)
            if not config.gateway_ws_url:
                return {"error": _WS_NOT_CONFIGURED}
            await asyncio.to_thread(gateway.ensure_started)
            session = gateway.manager.get(session_id)
            if session is None:
                return {"error": f"unknown session {session_id}"}
            _require_owner(session, user)
            if session.kind != "container":
                return {
                    "error": f"session {session_id} is not a container session; "
                    "use attach_console for console sessions"
                }
            if session.status != "connected":
                return {"error": f"session {session_id} is not connected yet"}
            info = gateway.attach_human(session_id)
            # authorise the human key inside the board container so it can log in over
            # the tunnel (the container is ephemeral — destroyed when the job ends).
            pub = info["public_key"].replace("'", "")
            push = await gateway.run(
                session_id,
                "mkdir -p /root/.ssh && chmod 700 /root/.ssh && "
                f"printf '%s\\n' '{pub}' >> /root/.ssh/authorized_keys",
            )
            if push.get("exit_status") not in (0, None):
                return {"error": "failed to authorise key in container", "detail": push}
            key_file = f"lava-shell-{session_id}.key"
            conf_file = f"lava-shell-{session_id}.conf"
            config_text = build_shell_ssh_config(
                session_id,
                key_file,
                info["gateway_ws_url"],
                info["reverse_port"],
                session.container_user,
            )
            # the script fetches its key from a one-time URL when it runs, so the
            # key itself is never in this result; raw-ssh users get their own URL
            script_key_url = connect_file_url(
                info["gateway_ws_url"],
                connect_tickets.issue(info["private_key"], key_file),
            )
            connect_script = build_connect_script(
                kind="shell",
                ws_url=info["gateway_ws_url"],
                key_url=script_key_url,
                session_id=session_id,
                reverse_port=info["reverse_port"],
                container_user=session.container_user,
            )
            script_file = f"lava-connect-{session_id}.py"
            script_url = connect_file_url(
                info["gateway_ws_url"],
                connect_tickets.issue(connect_script, script_file),
            )
            key_url = connect_file_url(
                info["gateway_ws_url"],
                connect_tickets.issue(info["private_key"], key_file),
            )
            return {
                "session_id": session_id,
                "expires_in": info["expires_in"],
                "connect_script": connect_script,
                "connect_script_filename": script_file,
                "fetch_command": fetch_command(script_url, script_file),
                "connect_command": f"python3 {script_file}",
                "note": (
                    "TWO WAYS to connect — pick one. The ssh key is never in this "
                    "result: it is fetched from a one-time URL that expires in "
                    f"{int(connect_tickets.ttl) // 60} minutes. Call attach_shell "
                    "again for a fresh one.\n"
                    "(A) ONE-STEP SCRIPT (easiest): save connect_script to "
                    "connect_script_filename (or run fetch_command), then run "
                    "connect_command. Its first run downloads the key to "
                    "<file>.key (owner-only) and opens the board shell; later runs "
                    "reuse it. Do not print the .key file; delete both when done.\n"
                    "(B) your own ssh: run key_fetch_command, fetch lava-ws-proxy from "
                    "ws_proxy.url (a drop-in for `websocat -b <wss-url>`), save "
                    "ssh_config and run ssh_command.\n"
                    "BOTH need python3, the websockets package (apt install "
                    "python3-websockets, or pip install websockets), curl and ssh. "
                    "Your source IP must be inside LAVA_MCP_GATEWAY_ALLOW_IPS if set."
                ),
                "key_fetch_command": fetch_command(key_url, key_file),
                "ssh_config": config_text,
                "ssh_command": f"ssh -F {conf_file} board-{session_id}",
                "ws_proxy": ws_proxy_hint(info["gateway_ws_url"]),
            }

        # -- serial console (Mode 2: ser2net proxy via LAVA Test Services) ----
        @tool()
        def check_serial_console_support(hostname: str) -> Any:
            """Check whether a device's serial console can be proxied.

            Two things are needed, and ``ok`` is true only with both. The proxy runs
            as a LAVA Test Services container, which LAVA only allows on devices whose
            dictionary sets ``allow_test_services: true``. The dictionary must also
            reach the console in a way the proxy supports (``console_proxyable``);
            emulated devices such as QEMU have no console to proxy. ``message`` says
            what is missing.
            """
            require_user(config.http_allow_users)
            allowed = client().allows_test_services(hostname)
            proxyable = _has_proxyable_console(client(), hostname)
            problems = []
            if not allowed:
                problems.append(
                    f"{hostname} does not set allow_test_services; a lab admin "
                    "must enable it before the serial-console proxy can run."
                )
            if not proxyable:
                problems.append(
                    _unproxyable_console_note(
                        {
                            "hostname": hostname,
                            "command": client().console_connection_command(hostname),
                        }
                    )
                )
            return {
                "hostname": hostname,
                "allow_test_services": allowed,
                "console_proxyable": proxyable,
                "ok": not problems,
                "message": " ".join(problems) or "ready",
            }

        @tool()
        async def open_console_session(
            device_type: str | None = None, downloads: list[dict] | None = None
        ) -> Any:
            """Reserve access to the board's own serial console (UART), for a LAVA job.

            Way 2 of 2 (see also open_board_session for a shell in a container beside
            the board). This reaches the board's actual console — boot/kernel logs, the
            login prompt, a shell on the booted board — and works with no DUT
            networking. Unlike a board session, this path relies on a LAVA job that
            DEPLOYS and BOOTS an image; this call only reserves the console bridge.

            You supply the deploy+boot job — build it as in the standard workflow: the
            easiest path is to adapt a previous successful job whose deploy `url`
            matches the artifacts you want (find_boot_template(artifact_url,
            device_type), or list_jobs + get_job_definition), keeping its deploy+boot
            actions and artifact auth (Authorization/token headers) and swapping in your
            URL. You may craft the job yourself instead, but first study recent jobs on
            the device_type (and, if the server offers read_lava_docs, the deploy/boot
            action reference). Then add the console proxy on top.

            You do NOT need to find an example in any repo: this call returns, in
            ``add_to_job``, the exact ``services`` test action to paste in and the full
            list of ``environment:`` values to set. The environment carries the
            session's gateway key, so submit the job with ``visibility: personal``.
            Once the job boots and the proxy
            connects, call ``attach_console(session_id)``. Requires the device dict to
            allow Test Services (check_serial_console_support).

            Pass `device_type` to be told now, not after the job has started, if none
            of its boards has a serial console to proxy (QEMU devices have none).

            Pass `downloads` ({"url","headers"?} items) to also get a ready
            `deploy: to: downloads` action in add_to_job — the same way a board session
            pre-stages token-guarded artifacts, so LAVA (not you) fetches them with the
            header/token. In this deploy+boot flow, prefer flashing an artifact via your
            deploy action or fetching it on the booted board over its network; a
            downloads action only surfaces files (at /lava-downloads) to a docker test
            action that shares its namespace.
            """
            user = require_user(config.http_allow_users)
            if not config.gateway_ws_url:
                return {"error": _WS_NOT_CONFIGURED}
            if device_type:
                await asyncio.to_thread(
                    _require_proxyable_console, client(), device_type
                )
            await asyncio.to_thread(gateway.ensure_started)
            session = gateway.manager.create(
                device_type=device_type, kind="console", owner=user
            )
            advertise_host = config.gateway_advertise_host or config.host
            # a compose .env cannot hold the multi-line PEM, so base64 it (single line);
            # the proxy's connect script decodes it.
            key_b64 = base64.b64encode(session.private_key.encode()).decode()
            job_environment = {
                # GATEWAY_HOST is the ssh user@host label; the console dial-out
                # tunnels over GATEWAY_WS_URL (wss://, 443) via lava-ws-proxy.
                "GATEWAY_HOST": advertise_host,
                "GATEWAY_WS_URL": config.gateway_ws_url,
                "SESSION_ID": session.session_id,
                "REVERSE_PORT": str(session.reverse_port),
                "SESSION_PRIVATE_KEY_B64": key_b64,
            }
            # pin the proxy image to this server's build, as board sessions do
            proxy_tag = config.interactive_tag or config.interactive_ref
            if proxy_tag:
                job_environment["SER2NET_PROXY_TAG"] = proxy_tag
            add_to_job: dict[str, Any] = {
                "note": (
                    "Everything to add to your deploy+boot LAVA job — no repo "
                    "lookup or example needed. Two actions + the environment."
                ),
                "step_1_services_action": build_console_services_action(
                    config.interactive_repo, revision=config.interactive_ref
                ),
                "step_1_note": (
                    "Add this as the FIRST action (before deploy/boot) so the proxy "
                    "watches the console from the start of the job."
                ),
                "step_2_environment": (
                    "Put job_environment (above) into the job's top-level "
                    "`environment:`, plus: "
                    "SER2NET_NETWORK (docker network ser2net is on, usually "
                    "'lava-dispatcher_default'); "
                    "CONSOLE_READY_SENTINEL (must match the echo in step 3, e.g. "
                    "LAVA_MCP_CONSOLE_WRITABLE). "
                    "Do NOT set SER2NET_HOST/SER2NET_PORT: the console port is "
                    "per-board and unknown until LAVA schedules the job, so the "
                    "server discovers the assigned board's endpoint and pushes it "
                    "to the proxy for you (see step 'then')."
                ),
                "step_2_visibility": "personal",
                "step_2_visibility_note": (
                    "Set top-level `visibility: personal` on the job. "
                    "SESSION_PRIVATE_KEY_B64 is this session's gateway key, and "
                    "anyone who can read the job definition could use it to "
                    "take the session's tunnel before the proxy does."
                ),
                "step_3_console_ready_action": build_console_ready_action(),
                "step_3_note": (
                    "Add this as the LAST action (after deploy+boot reaches a "
                    "shell). It echoes CONSOLE_READY_SENTINEL to unlock the "
                    "read-only console, then hands you an interactive shell that "
                    "holds the job open. Set its `timeout.minutes` to your job "
                    "length and its `namespace`/`connection-namespace` to match "
                    "your boot action. LAVA tolerates a silent console, so no "
                    "keepalive is needed; end the session by exiting the shell."
                ),
                "then": (
                    "Submit the job, then poll "
                    "check_console_ready(job_id, session_id=session_id) until it "
                    "returns ready:true (do NOT scrape logs yourself). Passing "
                    "session_id lets the server wire the console proxy to the board "
                    "LAVA assigned; if that board's console is not a proxyable "
                    "ser2net telnet the reply's console_note says so (console "
                    "unavailable — use a board session instead). Once ready, call "
                    "attach_console(session_id) for a writable console."
                ),
            }
            if downloads:
                add_to_job["step_0_downloads_action"] = yaml.safe_dump(
                    [build_downloads_action(downloads, None, timeout_minutes=10)],
                    sort_keys=False,
                )
                add_to_job["step_0_note"] = (
                    "Optional: this deploy action fetches token-guarded artifacts via "
                    "LAVA (applying your headers / substituting the token). Set its "
                    "`namespace` to match the docker test action that reads them at "
                    "/lava-downloads, and adjust `timeout`. To flash an artifact, put it "
                    "in your deploy/boot action instead."
                )
            return {
                "session_id": session.session_id,
                "reverse_port": session.reverse_port,
                "job_environment": job_environment,
                "add_to_job": add_to_job,
            }

        @tool()
        async def check_console_ready(
            job_id: int,
            sentinel: str = "LAVA_MCP_CONSOLE_WRITABLE",
            session_id: str | None = None,
        ) -> Any:
            """Has a console job reached console-ready (writable) state yet?

            Poll THIS instead of reading job logs yourself. It scans job_id's logs for
            the CONSOLE_READY_SENTINEL your deploy+boot job echoes once the board boots
            to a shell — the moment the ser2net-proxy flips the console from read-only
            to writable. Returns {ready, job_state, job_health}: when ready is true,
            attach_console gives a writable console; if job_state is Finished/Canceling
            the board never signalled, so stop polling. Pass sentinel if your job set a
            custom CONSOLE_READY_SENTINEL.

            Pass session_id (from open_console_session) so the server can wire the
            console proxy to the board LAVA actually assigned: the ser2net port is
            per-board and unknown until the job is scheduled, so the server reads the
            job's assigned device and pushes the endpoint to the proxy. If that board's
            console is not a proxyable ser2net telnet, the reply includes a
            console_note explaining the console is unavailable.
            """
            try:
                logs = client().get_job_logs(job_id)
            except LavaError:
                logs = ""  # no log yet right after submit; still wire the proxy below
            ready = console_ready_in_logs(logs, sentinel)
            job = client().get_job(job_id)
            state = job.get("state") if isinstance(job, dict) else None
            health = job.get("health") if isinstance(job, dict) else None
            result = {
                "job_id": job_id,
                "ready": ready,
                "sentinel": sentinel,
                "job_state": state,
                "job_health": health,
                "note": (
                    "console is writable — call attach_console for a live console"
                    if ready
                    else "not writable yet; poll again. Stop if job_state is "
                    "Finished/Canceling (the board never echoed the sentinel)."
                ),
            }
            if session_id:
                session = gateway.manager.get(session_id)
                if session is not None and session.kind == "console":
                    await asyncio.to_thread(gateway.ensure_started)
                    _adopt_console_job(gateway, session, job_id)
                    if ready and not session.console_writable:
                        session.console_writable = True
                        gateway.manager.save(session)
                    res = await _ensure_console_target(
                        client(), gateway, session, job_id
                    )
                    if res.get("status") == "unsupported":
                        result["console_note"] = _unproxyable_console_note(res)
                        result["console_proxyable"] = False
                    elif res.get("status") == "ok" and res.get("pushed"):
                        result["console_note"] = (
                            f"console proxy wired to {res['host']}:{res['port']}"
                        )
                        result["console_proxyable"] = True
                    elif res.get("status") == "ok":
                        result["console_note"] = (
                            f"console is {res['host']}:{res['port']}, but the proxy has "
                            "not dialled in yet; poll again to wire it"
                        )
                        result["console_proxyable"] = True
            return result

        @tool()
        async def attach_console(session_id: str, job_id: int | None = None) -> Any:
            """Get a command to attach to the board's serial console (UART).

            The interactive form of a console session (Way 2): the board's own console,
            not a container shell (use attach_shell for that). Mints a short-lived key
            authorised for this session and returns an ``ssh -W`` command that tunnels
            to the console through the gateway. The board/proxy key is never disclosed.
            The console is read-only until the job emits console-ready.

            Pass job_id for a standalone console session (open_console_session) if you
            have not already wired it via check_console_ready(session_id=...): the server
            resolves the board LAVA assigned and pushes its ser2net endpoint to the
            proxy. If that board's console is not a proxyable ser2net telnet, the reply's
            ``console_note`` says the console is unavailable (and no ssh command is
            returned).
            """
            user = require_user(config.ssh_allow_users)
            if not config.gateway_ws_url:
                return {"error": _WS_NOT_CONFIGURED}
            await asyncio.to_thread(gateway.ensure_started)
            session = gateway.manager.get(session_id)
            if session is None:
                return {"error": f"unknown session {session_id}"}
            _require_owner(session, user)
            if session.kind != "console":
                return {"error": f"session {session_id} is not a console session"}
            # ensure the proxy knows which ser2net endpoint to relay (idempotent); for a
            # board-session console this was wired at open time, so console_target is
            # already set and this just re-pushes it.
            cl = client()
            if job_id is None and session.job_id is None:
                job_id = await asyncio.to_thread(_find_session_job, cl, session_id)
            if job_id is not None:
                _adopt_console_job(gateway, session, job_id)
            res = await _ensure_console_target(cl, gateway, session, session.job_id)
            if res.get("status") == "unsupported":
                return {
                    "session_id": session_id,
                    "console_available": False,
                    "console_note": _unproxyable_console_note(res),
                }
            wired = res.get("status") == "ok" and bool(res.get("pushed"))
            info = gateway.attach_human(session_id)
            key_file = f"lava-console-{session_id}.key"
            ssh = build_console_ssh_command(
                session_id,
                key_file,
                info["gateway_ws_url"],
                info["reverse_port"],
                info["gateway_host"],
            )
            # the script fetches its key from a one-time URL when it runs, so the
            # key itself is never in this result; raw-ssh users get their own URL
            script_key_url = connect_file_url(
                info["gateway_ws_url"],
                connect_tickets.issue(info["private_key"], key_file),
            )
            connect_script = build_connect_script(
                kind="console",
                ws_url=info["gateway_ws_url"],
                key_url=script_key_url,
                session_id=session_id,
                reverse_port=info["reverse_port"],
                gateway_host=info["gateway_host"],
            )
            script_file = f"lava-console-{session_id}.py"
            script_url = connect_file_url(
                info["gateway_ws_url"],
                connect_tickets.issue(connect_script, script_file),
            )
            key_url = connect_file_url(
                info["gateway_ws_url"],
                connect_tickets.issue(info["private_key"], key_file),
            )
            note = (
                "TWO WAYS to attach — pick one. The ssh key is never in this result: "
                "it is fetched from a one-time URL that expires in "
                f"{int(connect_tickets.ttl) // 60} minutes. Call attach_console again "
                "for a fresh one.\n"
                "(A) ONE-STEP SCRIPT (easiest): save connect_script to "
                "connect_script_filename (or run fetch_command), then run "
                "connect_command. Its first run downloads the key to <file>.key "
                "(owner-only) and opens the serial console; later runs reuse it. For "
                "a raw tty wrap it: `socat -,raw,echo=0,escape=0x1d 'EXEC:python3 "
                "<file>,pty'`. Do not print the .key file; delete both when done.\n"
                "(B) your own ssh: run key_fetch_command, fetch lava-ws-proxy from "
                "ws_proxy.url (a drop-in for `websocat -b <wss-url>`), then run "
                "ssh_W_command or the raw_console wrapper.\n"
                "BOTH need python3, the websockets package (apt install "
                "python3-websockets, or pip install websockets), curl and ssh. Console "
                "is read-only until the job emits console-ready; source IP must be "
                "inside LAVA_MCP_GATEWAY_ALLOW_IPS if set."
            )
            return {
                "session_id": session_id,
                "connect_script": connect_script,
                "connect_script_filename": script_file,
                "fetch_command": fetch_command(script_url, script_file),
                "connect_command": f"python3 {script_file}",
                "note": note,
                "key_fetch_command": fetch_command(key_url, key_file),
                "ssh_W_command": ssh,
                "raw_console": f"socat -,raw,echo=0,escape=0x1d 'EXEC:{ssh},pty'",
                "ws_proxy": ws_proxy_hint(info["gateway_ws_url"]),
                "console_wired": wired,
                **(
                    {}
                    if wired
                    else {
                        "console_note": _CONSOLE_NOT_WIRED
                        if res.get("status") != "ok"
                        else _CONSOLE_PROXY_NOT_CONNECTED
                    }
                ),
            }

        @tool()
        async def close_console_session(
            session_id: str,
            result: str = "complete",
            reason: str = "",
            end_job: bool = True,
        ) -> Any:
            """Close a serial-console session, revoke its keys and end its job.

            For a console job built with open_console_session's console-ready action,
            the job is ended from the board's shell: "complete" (the default) exits
            the shell so the job finishes normally, "incomplete" fails it with
            ``reason``. If that doesn't end it within a few minutes, the job is
            cancelled. Pass end_job=false to only close the session and leave the job
            running. A console opened with a board session ends with
            close_board_session instead.
            """
            user = require_user(config.http_allow_users)
            result, reason = _session_end_request(result, reason)
            session = gateway.manager.get(session_id)
            if session is None:
                return {"closed": False, "reason": "unknown session"}
            _require_owner(session, user)
            paired = any(
                s.console_session_id == session_id for s in gateway.manager.list()
            )
            ending: dict[str, Any] = {}
            if end_job and session.job_id and not paired:
                await asyncio.to_thread(gateway.ensure_started)
                if result == "complete":
                    line = "exit\n"
                else:
                    line = f"lava-test-raise '{reason}'\n"

                async def ask_to_end() -> bool:
                    """Type the line on the board's shell, after clearing the line."""
                    return await asyncio.to_thread(
                        gateway.type_on_console, session_id, "\x03\x15" + line
                    )

                try:
                    ending = await _end_session_job(
                        client(), session.job_id, ask_to_end
                    )
                except LavaError as exc:
                    return {
                        "closed": False,
                        "job_id": session.job_id,
                        "reason": f"cancelling the job failed, session kept: {exc}",
                    }
            gateway.manager.remove(session_id)
            session.revoke_human_keys()
            session.status = "closed"
            return {
                "closed": True,
                "session_id": session_id,
                "job_id": session.job_id,
                **ending,
            }

    if artifacts is not None:

        def _flush_pending_tokens(c: LavaClient, user: str) -> None:
            """Delete this user's LAVA remote-artifact tokens whose artifact is gone.

            The background reaper cannot act as a LAVA user, so it queues removals; we
            flush the current caller's queue opportunistically on every artifact tool
            call. Best-effort — a failed delete is retried on the next call.
            """
            for name in artifacts.take_pending_token_deletions(user):
                try:
                    c.delete_remote_artifact_token(name)
                except LavaError as exc:
                    if exc.status != 404:
                        artifacts.requeue_token_deletion(user, name)

        if not config.read_only:

            @tool()
            def create_artifact_upload(
                filename: str,
                size_bytes: int,
                ttl_seconds: int | None = None,
                bind_job_id: int | None = None,
            ) -> Any:
                """Reserve a temporary upload slot for a build artifact LAVA can fetch.

                For when you have a file (kernel, rootfs, DTB, script, ...) you want a
                LAVA job to deploy/flash, or a board session / booted device to pull, but
                nowhere to host it. The bytes do NOT go through this tool — it only mints
                the slot; you then upload with the returned `put_command` (an HTTP PUT),
                which keeps multi-GB files out of the model context. Pass `size_bytes`
                (the file's real size) so the store can pre-check its per-artifact cap
                and disk floor before you start pushing. If it can't be admitted the
                result is an `error` with a `reason` and, for a disk refusal,
                `acceptable_bytes_now` — the largest upload that would fit right now, so
                you can resize or wait for space to free up.

                The artifact is fetchable at `get_url` for up to a few hours (`ttl_max`),
                guarded by a temporary bearer token returned as `token`. That same token
                is ALSO registered with LAVA as a per-user *remote artifact token* named
                `lava-mcp-artifact-<id>`: when a deploy/test action's header value is a
                token NAME you own, LAVA swaps in the secret at download time, so the
                value never appears in the stored job definition or logs. The token (and
                the artifact) are deleted on expiry, on delete_artifact, or when a bound
                job finishes.

                Three ways to consume it:
                - LAVA deploy download (the dispatcher fetches + flashes it): paste
                  `deploy_block` under the image/url in your deploy action — it uses the
                  token NAME, keeping the secret out of the job (see `example_job_snippet`
                  for exactly where it goes). The URL + token name are NOT secret, so the
                  job needs no visibility change — UNLESS the name could not be registered
                  and `deploy_block` carries the raw token inline, in which case set
                  `visibility: personal` (see `deploy_note`/`visibility_note`).
                - onto a BOOTED device that has working networking: run `fetch_command`
                  (plain curl, token inline) from a test action that executes on the DUT
                  — that lands the file on the device's own filesystem (e.g. push a test
                  binary, config, or firmware to a running board). See `on_device_note`.
                - inside a device-connected container (board session): run the same
                  `fetch_command` in the container.
                The inline-token cases expose the token to that context by necessity, so
                rely on the short TTL.

                Optionally pass `bind_job_id`: once that job finishes the artifact stops
                serving. Delete early with delete_artifact; it auto-expires regardless.
                """
                user = require_user(config.http_allow_users)
                c = client()
                _flush_pending_tokens(c, user)
                try:
                    art, token = artifacts.create(
                        filename,
                        size_bytes,
                        user,
                        ttl_seconds=ttl_seconds,
                        bind_job_id=bind_job_id,
                    )
                except ArtifactError as exc:
                    # surface the concrete figures (how much was needed vs. what could
                    # be accepted) so the agent can resize, not just a prose refusal.
                    return {"error": str(exc), "reason": exc.reason, **exc.details}
                # register the secret as a LAVA named token so the deploy block can
                # reference the NAME (LAVA substitutes the value at download time).
                token_name = f"lava-mcp-artifact-{art.artifact_id}"
                lava_token_registered = False
                try:
                    c.add_remote_artifact_token(token_name, token)
                    artifacts.set_lava_token_name(art.artifact_id, token_name)
                    lava_token_registered = True
                except LavaError as exc:
                    # LAVA's reply to a request carrying the token is not logged
                    logger.warning(
                        "artifact: LAVA token registration failed (HTTP %s)", exc.status
                    )
                url = artifacts.get_url(art)
                header_value = token_name if lava_token_registered else token
                deploy_block = f"url: {url}\nheaders:\n  Authorization: {header_value}"
                # a full deploy action showing exactly where deploy_block sits, so the
                # agent does not have to guess the nesting (indent under images.<label>).
                example_job_snippet = (
                    "- deploy:\n"
                    "    to: <your deploy method, from the template job>\n"
                    "    images:\n"
                    f"      {art.filename.split('.')[0] or 'image'}:\n"
                    f"        url: {url}\n"
                    "        headers:\n"
                    f"          Authorization: {header_value}\n"
                    "# ...keep the template's other deploy/boot params unchanged"
                )
                return {
                    "artifact_id": art.artifact_id,
                    "get_url": url,
                    "expires": art.expires,
                    "token": token,
                    "remote_artifact_token": {
                        "name": token_name if lava_token_registered else None,
                        "registered": lava_token_registered,
                        "how": (
                            "This name is a LAVA remote artifact token holding the "
                            "secret. Put the NAME as a header value in a deploy/test "
                            "url action and LAVA substitutes the real token when the "
                            "dispatcher downloads — the secret never enters the job."
                        ),
                    },
                    "put_command": (
                        f'curl -fsS -T <local-file> -H "Authorization: {token}" {url}'
                    ),
                    "fetch_command": (
                        f'curl -fsSL -H "Authorization: {token}" '
                        f"-o {art.filename} {url}"
                    ),
                    "deploy_block": deploy_block,
                    "example_job_snippet": example_job_snippet,
                    "deploy_note": (
                        "Paste deploy_block under the image/url you want LAVA to "
                        "download (see example_job_snippet for placement). It "
                        "references the token by NAME, so the secret stays out of the "
                        "job."
                        if lava_token_registered
                        else "NOTE: could not register a LAVA named token, so "
                        "deploy_block carries the raw token inline — set the job "
                        "visibility to personal to limit exposure."
                    ),
                    "on_device_note": (
                        "To land this file on a BOOTED device that has working "
                        "networking, run fetch_command from a test action that executes "
                        "on the DUT (e.g. an inline test running `curl`/`wget`). The "
                        "device must be able to reach this server over HTTPS; the file "
                        "is written to the device's own filesystem. Needs curl or wget "
                        "on the target."
                    ),
                    "visibility_note": (
                        "The artifact URL and the remote-artifact token NAME are not "
                        "secret (LAVA substitutes the name for the real token at "
                        "download), so a job referencing it by name needs NO visibility "
                        "change."
                        if lava_token_registered
                        else "A LAVA named token could not be registered, so "
                        "deploy_block carries the RAW token inline — set "
                        "`visibility: personal` at the top of the job so the token is "
                        "not publicly readable."
                    ),
                    "lava_token_registered": lava_token_registered,
                }

            @tool()
            def delete_artifact(artifact_id: str) -> Any:
                """Delete an uploaded artifact now and revoke its LAVA token."""
                user = require_user(config.http_allow_users)
                art = artifacts.delete(artifact_id, owner=user)
                _flush_pending_tokens(client(), user)
                if art is None:
                    return {"deleted": False, "reason": "unknown artifact or not yours"}
                return {"deleted": True, "artifact_id": artifact_id}

        @tool()
        def list_artifacts() -> Any:
            """List your temporary artifacts (id, filename, size, state, expiry)."""
            user = require_user(config.http_allow_users)
            _flush_pending_tokens(client(), user)
            return {"artifacts": [a.public_view() for a in artifacts.list_for(user)]}

    if bugs is not None:

        @tool()
        def report_bug(
            summary: str,
            details: str = "",
            category: str = "",
            job_id: int | None = None,
        ) -> Any:
            """File a short, TEXT-ONLY bug report about lava-mcp or LAVA for the
            operators to review periodically.

            Use this when you hit a defect, a confusing/wrong tool result, a gap in
            these instructions, or LAVA behaviour that seems broken — anything a human
            maintaining this server should see. It is NOT a place to store task output,
            logs, or large context: reports are kept tiny (a per-report byte limit) and
            the whole inbox is disk-capped, so if you exceed the size the report is
            rejected — summarise instead.

            `summary` is required (one line). `details` optionally adds steps to
            reproduce / expected vs actual, `category` a short tag (e.g. "docs",
            "tool-error", "lava"), and `job_id` a related LAVA job. The reporting USER is
            recorded automatically from your LAVA token — you do not pass it. Returns the
            bug_id, or an `error` with a `reason` (empty / too_large / full).

            An operator may reply: call `my_bug_reports` later (same LAVA user) to read
            any response and whether it has been resolved.
            """
            reporter = ""
            try:
                reporter = _lava_username(client().whoami()) or ""
            except LavaError:
                reporter = ""
            try:
                report = bugs.create(
                    reporter=reporter,
                    summary=summary,
                    details=details,
                    category=category,
                    job_id=job_id,
                )
            except BugReportError as exc:
                return {"error": str(exc), "reason": exc.reason}
            return {
                "reported": True,
                "bug_id": report.bug_id,
                "reporter": report.reporter,
                "note": "Recorded for operator review. Reports are text-only and "
                "size-limited — thank you. Check my_bug_reports later for a reply.",
            }

        @tool()
        def my_bug_reports() -> Any:
            """Read the bug reports YOU filed, with any operator reply (open to all).

            Matches on the LAVA user your token authenticates as — it only ever returns
            your own reports. Each carries its `status` (open / answered / resolved) and,
            once an operator replies, their `response`. Use it to check back on a bug you
            filed in an earlier session.
            """
            reporter = ""
            try:
                reporter = _lava_username(client().whoami()) or ""
            except LavaError:
                reporter = ""
            rows = bugs.mine(reporter)
            return {
                "reporter": reporter,
                "count": len(rows),
                "reports": [r.public_view() for r in rows],
            }

        @tool()
        def list_bug_reports(include_resolved: bool = False) -> Any:
            """List filed bug reports for review (operator tool).

            Returns every open report with its reporter (the LAVA user who filed it),
            time, summary/details, category, any job_id, and its status/response. Set
            `include_resolved` to also list archived (resolved) reports. Requires a LAVA
            ADMIN (superuser) account; LAVA_MCP_BUG_ADMIN_USERS narrows further if set.
            """
            require_bug_admin()
            rows = bugs.list(include_resolved=include_resolved)
            return {"count": len(rows), "reports": [r.public_view() for r in rows]}

        @tool()
        def respond_bug_report(bug_id: str, response: str) -> Any:
            """Reply to a filed bug report so the filer can read it (operator tool).

            Records your `response` on an OPEN report and marks it answered; it stays in
            the inbox. The filer reads it via `my_bug_reports`. To reply and clear in one
            step, use `resolve_bug_report(bug_id, response=...)`. Requires a LAVA ADMIN
            (superuser) account; LAVA_MCP_BUG_ADMIN_USERS narrows further if set.
            """
            user = require_bug_admin()
            try:
                report = bugs.respond(bug_id, response, responder=user)
            except BugReportError as exc:
                return {"responded": False, "reason": exc.reason, "error": str(exc)}
            if report is None:
                return {"responded": False, "reason": "unknown open bug id"}
            return {"responded": True, "bug_id": bug_id, "status": report.status}

        @tool()
        def resolve_bug_report(bug_id: str, response: str = "") -> Any:
            """Resolve a reviewed bug report, archiving it for the filer (operator tool).

            The report is moved to the archive (status `resolved`) rather than deleted,
            so the filer can still read the outcome via `my_bug_reports`; this also frees
            an intake slot. Pass `response` to attach a final reply at the same time. Use
            `purge_bug_report` to delete a report for good. Requires a LAVA ADMIN
            (superuser) account; LAVA_MCP_BUG_ADMIN_USERS narrows further if set.
            """
            user = require_bug_admin()
            report = bugs.resolve(bug_id, response=response or None, responder=user)
            if report is None:
                return {"resolved": False, "reason": "unknown open bug id"}
            return {"resolved": True, "bug_id": bug_id, "archived": True}

        @tool()
        def purge_bug_report(bug_id: str) -> Any:
            """Delete a bug report for good — open or archived (operator tool).

            Unlike `resolve_bug_report` this keeps no copy, so the filer can no longer
            read it. Use it to clear the archive or drop an unparsable/spam report.
            Requires a LAVA ADMIN (superuser) account; LAVA_MCP_BUG_ADMIN_USERS narrows
            further if set.
            """
            require_bug_admin()
            report = bugs.purge(bug_id)
            if report is None:
                return {"purged": False, "reason": "unknown bug id"}
            return {"purged": True, "bug_id": bug_id}

    register_prompts(mcp, sessions=gateway is not None and not config.read_only)
    return mcp


def build_http_app(mcp: MCPServer, config: Config) -> Any:
    """The streamable-HTTP ASGI app for ``mcp``, with request headers made visible
    to the tools (see ``_request_headers``)."""
    from starlette.datastructures import Headers

    app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        host=config.host,
        json_response=config.json_response,
        stateless_http=config.stateless_http,
    )

    async def _with_headers(scope: Any, receive: Any, send: Any) -> None:
        """Run the app with this request's headers available to the tools."""
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        token = _request_headers.set(Headers(scope=scope))
        try:
            await app(scope, receive, send)
        finally:
            _request_headers.reset(token)

    return _with_headers
