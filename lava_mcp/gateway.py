"""Interactive board-session gateway.

When ``lava-mcp`` runs as a hosted service it can act as an SSH rendezvous point:
a LAVA job starts a device-attached container that dials OUT to this gateway with
``ssh -R`` (so no inbound access to the lab worker is needed). The gateway then
runs commands inside that container over the reverse tunnel.

One reverse tunnel = one session = one job. A per-session ed25519 keypair is minted
here and handed to the job; the same key authenticates the container's outbound
tunnel *and* the gateway's commands back into the container (symmetric trust).

The SSH server runs in its own dedicated thread + event loop, independent of the
MCP/uvicorn request lifecycle (an asyncssh listener created inside a request task
gets torn down when that task ends). Cross-loop calls go through
``run_coroutine_threadsafe``; the per-session "connected" signal is a
``threading.Event`` so it is safe to set/await across loops.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import asyncssh

from .config import Config

logger = logging.getLogger("lava_mcp.gateway")

_Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# Control line the gateway sends to a console proxy, over the session's reverse
# tunnel, to tell it which ser2net endpoint to connect to. The port is per-board and
# only known once LAVA schedules the job, so it cannot be baked into the job def — the
# board container reports it at runtime and the gateway relays it here. Prefixed with a
# NUL + magic so the proxy can tell it apart from console watcher input.
CONSOLE_SETPORT_PREFIX = b"\x00LAVA-MCP-SETPORT "
# the proxy's reply once it has taken a SETPORT line
CONSOLE_SETPORT_ACK = b"LAVA-MCP-OK"


class GatewayError(RuntimeError):
    """Raised for interactive-session/gateway failures.

    ``login_failed`` is set when a session's container could not be logged in to, so
    the command never reached it.
    """

    def __init__(self, message: str, *, login_failed: bool = False) -> None:
        super().__init__(message)
        self.login_failed = login_failed


def parse_networks(entries: Iterable[str]) -> list[_Network]:
    """Parse IP/CIDR allowlist entries into networks (a bare IP becomes a /32 or /128)."""
    return [ipaddress.ip_network(e, strict=False) for e in entries if e]


def ip_allowed(ip: str, networks: list[_Network]) -> bool:
    """True if ``ip`` falls in any allowlisted network. Empty allowlist = allow all."""
    if not networks:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    # a v4 client on a dual-stack listener shows up as ::ffff:a.b.c.d
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return any(addr in net for net in networks)


def _is_loopback(ip: str) -> bool:
    """True if ``ip`` is a loopback address (the local WS bridge / host-local tools)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_loopback


