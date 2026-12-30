import os
import tempfile
import time
import unittest
from unittest.mock import patch

from langgraph.types import Command

from refund_agent import policies, services
from refund_agent.graph import open_graph, thread_config


class PaymentPolicyTest(unittest.TestCase):
    """The pretend provider here pays on every request, so repeats would show up."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"REFUND_DATA_DIR": tmp.name}).start()
        patch("refund_agent.llm.classify", return_value="damaged").start()
        self.send = patch("refund_agent.services.send_message").start()
        self.payments = []

    def invoke(self, graph_input):
        with open_graph() as graph:
            graph.invoke(graph_input, thread_config("T1"), durability="sync")
            return graph.get_state(thread_config("T1"))

    def approve_with(self, send_payment):
        patch.object(services, "send_payment", send_payment).start()
        self.invoke(
            {
                "ticket_id": "T1",
                "order_id": "A100",
                "shopper_email": "sam@example.com",
                "message": "It arrived broken",
            }
        )
        return self.invoke(Command(resume=True))

    def check_flagged_then_settled(self, flagged):
        self.assertEqual(flagged.next, ("flag_for_human",))
        self.send.assert_not_called()
        self.assertEqual(self.invoke(Command(resume="paid")).next, ())
        self.assertEqual(self.payments, ["refund-T1"])
        self.send.assert_called_once()

    def test_failed_payment_is_not_repeated(self):
        def lost_answer(key, order_id, amount_cents):
            self.payments.append(key)
            raise ConnectionError("answer lost")

        self.check_flagged_then_settled(self.approve_with(lost_answer))

    def test_slow_payment_is_not_repeated(self):
        patch.object(policies, "PAYMENT_TIME_LIMIT", 0.1).start()

        def slow(key, order_id, amount_cents):
            time.sleep(0.4)
            self.payments.append(key)
            return key

        flagged = self.approve_with(slow)
        self.assertEqual(self.payments, [])  # We stopped waiting before it went through.
        time.sleep(0.6)
        self.check_flagged_then_settled(flagged)


if __name__ == "__main__":
    unittest.main()
