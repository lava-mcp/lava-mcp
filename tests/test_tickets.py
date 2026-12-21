from __future__ import annotations

import time

from lava_mcp.tickets import TicketStore


def test_a_ticket_serves_its_file_once() -> None:
    store = TicketStore()
    ticket = store.issue("secret file", "f.key")
    assert store.redeem(ticket) == ("secret file", "f.key")
    assert store.redeem(ticket) is None


def test_unknown_and_expired_tickets_serve_nothing(monkeypatch) -> None:
    store = TicketStore(ttl=60)
    assert store.redeem("nope") is None
    ticket = store.issue("x", "f")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 61)
    assert store.redeem(ticket) is None


def test_tickets_are_unguessable_and_distinct() -> None:
    store = TicketStore()
    first, second = store.issue("a", "f"), store.issue("a", "f")
    assert first != second and len(first) >= 40
