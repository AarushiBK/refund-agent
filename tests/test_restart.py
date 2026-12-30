import contextlib
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Runs the real command line with a fake model. Every payment sent is logged to a
# file, because the ledger alone can't show a second payment for the same order.
CLI = """
import os, signal
from refund_agent import llm, services
from refund_agent.__main__ import main

llm.classify = lambda message: "damaged"
send_payment = services.send_payment

def logged_payment(key, order_id, amount_cents):
    with open(services.data_dir() / "payments.log", "a") as log:
        log.write(key + "\\n")
    return send_payment(key, order_id, amount_cents)

services.send_payment = logged_payment
if os.environ.get("KILL_AFTER_APPROVAL"):
    # First thing issue_refund does for an approved ticket.
    services.create_refund = lambda *args: os.kill(os.getpid(), signal.SIGKILL)
main()
"""


class RestartTest(unittest.TestCase):
    def test_restart_after_approval_pays_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)

            def cli(*args, **env):
                return subprocess.run(
                    [sys.executable, "-c", CLI, *args],
                    cwd=ROOT,
                    env={**os.environ, "REFUND_DATA_DIR": tmp, **env},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )

            def ledger():
                with contextlib.closing(sqlite3.connect(data / "refunds.sqlite")) as conn:
                    return conn.execute(
                        "SELECT order_id, ticket_id, amount_cents, refund_id FROM refunds"
                    ).fetchall()

            started = cli(
                "start", "T1", "--order-id", "A100",
                "--email", "sam@example.com", "--message", "It arrived broken",
            )
            self.assertIn("refund needs approval", started.stdout, started.stderr)

            killed = cli("approve", "T1", KILL_AFTER_APPROVAL="1")
            self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
            self.assertEqual(ledger(), [])
            self.assertFalse((data / "payments.log").exists())

            restarted = cli("retry", "T1")
            self.assertEqual(restarted.returncode, 0, restarted.stderr)
            self.assertNotIn("approval", restarted.stdout)  # Not asked again.
            self.assertIn("Finished. Refund: refund-T1", restarted.stdout)

            again = cli("retry", "T1")  # Nothing left to run.
            self.assertNotEqual(again.returncode, 0)

            self.assertEqual(ledger(), [("A100", "T1", 4500, "refund-T1")])
            self.assertEqual((data / "payments.log").read_text().split(), ["refund-T1"])


if __name__ == "__main__":
    unittest.main()
