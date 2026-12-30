"""Stand-ins for the shop's order, payment and messaging systems.

Replace the function bodies with real API calls. No money moves here.
"""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

ORDERS_FILE = Path(__file__).with_name("sample_orders.json")


class AlreadyRefunded(Exception):
    """A different ticket has refunded this order, or started to."""


def data_dir() -> Path:
    path = Path(os.environ.get("REFUND_DATA_DIR", "data"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _ledger() -> sqlite3.Connection:
    """One row per order. refund_id is the "paid" flag: NULL until payment succeeds."""
    conn = sqlite3.connect(data_dir() / "refunds.sqlite")
    with conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS refunds ("
            "order_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, "
            "amount_cents INTEGER NOT NULL, refund_id TEXT)"
        )
        columns = [row[1] for row in conn.execute("PRAGMA table_info(refunds)")]
        if "refund_id" not in columns:  # Database from before the flag: every row was paid.
            conn.execute("ALTER TABLE refunds ADD COLUMN refund_id TEXT")
            conn.execute("UPDATE refunds SET refund_id = 'refund-' || ticket_id")
    return conn


def get_order(order_id: str) -> dict | None:
    order = json.loads(ORDERS_FILE.read_text()).get(order_id)
    if order is None:
        return None
    with closing(_ledger()) as conn:
        row = conn.execute(
            "SELECT 1 FROM refunds WHERE order_id = ? AND refund_id IS NOT NULL", (order_id,)
        ).fetchone()
    return {**order, "order_id": order_id, "refunded": row is not None}


def send_payment(idempotency_key: str, order_id: str, amount_cents: int) -> str:
    """Stand-in for the payment provider. Returns the refund's ID.

    A real version must pass idempotency_key to the provider, so that repeating a
    request whose outcome we never saw doesn't pay twice.
    """
    return idempotency_key


def create_refund(ticket_id: str, order_id: str, amount_cents: int) -> str:
    """Refund an order at most once. Safe to retry for the same ticket."""
    with closing(_ledger()) as conn:
        # Claim the order before paying, so a second ticket can't also pay for it.
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO refunds VALUES (?, ?, ?, NULL)",
                (order_id, ticket_id, amount_cents),
            )
        owner, refund_id = conn.execute(
            "SELECT ticket_id, refund_id FROM refunds WHERE order_id = ?", (order_id,)
        ).fetchone()
        if owner != ticket_id:
            raise AlreadyRefunded(order_id)
        if refund_id is not None:
            return refund_id  # Already paid: don't pay again.

        refund_id = send_payment(f"refund-{ticket_id}", order_id, amount_cents)
        with conn:
            conn.execute(
                "UPDATE refunds SET refund_id = ? WHERE order_id = ?", (refund_id, order_id)
            )
    return refund_id


def send_message(email: str, text: str) -> None:
    print(f"[message to {email}] {text}")
