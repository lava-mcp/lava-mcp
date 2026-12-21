"""One-time download tickets for files that hold a secret.

attach_shell and attach_console mint an ssh key for the caller. Rather than put
the key in the tool result, where it ends up in transcripts and logs, the
server keeps the file and returns a URL with a random ticket in it. The first
download consumes the ticket, and an unused one expires after a few minutes, so
a URL seen later in a transcript is worthless.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass


@dataclass
class _Ticket:
    content: str
    filename: str
    expires: float


class TicketStore:
    """In-memory one-time tickets. A restart drops them; attach again for new ones."""

    def __init__(self, ttl: float = 300.0) -> None:
        self.ttl = ttl
        self._tickets: dict[str, _Ticket] = {}
        self._lock = threading.Lock()

    def issue(self, content: str, filename: str) -> str:
        """Keep content for one download and return its ticket."""
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            self._drop_expired()
            self._tickets[ticket] = _Ticket(content, filename, time.time() + self.ttl)
        return ticket

    def redeem(self, ticket: str) -> tuple[str, str] | None:
        """The content and filename for a ticket, once; None if unknown or expired."""
        with self._lock:
            self._drop_expired()
            entry = self._tickets.pop(ticket, None)
        if entry is None:
            return None
        return entry.content, entry.filename

    def _drop_expired(self) -> None:
        """Forget tickets past their expiry. Called with the lock held."""
        now = time.time()
        for ticket in [t for t, e in self._tickets.items() if e.expires <= now]:
            del self._tickets[ticket]
