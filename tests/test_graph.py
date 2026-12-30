import os
import tempfile
import unittest
from unittest.mock import patch

from langgraph.types import Command

from refund_agent.graph import open_graph, thread_config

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

    def invoke(self, ticket_id, graph_input):
        # Reopens the database each time, as separate CLI runs do.
        with open_graph() as graph:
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
        self.assertEqual(edges, set(zip(path, path[1:])))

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


if __name__ == "__main__":
    unittest.main()
