"""Keep secrets out of log lines: auth headers, bearer tokens and one-time URLs."""

from __future__ import annotations

import logging
import re
from typing import Any

# (pattern, replacement); each keeps its label so a redacted line still reads
_PATTERNS = [
    # an HTTP header, as logged in a command line (asyncssh logs exec requests)
    (
        re.compile(r"(?i)\b((?:authorization|x-lava-token)\s*[:=]\s*)[^\"'\r\n]+"),
        r"\1<redacted>",
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+"), r"\1 <redacted>"),
    # the one-time ticket in a connect URL
    (re.compile(r"(/mcp/connect/)[^\s\"'?#]+"), r"\1<redacted>"),
    (re.compile(r"(?i)([?&](?:token|ticket)=)[^\s&\"'#]+"), r"\1<redacted>"),
]


def redact(text: str) -> str:
    """``text`` with any credential it carries replaced by ``<redacted>``."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_arg(arg: Any) -> Any:
    """Redact a format argument if it is text; leave anything else alone."""
    return redact(arg) if isinstance(arg, str) else arg


class RedactSecrets(logging.Filter):
    """A handler filter that redacts a record's message and arguments.

    Arguments are redacted in place rather than merged into the message, since
    uvicorn's access formatter reads ``record.args`` itself.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redact_arg(v) for k, v in record.args.items()}
        return True


def uvicorn_log_config() -> dict[str, Any]:
    """uvicorn's default logging config with RedactSecrets on its handlers."""
    import copy

    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["redact"] = {"()": RedactSecrets}
    for handler in config["handlers"].values():
        handler.setdefault("filters", []).append("redact")
    return config
