"""lava-mcp: an MCP server exposing a LAVA instance to agents."""

try:
    # Written by setuptools-scm when lava-mcp is built or installed.
    from ._version import __version__
except ImportError:
    # Run from a source tree that was never installed.
    __version__ = "0+unknown"

__all__ = ["__version__"]