def forwarded_client_ip(headers: Any) -> str:
    """Extract the real client IP from Caddy's forwarding headers.

    The WS bridge sits behind Caddy, so asyncssh only ever sees 127.0.0.1. Caddy
    sets ``X-Real-Ip`` (and we also honour the leftmost ``X-Forwarded-For``), which
    is what the gateway IP allowlist must be checked against. Only Caddy can reach
    the (unpublished) bridge port, so these headers are trustworthy here.
    """
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    real = getter("X-Real-Ip") or getter("X-Real-IP")
    if real:
        return real.strip()
    xff = getter("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    return ""


def generate_keypair() -> tuple[str, str]:
    """Return (private_key_openssh, public_key_openssh) for a fresh ed25519 key."""
    key = asyncssh.generate_private_key("ssh-ed25519")
    private = key.export_private_key().decode()
    public = key.export_public_key().decode().strip()
    return private, public


def _key_matches(key: asyncssh.SSHKey, authorized_pub: str) -> bool:
    """True if ``key`` equals the public key encoded in ``authorized_pub``."""
    try:
        authorized = asyncssh.import_public_key(authorized_pub)
    except (asyncssh.KeyImportError, ValueError):
        return False
    return key == authorized


def free_port() -> int:
    """Pick a currently-free TCP port to assign to a session's reverse tunnel."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return int(port)


def _write_private(path: Path, text: str) -> None:
    """Atomically write ``text`` to ``path``, readable by the owner only."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


@dataclass
class BoardSession:
    session_id: str
    private_key: str
    public_key: str
    reverse_port: int
    # "container" (Mode 1: reverse_port -> board container sshd) or
    # "console" (Mode 2: reverse_port -> ser2net console relay in the job container)
    kind: str = "container"
    container_user: str = "root"
    device_type: str | None = None
    job_id: int | None = None
    # LAVA username that opened the session; only the owner may operate on it
    owner: str | None = None
    # a container board session may pair a console session (same job) for the board's
    # serial console; closing the board session also closes it
    console_session_id: str | None = None
    # (host, port) of the ser2net endpoint this console session should relay, discovered
    # from the board container at runtime and pushed to the proxy via set_console_target
    console_target: tuple[str, str] | None = None
    # the job's logs show the console-ready sentinel; pushed with the target so a proxy
    # wired after the board echoed it (and so never saw it) still unlocks writes
    console_writable: bool = False
    status: str = "pending"  # pending -> connected <-> disconnected -> closed
    created: float = field(default_factory=time.time)
    # short-lived public keys authorised for human access, mapped to expiry (epoch s)
    human_keys: dict[str, float] = field(default_factory=dict)
    # set (from the gateway loop) when the container's reverse tunnel registers
    _connected: threading.Event = field(default_factory=threading.Event, repr=False)
    # live reverse tunnels (autossh can redial before the old connection is reaped)
    _tunnels: int = field(default=0, repr=False)

    def authorize_human(self, public_key: str, ttl: float) -> float:
        """Authorise an ephemeral human public key for ``ttl`` seconds; return expiry."""
        pub = public_key.strip()
        expires = time.time() + ttl
        if pub:
            self.human_keys[pub] = expires
        return expires

    def active_human_keys(self) -> list[str]:
        """Authorised human public keys that have not expired."""
        now = time.time()
        return [pub for pub, exp in self.human_keys.items() if exp > now]

    def revoke_human_keys(self) -> None:
        """Forget every human key authorised for this session."""
        self.human_keys.clear()

    def to_record(self) -> dict[str, Any]:
        """The session's persisted state. Includes the private key."""
        return {
            "session_id": self.session_id,
            "private_key": self.private_key,
            "public_key": self.public_key,
            "reverse_port": self.reverse_port,
            "kind": self.kind,
            "container_user": self.container_user,
            "device_type": self.device_type,
            "job_id": self.job_id,
            "owner": self.owner,
            "console_session_id": self.console_session_id,
            "console_target": list(self.console_target)
            if self.console_target
            else None,
            "console_writable": self.console_writable,
            "created": self.created,
            "human_keys": self.human_keys,
        }

    @classmethod
    def from_record(cls, data: dict[str, Any]) -> BoardSession:
        """Rebuild a saved session. Its tunnel has to dial in again, so it starts
        out pending."""
        target = data.get("console_target")
        return cls(
            session_id=data["session_id"],
            private_key=data["private_key"],
            public_key=data["public_key"],
            reverse_port=int(data["reverse_port"]),
            kind=data.get("kind", "container"),
            container_user=data.get("container_user", "root"),
            device_type=data.get("device_type"),
            job_id=data.get("job_id"),
            owner=data.get("owner"),
            console_session_id=data.get("console_session_id"),
            console_target=(str(target[0]), str(target[1])) if target else None,
            console_writable=bool(data.get("console_writable", False)),
            created=float(data.get("created", time.time())),
            human_keys={
                str(k): float(v) for k, v in data.get("human_keys", {}).items()
            },
        )

    def public_view(self) -> dict[str, Any]:
        """Session info safe to return to a client (no private key)."""
        return {
            "session_id": self.session_id,
            "kind": self.kind,
            "owner": self.owner,
            "job_id": self.job_id,
            "device_type": self.device_type,
            "status": self.status,
            "reverse_port": self.reverse_port,
        }


class SessionManager:
    """Registry of board sessions, keyed by session id.

    With ``state_dir`` set, each session is also saved there as
    ``<session_id>.json`` (owner-only, it holds the session's private key) and
    reloaded on start, so a server restart does not lose live sessions: their
    in-job tunnels dial in again with the same key and port. Without it the
    registry is in memory only.
    """

    def __init__(
        self, state_dir: str | os.PathLike[str] | None = None, max_age: float = 86400.0
    ) -> None:
        self.sessions: dict[str, BoardSession] = {}
        self._lock = threading.Lock()
        self.state_dir = Path(state_dir) if state_dir else None
        if self.state_dir is not None:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
            self._load(max_age)

    def _path(self, session_id: str) -> Path:
        """The state file for a session."""
        assert self.state_dir is not None
        return self.state_dir / f"{session_id}.json"

    def _load(self, max_age: float) -> None:
        """Reload saved sessions, dropping unreadable files and any older than max_age."""
        assert self.state_dir is not None
        now = time.time()
        for path in self.state_dir.glob("s-*.json"):
            try:
                session = BoardSession.from_record(json.loads(path.read_text()))
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                logger.warning(
                    "gateway: ignoring unreadable session file %s", path.name
                )
                continue
            if now - session.created > max_age:
                logger.info("gateway: dropping expired session %s", session.session_id)
                path.unlink(missing_ok=True)
                continue
            self.sessions[session.session_id] = session
        if self.sessions:
            logger.info("gateway: restored %d session(s)", len(self.sessions))

    def save(self, session: BoardSession) -> None:
        """Persist ``session`` (no-op without a state dir)."""
        if self.state_dir is None:
            return
        _write_private(self._path(session.session_id), json.dumps(session.to_record()))

    def _new_port(self) -> int:
        """A free loopback port that no session, live or restored, already uses."""
        # a restored session's port is not bound until its tunnel dials in again
        used = {s.reverse_port for s in self.sessions.values()}
        while True:
            port = free_port()
            if port not in used:
                return port

    def create(
        self,
        device_type: str | None = None,
        kind: str = "container",
        owner: str | None = None,
    ) -> BoardSession:
        """Create and save a new session with its own keypair and reverse port."""
        private, public = generate_keypair()
        with self._lock:
            session = BoardSession(
                session_id="s-" + uuid.uuid4().hex[:12],
                private_key=private,
                public_key=public,
                reverse_port=self._new_port(),
                kind=kind,
                device_type=device_type,
                owner=owner,
            )
            self.sessions[session.session_id] = session
        self.save(session)
        return session

    def get(self, session_id: str) -> BoardSession | None:
        """The session with this id, or None."""
        return self.sessions.get(session_id)

    def remove(self, session_id: str) -> BoardSession | None:
        """Drop a session and its state file, returning it if it existed."""
        session = self.sessions.pop(session_id, None)
        if session is not None and self.state_dir is not None:
            self._path(session_id).unlink(missing_ok=True)
        return session

    def list(self) -> list[BoardSession]:
        """Every known session."""
        return list(self.sessions.values())

    def load_host_key(self) -> asyncssh.SSHKey:
        """The gateway's SSH host key, kept in the state dir so it survives a
        restart; a fresh one each start without a state dir."""
        if self.state_dir is None:
            return asyncssh.generate_private_key("ssh-ed25519")
        path = self.state_dir / "host_key"
        if path.exists():
            return asyncssh.import_private_key(path.read_bytes())
        key = asyncssh.generate_private_key("ssh-ed25519")
        _write_private(path, key.export_private_key().decode())
        return key


class _GatewaySSHServer(asyncssh.SSHServer):
    """Per-connection SSH server: authenticates a session key and accepts its
    reverse port-forward request."""

    def __init__(
        self, manager: SessionManager, allow_networks: list[_Network] | None = None
    ) -> None:
        self._manager = manager
        self._username: str | None = None
        self._allow_networks = allow_networks or []
        self._allowed = True
        self._session: BoardSession | None = None
        self._role: str | None = None  # "agent" (dial-out) | "human" (watcher)
        self._forwarding = False  # this connection holds the session's reverse tunnel

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        """Check a new connection's source address against the allowlist."""
        peer = conn.get_extra_info("peername")
        ip = peer[0] if peer else ""
        # Loopback peers are the local WebSocket bridge (or host-local tooling). The
        # bridge already enforced the IP allowlist against the real forwarded client
        # IP — asyncssh only sees 127.0.0.1 here — so trust loopback. Non-loopback
        # peers (the direct-dial fallback when WS is disabled) are still checked.
        if _is_loopback(ip):
            self._allowed = True
            logger.info("gateway: accepted local connection from %s (bridge/local)", ip)
            return
        self._allowed = ip_allowed(ip, self._allow_networks)
        if self._allowed:
            logger.info("gateway: accepted connection from %s", ip)
        else:
            # drop connections from outside the gateway IP allowlist before auth
            logger.warning(
                "gateway: REJECTED connection from %s (not in allowlist %s)",
                ip,
                ",".join(str(n) for n in self._allow_networks) or "<empty>",
            )
            conn.close()

    def connection_lost(self, exc: Exception | None) -> None:
        """Mark the session disconnected when its last tunnel goes away."""
        # The board container / console proxy dropped its tunnel. Mark the session
        # disconnected (unless it was closed or another tunnel already replaced it), so
        # a session whose job has gone stops being listed as connected.
        session = self._session
        if not self._forwarding or session is None:
            return
        self._forwarding = False
        session._tunnels = max(0, session._tunnels - 1)
        if session._tunnels or self._manager.get(session.session_id) is not session:
            return
        session.status = "disconnected"
        session._connected.clear()
        self._manager.save(session)
        logger.info("gateway: tunnel lost for %s (DISCONNECTED)", session.session_id)

    def begin_auth(self, username: str) -> bool:
        """Remember the username (the session id) and require key auth."""
        self._username = username
        return True  # require key auth below

    def public_key_auth_supported(self) -> bool:
        """Public key auth is the only method offered."""
        return True

    def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        """Accept the session's own key as the agent, or a live human key."""
        if not self._allowed:
            return False
        session = self._manager.get(username)
        if session is None:
            return False
        self._session = session
        # the dial-out agent (board container / console proxy) holds the session key
        if _key_matches(key, session.public_key):
            self._role = "agent"
            logger.info("gateway: key auth OK for %s (role=agent)", username)
            return True
        # a human attached to the session holds a short-lived, non-expired key
        if any(_key_matches(key, pub) for pub in session.active_human_keys()):
            self._role = "human"
            logger.info("gateway: key auth OK for %s (role=human)", username)
            return True
        logger.warning("gateway: key auth FAILED for %s (no matching key)", username)
        return False

    def server_requested(self, listen_host: str, listen_port: int) -> bool:
        """Allow the agent's reverse tunnel, on loopback and the session's port only."""
        # The dial-out agent requests `ssh -R <reverse_port>:localhost:<svc>`. Only the
        # agent role may reverse-forward, and only the port we pre-allocated.
        if not self._allowed or self._role != "agent" or self._session is None:
            logger.warning(
                "gateway: reverse-forward denied (allowed=%s role=%s session=%s)",
                self._allowed,
                self._role,
                self._session.session_id if self._session else None,
            )
            return False
        if listen_port != self._session.reverse_port:
            logger.warning(
                "gateway: reverse-forward denied for %s: port %s != expected %s",
                self._session.session_id,
                listen_port,
                self._session.reverse_port,
            )
            return False
        # SECURITY (critical): only ever bind the reverse tunnel to loopback. asyncssh
        # binds to the client-requested host, and an empty/0.0.0.0 request would expose
        # the tunnelled lab service on the master with NO SSH auth and NO IP allowlist.
        # Reachable only from the master itself -> only via an authenticated human -W.
        if listen_host not in ("127.0.0.1", "localhost", "::1"):
            logger.warning(
                "gateway: reverse-forward denied for %s: non-loopback bind %r",
                self._session.session_id,
                listen_host,
            )
            return False
        if not self._forwarding:
            self._forwarding = True
            self._session._tunnels += 1
        self._session.status = "connected"
        self._session._connected.set()
        logger.info(
            "gateway: reverse-forward established for %s on 127.0.0.1:%s (CONNECTED)",
            self._session.session_id,
            listen_port,
        )
        return True

    def connection_requested(
        self, dest_host: str, dest_port: int, orig_host: str, orig_port: int
    ) -> bool:
        """Allow a human to forward to their own session's loopback port only."""
        # A human forwards into the session with `ssh -W 127.0.0.1:<reverse_port>`.
        # Only the human role may do this, and only to their own session's loopback
        # port; the traffic then rides the agent's reverse tunnel to the board.
        if not self._allowed or self._role != "human" or self._session is None:
            return False
        return dest_host in ("127.0.0.1", "localhost", "::1") and (
            dest_port == self._session.reverse_port
        )

    # SECURITY: the gateway is a pure rendezvous. It offers no shell/exec/sftp of its
    # own and no UNIX-socket forwarding, for any role. (asyncssh defaults deny these;
    # we override explicitly so the posture is not an accident of the base class.)
    def session_requested(self) -> bool:
        """Refuse shells and commands on the gateway itself."""
        return False

    def unix_server_requested(self, listen_path: str) -> bool:
        """Refuse UNIX socket forwarding."""
        return False

    def unix_connection_requested(
        self, dest_path: str, orig_host: str, orig_port: int
    ) -> bool:
        """Refuse UNIX socket forwarding."""
        return False


class Gateway:
    """Hosts the SSH rendezvous server (own thread/loop) and runs commands over
    session tunnels."""

    def __init__(self, config: Config, manager: SessionManager | None = None) -> None:
        self.config = config
        self.manager = manager or SessionManager(config.session_dir or None)
        self._allow_networks = parse_networks(config.gateway_allow_ips)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncssh.SSHAcceptor | None = None
        self._lock = threading.Lock()

    # -- lifecycle (own thread + loop) -------------------------------------
    def ensure_started(self) -> None:
        """Start the SSH listener in a dedicated background loop (idempotent)."""
        with self._lock:
            if self._loop is not None:
                return
            loop = asyncio.new_event_loop()
            ready = threading.Event()
            error: list[BaseException] = []

            def run() -> None:
                """Start the SSH server in the gateway's loop and keep the loop running."""
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(self._start_server())
                except BaseException as exc:  # surface bind errors to the caller
                    error.append(exc)
                    ready.set()
                    return
                ready.set()
                loop.run_forever()

            thread = threading.Thread(target=run, name="lava-mcp-gateway", daemon=True)
            thread.start()
            if not ready.wait(timeout=15):
                raise GatewayError("gateway SSH server did not start in time")
            if error:
                raise GatewayError(f"gateway SSH server failed to start: {error[0]}")
            self._loop = loop
            self._thread = thread

    async def _start_server(self) -> None:
        """Start the asyncssh listener on loopback."""
        host_key = self.manager.load_host_key()
        # The gateway is WebSocket-only: clients reach it exclusively through the WS
        # bridge, which connects here over loopback. Bind asyncssh to loopback so it
        # is never directly reachable off-host — the bridge is the only front door.
        self._server = await asyncssh.create_server(
            lambda: _GatewaySSHServer(self.manager, self._allow_networks),
            "127.0.0.1",
            self.config.gateway_port,
            server_host_keys=[host_key],
        )

    async def bridge_websocket(self, websocket: Any) -> None:
        """Relay a Starlette WebSocket connection to the loopback asyncssh listener.

        Served as a WebSocket route on the MCP app (``/mcp/gateway-ssh``): Caddy
        terminates TLS on 443 and reverse-proxies it here, so the SSH stream is
        carried over TLS/443 on the same port as ``/mcp``. Each connection is relayed
        byte-for-byte; SSH auth still runs end-to-end in asyncssh. The bridge adds the
        IP-allowlist check asyncssh can no longer do itself (it sees the app's
        127.0.0.1, not the real peer) against Caddy's forwarded client IP.
        """
        ip = forwarded_client_ip(getattr(websocket, "headers", None))
        if not ip_allowed(ip, self._allow_networks):
            logger.warning(
                "gateway WS: REJECTED %s (not in allowlist %s)",
                ip or "<unknown>",
                ",".join(str(n) for n in self._allow_networks) or "<empty>",
            )
            await websocket.close(code=4403)
            return
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", self.config.gateway_port
            )
        except OSError as exc:
            logger.error("gateway WS: cannot reach asyncssh listener: %s", exc)
            await websocket.close(code=1011)
            return
        await websocket.accept()
        logger.info("gateway WS: bridging %s to asyncssh", ip or "<unknown>")
        await self._relay(websocket, reader, writer)

    async def _relay(
        self,
        websocket: Any,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Relay bytes both ways between a Starlette WebSocket and the asyncssh TCP
        socket until either side closes."""

        async def ws_to_tcp() -> None:
            """Copy WebSocket messages to the SSH socket until either closes."""
            try:
                while True:
                    data = await websocket.receive_bytes()
                    writer.write(data)
                    await writer.drain()
            except Exception:  # noqa: BLE001 - relay teardown is not exceptional
                pass
            finally:
                if not writer.is_closing():
                    writer.close()

        async def tcp_to_ws() -> None:
            """Copy SSH socket data to the WebSocket until either closes."""
            try:
                while True:
                    data = await reader.read(65536)
                    if not data:
                        break
                    await websocket.send_bytes(data)
            except Exception:  # noqa: BLE001 - relay teardown is not exceptional
                pass
            finally:
                try:
                    await websocket.close()
                except Exception:  # noqa: BLE001
                    pass

        await asyncio.gather(ws_to_tcp(), tcp_to_ws(), return_exceptions=True)

    async def stop(self) -> None:
        """Stop the gateway's event loop."""
        loop = self._loop
        if loop is None:
            return
        loop.call_soon_threadsafe(loop.stop)
        self._loop = None

    # -- operations (submitted to the gateway loop) ------------------------
    def _submit(self, coro: Any) -> Any:
        """Run a coroutine on the gateway's loop and await it from the caller's."""
        if self._loop is None:
            raise GatewayError("gateway is not started")
        return asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self._loop))

    def attach_human(self, session_id: str) -> dict[str, Any]:
        """Mint an ephemeral keypair and authorise it for human access to a session.

        The key is authorised for ``gateway_human_key_ttl`` seconds only. Returns the
        private key plus the coordinates a human needs to connect (over the WebSocket
        transport via the lava-ws-proxy ProxyCommand). The board/console key is never disclosed.
        """
        session = self.manager.get(session_id)
        if session is None:
            raise GatewayError(f"unknown session {session_id}")
        private, public = generate_keypair()
        expires = session.authorize_human(public, ttl=self.config.gateway_human_key_ttl)
        self.manager.save(session)
        advertise_host = self.config.gateway_advertise_host or self.config.host
        return {
            "session_id": session_id,
            "private_key": private,
            "public_key": public,
            # gateway_host is only the ssh user@host label; humans tunnel to the
            # gateway over this wss:// URL (443) via lava-ws-proxy.
            "gateway_host": advertise_host,
            "gateway_ws_url": self.config.gateway_ws_url,
            "reverse_port": session.reverse_port,
            "kind": session.kind,
            "expires_in": int(self.config.gateway_human_key_ttl),
            "expires_at": expires,
        }

    async def wait_connected(self, session_id: str, timeout: float) -> bool:
        """Wait up to timeout seconds for a session's tunnel; True if it connected."""
        session = self.manager.get(session_id)
        if session is None:
            raise GatewayError(f"unknown session {session_id}")
        return await asyncio.get_event_loop().run_in_executor(
            None, session._connected.wait, timeout
        )

    def set_console_target(self, session_id: str, host: str, port: str) -> bool:
        """Tell a console session's proxy which ser2net endpoint to relay.

        Opens a short-lived connection to the session's loopback reverse port (which
        rides the proxy's own reverse tunnel out to it, exactly like a human ``-W``)
        and writes a single ``SETPORT`` control line. The proxy recognises the control
        prefix, (re)connects to ``host:port``, and closes this connection. Idempotent:
        safe to call again (e.g. from attach_console) if an earlier push raced the
        proxy's dial-out. Returns True if the line was delivered.
        """
        session = self.manager.get(session_id)
        if session is None:
            raise GatewayError(f"unknown session {session_id}")
        session.console_target = (host, str(port))
        self.manager.save(session)
        if session.status != "connected" or self._loop is None:
            return False
        future = asyncio.run_coroutine_threadsafe(
            self._set_console_target(session, host, str(port)), self._loop
        )
        return bool(future.result(timeout=15))

    async def _set_console_target(
        self, session: BoardSession, host: str, port: str
    ) -> bool:
        """Send the SETPORT line to a console proxy; True once it acknowledges."""
        # older proxies read only the first two fields, so the flag is safe to append
        flag = " writable" if session.console_writable else ""
        line = CONSOLE_SETPORT_PREFIX + f"{host} {port}{flag}\n".encode()
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", session.reverse_port
            )
            writer.write(line)
            await writer.drain()
            # the local accept succeeds even when nothing listens at the far end of
            # the tunnel, so only the proxy's ack shows the line arrived
            try:
                ack = await asyncio.wait_for(reader.readline(), timeout=5)
            except TimeoutError:
                ack = b""
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        except OSError as exc:
            logger.warning(
                "gateway: could not push console target to %s: %s",
                session.session_id,
                exc,
            )
            return False
        if ack.strip() != CONSOLE_SETPORT_ACK:
            logger.warning(
                "gateway: console proxy for %s did not acknowledge target %s:%s "
                "(not running, or too old to ack)",
                session.session_id,
                host,
                port,
            )
            return False
        logger.info(
            "gateway: pushed console target %s:%s to %s",
            host,
            port,
            session.session_id,
        )
        return True

    def type_on_console(self, session_id: str, text: str) -> bool:
        """Type text on a console session's board console, as a watcher would.

        Only reaches the board once the console is writable. Returns True if the
        bytes were handed to the proxy.
        """
        session = self.manager.get(session_id)
        if session is None:
            raise GatewayError(f"unknown session {session_id}")
        if session.status != "connected" or self._loop is None:
            return False
        future = asyncio.run_coroutine_threadsafe(
            self._type_on_console(session, text), self._loop
        )
        return bool(future.result(timeout=30))

    async def _type_on_console(self, session: BoardSession, text: str) -> bool:
        """Write text to the proxy over the session's reverse port, then hang up."""
        try:
            _reader, writer = await asyncio.open_connection(
                "127.0.0.1", session.reverse_port
            )
            # the proxy waits briefly for a control prefix before treating the
            # connection as a watcher, so don't let the first bytes look like one
            await asyncio.sleep(0.5)
            writer.write(text.encode())
            await writer.drain()
            # the proxy types slowly; stay until it has had time to send it all
            await asyncio.sleep(2 + len(text) * 0.05)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        except OSError as exc:
            logger.warning(
                "gateway: could not type on console %s: %s", session.session_id, exc
            )
            return False
        return True

    async def run(
        self, session_id: str, command: str, timeout: float = 120
    ) -> dict[str, Any]:
        """Run a shell command in a session's container and return its output."""
        return await self._submit(self._run(session_id, command, timeout))

    async def _run(
        self, session_id: str, command: str, timeout: float
    ) -> dict[str, Any]:
        """Run a command over the session's tunnel, on the gateway loop."""
        session = self.manager.get(session_id)
        if session is None:
            raise GatewayError(f"unknown session {session_id}")
        if session.status != "connected":
            raise GatewayError(f"session {session_id} is not connected yet")
        try:
            conn = await asyncssh.connect(
                "127.0.0.1",
                session.reverse_port,
                username=session.container_user,
                client_keys=[asyncssh.import_private_key(session.private_key)],
                known_hosts=None,
            )
        except (TimeoutError, asyncssh.Error, OSError) as exc:
            raise GatewayError(
                f"login failed in session {session_id}: {exc}", login_failed=True
            )
        try:
            async with conn:
                result = await conn.run(command, timeout=timeout)
        except (TimeoutError, asyncssh.Error, OSError) as exc:
            raise GatewayError(f"command failed in session {session_id}: {exc}")
        return {
            "exit_status": result.exit_status,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
