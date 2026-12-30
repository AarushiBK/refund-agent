import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from langgraph.types import Command

from refund_agent import nodes, services
from refund_agent.__main__ import show_waiting
from refund_agent.graph import MIDDLE_NODES, DeliberateFailure, open_graph, thread_config

NODES = [
    "classify_ticket",
    "check_order",
    "decide_refund",
    "approval_gate",
    "issue_refund",
    "notify_shopper",
]


class RefundGraphTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.classify = patch("refund_agent.llm.classify", return_value="damaged").start()
        self.send = patch("refund_agent.services.send_message").start()
        patch.dict(os.environ, {"REFUND_DATA_DIR": tmp.name}).start()
        self.addCleanup(patch.stopall)

    def invoke(self, ticket_id, graph_input, fail_at=None):
        # Reopens the database each time, as separate CLI runs do.
        with open_graph(fail_at) as graph:
            graph.invoke(graph_input, thread_config(ticket_id), durability="sync")
            return graph.get_state(thread_config(ticket_id))

    def start(self, ticket_id="T1", order_id="A100", email="sam@example.com"):
        return self.invoke(
            ticket_id,
            {
                "ticket_id": ticket_id,
                "order_id": order_id,
                "shopper_email": email,
                "message": "It arrived broken",
            },
        )

    def test_nodes_run_in_order(self):
        with open_graph() as graph:
            edges = {(e.source, e.target) for e in graph.get_graph().edges}
        path = ["__start__", *NODES, "__end__"]
        side_steps = {
            ("classify_ticket", "review_category"),
            ("review_category", "check_order"),
            ("issue_refund", "flag_for_human"),
            ("flag_for_human", "issue_refund"),
            ("flag_for_human", "notify_shopper"),
        }
        self.assertEqual(edges, set(zip(path, path[1:])) | side_steps)

    def test_approval_survives_reopening_the_database(self):
        self.assertEqual(self.start().next, ("approval_gate",))
        self.send.assert_not_called()
        done = self.invoke("T1", Command(resume=True))
        self.assertEqual(done.next, ())
        self.assertEqual(done.values["refund_id"], "refund-T1")
        self.classify.assert_called_once()
        self.send.assert_called_once()

    def test_rejection_issues_nothing(self):
        self.start()
        self.assertIsNone(self.invoke("T1", Command(resume=False)).values["refund_id"])

    def test_denials_skip_the_pause(self):
        for ticket_id, order_id, email in [
            ("late", "A101", "kim@example.com"),
            ("undelivered", "A102", "lee@example.com"),
            ("wrong-email", "A100", "kim@example.com"),
            ("missing", "nope", "sam@example.com"),
        ]:
            with self.subTest(ticket_id):
                done = self.start(ticket_id, order_id, email)
                self.assertEqual(done.next, ())
                self.assertIsNone(done.values["refund_id"])

    def test_two_tickets_cannot_refund_one_order(self):
        self.start("T1")
        self.start("T2")
        self.assertIsNotNone(self.invoke("T1", Command(resume=True)).values["refund_id"])
        self.assertIsNone(self.invoke("T2", Command(resume=True)).values["refund_id"])

    def test_retry_after_failed_notification(self):
        self.start()
        self.send.side_effect = ConnectionError
        with self.assertRaises(ConnectionError):
            self.invoke("T1", Command(resume=True))
        self.send.side_effect = None
        done = self.invoke("T1", None)
        self.assertEqual(done.next, ())
        self.assertEqual(done.values["refund_id"], "refund-T1")

    def test_fail_at_stops_at_that_step_and_can_be_retried(self):
        for fail_at in MIDDLE_NODES:
            with self.subTest(fail_at):
                ticket_id = f"fail-{fail_at}"
                with patch("refund_agent.services.create_refund", return_value="r1") as refund:
                    if fail_at == "issue_refund":
                        self.start(ticket_id)
                        graph_input = Command(resume=True)
                    else:
                        graph_input = {
                            "ticket_id": ticket_id,
                            "order_id": "A100",
                            "shopper_email": "sam@example.com",
                            "message": "It arrived broken",
                        }
                    with self.assertRaises(DeliberateFailure):
                        self.invoke(ticket_id, graph_input, fail_at)
                    with open_graph() as graph:
                        stopped = graph.get_state(thread_config(ticket_id))
                    self.assertEqual(stopped.next, (fail_at,))
                    refund.assert_not_called()

                    done = self.invoke(ticket_id, None)
                    if done.interrupts:
                        done = self.invoke(ticket_id, Command(resume=True))
                    self.assertEqual(done.next, ())
                    refund.assert_called_once()

    def approved_state(self, ticket_id="T1"):
        return {"approved": True, "ticket_id": ticket_id, "order_id": "A100", "amount_cents": 4500}

    def test_crash_after_paid_flag_does_not_pay_again(self):
        # The flag was saved but the graph's checkpoint wasn't, so the node runs twice.
        with patch("refund_agent.services.send_payment", return_value="r1") as pay:
            first = nodes.issue_refund(self.approved_state())
            second = nodes.issue_refund(self.approved_state())
        self.assertEqual(first, second)
        pay.assert_called_once()

    def flag_ticket(self):
        """Crash T1 mid-payment, then retry it."""
        self.start()
        with self.assertRaises(DeliberateFailure):
            self.invoke("T1", Command(resume=True), "during_payment")
        with patch("refund_agent.services.send_payment") as pay:
            flagged = self.invoke("T1", None)
        pay.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(flagged.next, ("flag_for_human",))
        self.assertTrue(flagged.interrupts)

    def test_unclear_payment_confirmed_paid(self):
        self.flag_ticket()
        with patch("refund_agent.services.send_payment") as pay:
            done = self.invoke("T1", Command(resume="paid"))
        pay.assert_not_called()
        self.assertEqual(done.next, ())
        self.assertEqual(done.values["refund_id"], "refund-T1")
        self.assertTrue(services.get_order("A100")["refunded"])

    def test_unclear_payment_confirmed_not_paid(self):
        self.flag_ticket()
        with patch("refund_agent.services.send_payment", return_value="r1") as pay:
            done = self.invoke("T1", Command(resume="not_paid"))
        pay.assert_called_once()
        self.assertEqual(done.next, ())
        self.assertEqual(done.values["refund_id"], "r1")

    def test_unclear_payment_ignores_other_answers(self):
        self.flag_ticket()
        self.assertEqual(self.invoke("T1", Command(resume=True)).next, ("flag_for_human",))

    def test_unclear_payment_blocks_other_tickets(self):
        self.flag_ticket()
        self.start("T2")
        self.assertIsNone(self.invoke("T2", Command(resume=True)).values["refund_id"])

    def test_person_corrects_a_missed_refund_request(self):
        self.classify.return_value = "not_a_refund_request"
        self.assertEqual(self.start().next, ("review_category",))
        self.send.assert_not_called()
        # The corrected ticket still needs approval before any money moves.
        corrected = self.invoke("T1", Command(resume="damaged"))
        self.assertEqual(corrected.next, ("approval_gate",))
        self.assertEqual(corrected.values["category"], "damaged")

    def test_person_confirms_it_is_not_a_refund_request(self):
        self.classify.return_value = "not_a_refund_request"
        self.start()
        self.assertEqual(self.invoke("T1", Command(resume=True)).next, ("review_category",))
        done = self.invoke("T1", Command(resume="not_a_refund_request"))
        self.assertEqual(done.next, ())
        self.assertIsNone(done.values["refund_id"])
        self.send.assert_called_once()

    def waiting(self):
        output = io.StringIO()
        with open_graph() as graph, contextlib.redirect_stdout(output):
            show_waiting(graph)
        return output.getvalue()

    def test_waiting_lists_only_unfinished_tickets(self):
        self.assertIn("No tickets", self.waiting())
        self.flag_ticket()
        self.start("finished", "A101", "kim@example.com")
        self.start("approval")
        self.classify.return_value = "not_a_refund_request"
        self.start("category")
        with self.assertRaises(DeliberateFailure):
            self.invoke("category", Command(resume="damaged"), "check_order")
        self.start("category2")
        output = self.waiting()
        self.assertNotIn("finished", output)
        for line in [
            "T1: payment unclear",
            "approval: refund needs approval",
            "category: stopped before check_order",
            "category2: category needs checking",
        ]:
            self.assertIn(line, output)

    def test_refunds_from_an_older_database_stay_paid(self):
        conn = sqlite3.connect(services.data_dir() / "refunds.sqlite")
        conn.execute(
            "CREATE TABLE refunds (order_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, "
            "amount_cents INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO refunds VALUES ('A100', 'T1', 4500)")
        conn.commit()
        conn.close()
        with patch("refund_agent.services.send_payment") as pay:
            self.assertEqual(services.create_refund("T1", "A100", 4500), "refund-T1")
        pay.assert_not_called()
        self.assertTrue(services.get_order("A100")["refunded"])


if __name__ == "__main__":
    unittest.main()
