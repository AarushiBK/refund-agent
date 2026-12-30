import csv
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from refund_agent.replay import replay


def ticket(ticket_id, step, errors=1, attempted=False, total="50.00", requested=None,
           reason="damaged_item", approve=True, crash=False):
    return {
        "ticket_id": ticket_id,
        "order_id": f"ORD-{ticket_id}",
        "shopper_id": f"SH-{ticket_id}",
        "order_total": total,
        "refund_amount_requested": requested or total,
        "refund_reason": reason,
        "ticket_message": "Made-up test ticket",
        "recorded_error_code": "529",
        "recorded_error_type": "overloaded_error",
        "error_at_step": step,
        "consecutive_error_count": errors,
        "payment_attempted_in_original_run": str(attempted).lower(),
        "crash_after_approval": str(crash).lower(),
        "needs_human_approval": str(approve).lower(),
    }


class ReplayTest(unittest.TestCase):
    def replay(self, cases, **kwargs):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, REFUND_DATA_DIR=tmp):
            path = Path(tmp) / "tickets.csv"
            with open(path, "w", newline="") as file:
                writer = csv.DictWriter(file, cases[0])
                writer.writeheader()
                writer.writerows(cases)
            rows, folder = replay(path, **kwargs)
            with open(folder / "report.csv", newline="") as file:
                self.assertEqual(len(list(csv.DictReader(file))), len(cases))
        return {row["case"]: row for row in rows}

    def test_outcomes(self):
        rows = self.replay(
            [
                ticket("recovers", "classify_ticket", errors=2),
                ticket("gives-up", "check_order", errors=9),
                ticket("paid-first-try", "issue_refund", attempted=True),
                ticket("crashed", "issue_refund", attempted=True, crash=True),
                ticket("too-much", "decide_refund", requested="60.00"),
                ticket("partial", "approval_gate", requested="20.00"),
                ticket("declined", "notify_shopper", approve=False),
            ]
        )
        expected = {
            # outcome, attempts, payment requests, payments, emails, approvals asked, crashes
            "recovers": ("finished", 3, 1, 1, 1, 1, 0),
            "gives-up": ("waiting for a person", 4, 0, 0, 0, 0, 0),
            "paid-first-try": ("finished", 2, 2, 1, 1, 1, 0),
            "crashed": ("waiting for a person", 1, 1, 1, 0, 1, 1),
            "too-much": ("waiting for a person", 2, 0, 0, 0, 1, 0),
            "partial": ("finished", 2, 1, 1, 1, 1, 0),
            "declined": ("finished", 2, 0, 0, 1, 1, 0),
        }
        keys = [
            "outcome", "attempts", "payment_requests", "payments_made", "emails_sent",
            "times_approval_asked", "crashes",
        ]
        actual = {name: tuple(row[key] for key in keys) for name, row in rows.items()}
        self.assertEqual(actual, expected)
        self.assertIn("$20.00", rows["partial"]["side_effects"])

    def test_a_run_over_the_time_limit_is_a_hang(self):
        rows = self.replay([ticket("slow", "check_order")], time_limit=0.01)
        self.assertEqual(rows["slow"]["outcome"], "hang")


if __name__ == "__main__":
    unittest.main()
