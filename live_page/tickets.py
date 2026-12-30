"""Loads the live-check tickets, and refuses any other file."""

import csv
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from refund_agent.replay import (
    ASSUMED_DELIVERED_DAYS_AGO,
    DEFAULT_DELIVERED_DAYS_AGO,
    cents,
)

# Fingerprint of the rows in "Live-check refund tickets, 27-30 November 2026".
# The 40-ticket replay set, or an edited file, gives a different one.
LIVE_CHECK_FINGERPRINT = "ffc519b6f230824d240f5c76fb41265ea0e1a3cee343245f8130baa03848c27e"


class WrongFile(Exception):
    """The file is missing or isn't the approved live-check set."""


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    order_id: str
    shopper_id: str
    reason: str
    message: str
    total_cents: int
    requested_cents: int

    @property
    def declined(self) -> bool:
        """Asking for more than the order total. Never reaches the agent."""
        return self.requested_cents > self.total_cents

    @property
    def order(self) -> dict:
        return {
            "order_id": self.order_id,
            "email": self.shopper_id,
            "item": "unknown",
            "total_cents": self.total_cents,
            # The file has no delivery dates, so v1.0.0's replay assumptions are used.
            "delivered_days_ago": ASSUMED_DELIVERED_DAYS_AGO.get(
                self.reason, DEFAULT_DELIVERED_DAYS_AGO
            ),
        }


def fingerprint(rows: list[dict]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def read_rows(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def load(path: Path) -> list[Ticket]:
    try:
        rows = read_rows(path)
        found = fingerprint(rows)
    except (OSError, UnicodeDecodeError, csv.Error, TypeError) as error:
        raise WrongFile("The live-check ticket file could not be read.") from error
    if found != LIVE_CHECK_FINGERPRINT:
        raise WrongFile("This is not the approved live-check file, so nothing was loaded.")
    return [
        Ticket(
            ticket_id=row["ticket_id"],
            order_id=row["order_id"],
            shopper_id=row["shopper_id"],
            reason=row["refund_reason"],
            message=row["ticket_message"],
            total_cents=cents(row["order_total"]),
            requested_cents=cents(row["refund_amount_requested"]),
        )
        for row in rows
    ]
