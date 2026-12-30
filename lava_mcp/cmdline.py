"""Command-line entry point for the lava-mcp server."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Sequence

from . import __version__
from .config import Config, lavacli_identity
from .logredact import RedactSecrets, uvicorn_log_config
from .server import build_http_app, build_server


def setup_logging() -> None:
    """Log to stderr at $LAVA_MCP_LOG_LEVEL, asyncssh included."""
    # Send lava-mcp logs (incl. the gateway's connection accept/reject lines) to
    # stderr so they appear in `docker logs`. Level via LAVA_MCP_LOG_LEVEL.
    level = os.environ.get("LAVA_MCP_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # asyncssh logs exec requests in full, and they can carry a fetch token
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactSecrets())
    # asyncssh keeps its own logger quiet by default; align it so gateway SSH
    # events (auth, port-forward decisions) surface in the same stream.
    try:
        import asyncssh

        asyncssh.set_log_level(level)
    except Exception:  # never let logging setup break startup
        pass


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the command line and run the server over stdio or HTTP."""
    setup_logging()
    parser = argparse.ArgumentParser(
        prog="lava-mcp",
        description="MCP server exposing a LAVA instance to agents.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--url", help="LAVA base URL (default: $LAVA_URL)", default=None
    )
    parser.add_argument(
        "--token", help="LAVA API token (default: $LAVA_TOKEN)", default=None
    )
    parser.add_argument(
        "--identity",
        "-i",
        default=None,
        help="Use a lavacli identity from lavacli.yaml for the URL and token "
        "(default: $LAVA_IDENTITY; 'default' when no URL is given otherwise).",
    )
    parser.add_argument(
        "--api-version", default=None, help="REST API version (default: v0.2)"
    )
    parser.add_argument(
        "--admin-tools",
        action="store_true",
        help="Offer admin write tools (default: $LAVA_MCP_ADMIN_TOOLS, off).",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Disable write tools (submit/cancel/resubmit).",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=None,
        help="MCP transport (default: stdio, or $LAVA_MCP_TRANSPORT).",
    )
    parser.add_argument("--host", default=None, help="HTTP bind host (hosted mode).")
    parser.add_argument(
        "--port", type=int, default=None, help="HTTP bind port (hosted mode)."
    )
    parser.add_argument(
        "--gateway",
        action="store_true",
        help="Enable the interactive SSH board-session gateway (hosted mode).",
    )
    parser.add_argument(
        "--gateway-port", type=int, default=None, help="SSH gateway listen port."
    )
    parser.add_argument(
        "--gateway-advertise-host",
        default=None,
        help="Host the in-job container should dial back to (default: --host).",
    )
    parser.add_argument(
        "--gateway-allow-ip",
        action="append",
        default=None,
        metavar="IP/CIDR",
        help="Restrict gateway SSH connections to this IP/CIDR (repeatable).",
    )
    parser.add_argument(
        "--gateway-ws-url",
        default=None,
        metavar="URL",
        help="Advertised wss:// URL for the SSH gateway's WebSocket transport "
        "(e.g. wss://host/gateway-ssh).",
    )
    parser.add_argument(
        "--http-allow-user",
        action="append",
        default=None,
        metavar="USERNAME",
        help="Restrict the interactive 'use' tools to this LAVA user (repeatable).",
    )
    parser.add_argument(
        "--ssh-allow-user",
        action="append",
        default=None,
        metavar="USERNAME",
        help="Restrict the 'attach' (SSH/console) tools to this LAVA user (repeatable).",
    )
    parser.add_argument(
        "--remote-access-tag",
        default=None,
        metavar="TAG",
        help="Device tag required to host remote-access sessions "
        "(default: allow-remote-access; empty string disables the gate).",
    )
    args = parser.parse_args(argv)

    config = Config.from_env()
    if args.url:
        config.url = args.url
    if args.token:
        config.token = args.token
    identity = args.identity or os.environ.get("LAVA_IDENTITY")
    stdio = (args.transport or config.transport) == "stdio"
    if identity or (not config.url and stdio):
        try:
            id_url, id_token = lavacli_identity(identity or "default")
        except ValueError as exc:
            if identity:
                parser.error(str(exc))
        else:
            # over HTTP each client brings its own token, so only take the URL
            _apply_identity(config, id_url, id_token if stdio else None)
    if args.api_version:
        config.api_version = args.api_version
    if args.read_only:
        config.read_only = True
    if args.admin_tools:
        config.admin_tools = True
    if args.transport:
        config.transport = args.transport
    if args.host:
        config.host = args.host
    if args.port:
        config.port = args.port
    if args.gateway:
        config.gateway_enabled = True
    if args.gateway_port:
        config.gateway_port = args.gateway_port
    if args.gateway_advertise_host:
        config.gateway_advertise_host = args.gateway_advertise_host
    if args.gateway_allow_ip:
        config.gateway_allow_ips = tuple(args.gateway_allow_ip)
    if args.gateway_ws_url is not None:
        config.gateway_ws_url = args.gateway_ws_url
    if args.http_allow_user:
        config.http_allow_users = tuple(args.http_allow_user)
    if args.ssh_allow_user:
        config.ssh_allow_users = tuple(args.ssh_allow_user)
    if args.remote_access_tag is not None:
        config.remote_access_tag = args.remote_access_tag

    if config.transport not in ("stdio", "streamable-http"):
        parser.error(f"unsupported transport: {config.transport}")
    if config.transport == "stdio" and not config.url:
        parser.error(
            "stdio mode needs --url, $LAVA_URL or a lavacli identity "
            "(HTTP mode takes per-client X-Lava-Url/X-Lava-Token headers)"
        )

    if config.transport != "stdio" and config.token:
        parser.error(
            "a server-side LAVA token (--token or $LAVA_TOKEN) is not allowed "
            "in HTTP mode: each client authenticates with its own X-Lava-Token"
        )

    server = build_server(config)
    if config.transport == "stdio":
        server.run(transport="stdio")
    else:
        import uvicorn

        uvicorn.run(
            build_http_app(server, config),
            host=config.host,
            port=config.port,
            log_config=uvicorn_log_config(),
        )
    return 0


def _apply_identity(config: Config, url: str, token: str | None) -> None:
    """Fill in what the identity gives and nothing set explicitly. Its token is only
    used for its own instance, never sent to a different --url/$LAVA_URL."""
    if not config.url:
        config.url = url
    if not config.token and token and _same_instance(config.url, url):
        config.token = token


def _same_instance(a: str, b: str) -> bool:
    """Whether two LAVA URLs point at the same instance."""
    from urllib.parse import urlsplit

    def key(url: str) -> tuple[str, str, str]:
        """The parts of a URL that identify an instance."""
        parts = urlsplit(url)
        return parts.scheme, parts.netloc.lower(), parts.path.rstrip("/")

    return key(a) == key(b)


if __name__ == "__main__":
    sys.exit(main())
