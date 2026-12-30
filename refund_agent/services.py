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
    """The order was refunded under a different ticket."""


def data_dir() -> Path:
    path = Path(os.environ.get("REFUND_DATA_DIR", "data"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _ledger() -> sqlite3.Connection:
    conn = sqlite3.connect(data_dir() / "refunds.sqlite")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS refunds ("
        "order_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, amount_cents INTEGER NOT NULL)"
    )
    return conn


def get_order(order_id: str) -> dict | None:
    order = json.loads(ORDERS_FILE.read_text()).get(order_id)
    if order is None:
        return None
    with closing(_ledger()) as conn:
        row = conn.execute("SELECT 1 FROM refunds WHERE order_id = ?", (order_id,)).fetchone()
    return {**order, "order_id": order_id, "refunded": row is not None}


def create_refund(ticket_id: str, order_id: str, amount_cents: int) -> str:
    """Refund an order at most once. Safe to retry for the same ticket."""
    with closing(_ledger()) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO refunds VALUES (?, ?, ?)", (order_id, ticket_id, amount_cents)
        )
        owner = conn.execute(
            "SELECT ticket_id FROM refunds WHERE order_id = ?", (order_id,)
        ).fetchone()[0]
    if owner != ticket_id:
        raise AlreadyRefunded(order_id)
    return f"refund-{ticket_id}"


def send_message(email: str, text: str) -> None:
    print(f"[message to {email}] {text}")
