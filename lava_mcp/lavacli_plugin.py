"""``lavacli lava-mcp``: run the lava-mcp server with a lavacli identity.

lavacli finds this module through the ``lavacli.commands`` entry point and
calls handle() with the chosen identity. lava-mcp only uses the REST API and
ignores the XML-RPC proxy lavacli passes in.
"""

from __future__ import annotations

import sys
from typing import Any

from .cmdline import setup_logging
from .config import Config, lavacli_entry_url_and_token
from .server import build_server


def help_string() -> str:
    """The one-line help lavacli shows for this command."""
    return "run the lava-mcp MCP server (stdio) for this identity"


def configure_parser(parser: Any, version: Any) -> None:
    """Add the lava-mcp options that make sense under lavacli."""
    parser.add_argument(
        "--read-only", action="store_true", help="only offer the tools that read"
    )
    parser.add_argument(
        "--admin-tools", action="store_true", help="also offer the admin write tools"
    )


def handle(proxy: Any, options: Any, config: dict) -> int:
    """Serve MCP over stdio against the identity's instance, with its token."""
    uri = config.get("uri") or getattr(options, "uri", None)
    if not uri:
        print("lava-mcp: the identity has no uri", file=sys.stderr)
        return 1
    url, token = lavacli_entry_url_and_token({**config, "uri": uri})
    setup_logging()
    server_config = Config.from_env()
    # the identity decides the instance; its token is only ever sent there
    server_config.url = url
    server_config.token = token
    server_config.transport = "stdio"
    if options.read_only:
        server_config.read_only = True
    if options.admin_tools:
        server_config.admin_tools = True
    build_server(server_config).run(transport="stdio")
    return 0
