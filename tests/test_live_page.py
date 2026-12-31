import base64
import contextlib
import csv
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live_page import agent, tickets
from live_page.app import create_app
from refund_agent import llm, services

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "test-password-123"


def row(ticket_id, total="50.00", requested=None, reason="damaged_item"):
    return {
        "ticket_id": ticket_id,
        "order_id": f"ORD-{ticket_id}",
        "shopper_id": f"SH-{ticket_id}",
        "order_total": total,
        "refund_amount_requested": requested or total,
        "refund_reason": reason,
        "ticket_message": "Made-up test ticket",
    }


ROWS = [row("T1"), row("T2", requested="20.00"), row("TOO-MUCH", requested="60.00")]


class LivePageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.folder = Path(tmp.name)
        self.file = self.folder / "tickets.csv"
        with open(self.file, "w", newline="") as file:
            writer = csv.DictWriter(file, ROWS[0])
            writer.writeheader()
            writer.writerows(ROWS)
        self.env = {
            "APP_PASSWORD": PASSWORD,
            "TICKETS_FILE": str(self.file),
            "REFUND_DATA_DIR": str(self.folder / "data"),
        }
        patch.dict(os.environ, self.env).start()
        patch.object(tickets, "LIVE_CHECK_FINGERPRINT", tickets.fingerprint(ROWS)).start()
        self.model = patch.object(agent, "_classify", return_value="damaged").start()
        # The page swaps these on startup; patching restores them after each test.
        for module, name in [
            (llm, "classify"), (services, "get_order"),
            (services, "send_message"), (services, "create_refund"),
        ]:
            patch.object(module, name, getattr(module, name)).start()
        self.payments = []
        real = services.send_payment

        def pay(*args):
            self.payments.append(args)
            return real(*args)

        patch.object(services, "send_payment", pay).start()
        self.client = self.new_client()

    def new_client(self):
        client = create_app().test_client()
        client.environ_base["HTTP_AUTHORIZATION"] = (
            "Basic " + base64.b64encode(f"me:{PASSWORD}".encode()).decode()
        )
        return client

    def html(self, client=None):
        return (client or self.client).get("/").get_data(as_text=True)

    def start(self):
        self.client.post("/start", data=self.form())
        deadline = time.time() + 20
        while "The agent is working" in self.html():
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)

    def form(self, ticket_id=None, client=None):
        """The hidden fields of a ticket's form, as a browser would send them."""
        html = self.html(client)
        fields = {"token": re.search(r'name="token" value="(\w+)"', html).group(1)}
        if ticket_id:
            form = html.split(f'action="/tickets/{ticket_id}/')[1]
            fields["checkpoint"] = re.search(r'name="checkpoint" value="([\w-]+)"', form).group(1)
        return fields

    def ledger(self):
        path = self.folder / "data" / "refunds.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT ticket_id, amount_cents, refund_id FROM refunds").fetchall()

    def test_agent_is_the_approved_version(self):
        agent.check_version()
        with patch.object(agent, "APPROVED_FINGERPRINT", "other"), self.assertRaises(RuntimeError):
            create_app()

    def test_only_the_approved_file_loads(self):
        self.file.write_text(self.file.read_text().replace("T2", "T9"))
        html = self.html(self.new_client())
        self.assertIn("No tickets loaded", html)
        self.assertNotIn("T1", html)

    def test_password_and_form_token_are_required(self):
        self.start()
        form = self.form("T1")
        stranger = create_app().test_client()
        self.assertEqual(stranger.get("/sign-in").status_code, 401)
        self.assertEqual(self.client.get("/sign-in").status_code, 303)
        actions = ["approve", "reject", "approve-and-crash", "resume", "paid", "not-paid", "category"]
        for path in ["/start", "/"] + [f"/tickets/T1/{action}" for action in actions]:
            self.assertEqual(stranger.post(path, data=form).status_code, 401, path)
        self.assertEqual(stranger.get("/healthz").status_code, 200)
        del form["token"]
        self.assertEqual(self.client.post("/tickets/T1/approve", data=form).status_code, 403)
        self.assertEqual(self.client.get("/tickets/T1/approve").status_code, 405)
        self.assertEqual(self.payments, [])

    def test_visitors_can_look_but_not_act_or_see_shopper_details(self):
        stranger = create_app().test_client()
        private = ["SH-T", "SH-TOO", "ORD-T", "Made-up test ticket", "<form", "<button", 'name="token"']
        self.assertNotIn("<form", self.html(stranger))  # Before the run.
        self.start()
        before = self.html(stranger)
        self.client.post("/tickets/T1/approve", data=self.form("T1"))
        with patch.object(services, "send_payment", side_effect=ConnectionError):
            self.client.post("/tickets/T2/approve", data=self.form("T2"))
        after = self.html(stranger)
        for text in ["$50.00", "$20.00", "v1.0.0", "<code>approval_gate</code>", "Sign in"]:
            self.assertIn(text, before)
        for text in ["refund-T1", "payment unclear", "hidden from visitors"]:
            self.assertIn(text, after)
        for text in private:
            self.assertNotIn(text, before)
            self.assertNotIn(text, after)
        self.assertIn("We have refunded $50.00 for order ORD-T1", self.html())
        wrong = {"Authorization": "Basic " + base64.b64encode(b"me:wrong").decode()}
        self.assertNotIn("<form", stranger.get("/", headers=wrong).get_data(as_text=True))

    def test_no_payment_before_approve(self):
        self.html()
        self.model.assert_not_called()  # Opening the page runs nothing.
        self.start()
        html = self.html()
        for text in ["v1.0.0", "SH-T1", "$50.00", "Approve $20.00", "<code>approval_gate</code>"]:
            self.assertIn(text, html)
        self.assertEqual(self.payments, [])
        self.assertIn("No payments yet", html)

        self.client.post("/tickets/T1/approve", data=self.form("T1"))
        self.assertEqual(self.ledger(), [("T1", 5000, "refund-T1")])
        self.client.post("/tickets/T2/reject", data=self.form("T2"))
        self.assertEqual([args[0] for args in self.payments], ["refund-T1"])

    def test_asking_for_more_than_the_total_is_declined(self):
        self.start()
        html = self.html()
        self.assertIn("asked for $60.00, but the order total is $50.00", html)
        self.assertNotIn("/tickets/TOO-MUCH/", html)
        form = {**self.form("T1")}
        self.assertEqual(self.client.post("/tickets/TOO-MUCH/approve", data=form).status_code, 404)
        self.assertEqual(self.model.call_count, 2)

    def test_clicking_approve_many_times_pays_once(self):
        self.start()
        form = self.form("T1")
        clients = [self.new_client() for _ in range(5)]
        threads = [
            threading.Thread(target=c.post, args=("/tickets/T1/approve",), kwargs={"data": form})
            for c in [self.client] * 3 + clients
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.payments), 1)
        self.assertEqual(self.ledger(), [("T1", 5000, "refund-T1")])

    def test_model_failure_can_be_resumed_and_its_text_is_not_saved(self):
        self.model.side_effect = ValueError("secret-canary")
        self.start()
        self.assertIn("The model call failed (ValueError)", self.html())
        for path in (self.folder / "data").iterdir():
            self.assertNotIn(b"secret-canary", path.read_bytes())
        self.model.side_effect = None
        self.client.post("/tickets/T1/resume", data=self.form("T1"))
        self.assertIn("Approve $50.00", self.html())

    def test_unclear_payment_is_settled_by_a_person(self):
        self.start()
        with patch.object(services, "send_payment", side_effect=ConnectionError) as pay:
            self.client.post("/tickets/T1/approve", data=self.form("T1"))
            pay.assert_called_once()
        self.assertIn("payment unclear", self.html())
        self.client.post("/tickets/T1/paid", data=self.form("T1"))
        self.assertEqual(self.payments, [])
        self.assertEqual(self.ledger(), [("T1", 5000, "refund-T1")])

    def test_crash_after_payment_resumes_without_paying_again(self):
        self.start()
        form = self.form("T1")
        code = f"""
import time
from live_page import agent, tickets
from live_page.app import create_app
tickets.LIVE_CHECK_FINGERPRINT = {tickets.LIVE_CHECK_FINGERPRINT!r}
agent.CRASH_DELAY = 0
create_app().test_client().post(
    "/tickets/T1/approve-and-crash", data={form!r}, auth=("me", {PASSWORD!r})
)
time.sleep(30)
"""
        killed = subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, env={**os.environ, **self.env},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
        restarted = self.new_client()
        html = self.html(restarted)
        self.assertIn("It stopped at <code>issue_refund</code>", html)
        self.assertNotIn("/tickets/T1/approve", html)  # Not asked again.
        self.assertIn("Crash (simulated)", html)
        self.assertNotIn("<b>Resume</b>", html)
        paid = [("T1", 5000, "refund-T1")]
        self.assertEqual(self.ledger(), paid)  # Paid by the killed process.
        for _ in range(2):
            restarted.post("/tickets/T1/resume", data=self.form(client=restarted))
        self.assertEqual(self.payments, [])  # This process never sent a payment.
        self.assertEqual(self.ledger(), paid)
        html = self.html(restarted)
        lines = ["Crash (simulated)", "<b>Resume</b>", "Payment skipped", "We have refunded $50.00"]
        positions = [html.index(line) for line in lines]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual([html.count(line) for line in lines], [1, 1, 1, 1])


if __name__ == "__main__":
    unittest.main()
