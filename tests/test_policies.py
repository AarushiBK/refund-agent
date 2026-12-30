import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
import openai
from langgraph.types import Command

from refund_agent import policies, services
from refund_agent.graph import open_graph, thread_config
from refund_agent.policies import POLICIES, ToolTimeout, is_worth_retrying


def http_error(status):
    error = Exception(f"HTTP {status}")
    error.status_code = status
    return error


class PolicyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"REFUND_DATA_DIR": tmp.name}).start()
        self.classify = patch("refund_agent.llm.classify", return_value="damaged").start()
        no_waits = {step: policy._replace(first_wait=0) for step, policy in POLICIES.items()}
        patch.dict(policies.POLICIES, no_waits).start()

    def invoke(self, graph_input):
        with open_graph() as graph:
            graph.invoke(graph_input, thread_config("T1"), durability="sync")
            return graph.get_state(thread_config("T1"))

    def start(self):
        return self.invoke(
            {
                "ticket_id": "T1",
                "order_id": "A100",
                "shopper_email": "sam@example.com",
                "message": "It arrived broken",
            }
        )

    def actions(self):
        """What the pretend providers did, as {key: number of requests}. One row = done once."""
        conn = sqlite3.connect(services.data_dir() / "simulated_provider.sqlite")
        try:
            return dict(conn.execute("SELECT key, requests FROM actions"))
        finally:
            conn.close()

    def lose_answers(self, name, times, error=None):
        """Make a service do its work but fail to answer the first few times."""
        real, calls = getattr(services, name), []

        def flaky(*args):
            calls.append(args)
            result = real(*args)
            if len(calls) <= times:
                raise error or http_error(503)
            return result

        patch.object(services, name, flaky).start()
        return calls

    def test_which_errors_are_worth_retrying(self):
        request = httpx.Request("POST", "https://example.com")
        for error in [
            ToolTimeout(), TimeoutError(), ConnectionError(), openai.APITimeoutError(request),
            sqlite3.OperationalError("database is locked"),
            *(http_error(status) for status in (408, 429, 500, 503, 529)),
        ]:
            self.assertTrue(is_worth_retrying(error), error)
        for error in [
            ValueError(), KeyError(), RuntimeError("Environment variable X is not set"),
            sqlite3.OperationalError("no such table"),
            *(http_error(status) for status in (400, 401, 403, 404)),
        ]:
            self.assertFalse(is_worth_retrying(error), error)

    def test_temporary_error_recovers_without_a_person(self):
        self.classify.side_effect = [http_error(529), http_error(500), "damaged"]
        self.assertEqual(self.start().next, ("approval_gate",))
        self.assertEqual(self.classify.call_count, 3)

    def test_gives_up_after_the_last_attempt_then_a_person_retries(self):
        self.classify.side_effect = http_error(529)
        stopped = self.start()
        self.assertEqual(stopped.next, ("hand_to_person",))
        self.assertEqual(self.classify.call_count, POLICIES["classify_ticket"].attempts)
        self.classify.side_effect = None
        self.assertEqual(self.invoke(Command(resume="retry")).next, ("approval_gate",))

    def test_wrong_key_is_tried_once_and_the_key_is_not_saved(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "secret-canary"}):
            error = http_error(401)
            error.args = ("bad key secret-canary",)
            self.classify.side_effect = error
            stopped = self.start()
        self.assertEqual(stopped.next, ("hand_to_person",))
        self.classify.assert_called_once()
        self.assertEqual(stopped.values["failure"], "ServiceError: Exception: bad key [hidden]")
        for path in services.data_dir().iterdir():
            self.assertNotIn(b"secret-canary", path.read_bytes(), path.name)
        closed = self.invoke(Command(resume="close"))
        self.assertEqual(closed.next, ())
        self.assertTrue(closed.values["closed"])

    def test_payment_retries_use_one_key_and_pay_once(self):
        calls = self.lose_answers("send_payment", times=2)
        self.start()
        done = self.invoke(Command(resume=True))
        self.assertEqual(done.values["refund_id"], "refund-T1")
        self.assertEqual({args[0] for args in calls}, {"refund-T1"})
        self.assertEqual(self.actions(), {"refund-T1": 3, "notify-T1": 1})

    def test_payment_that_keeps_failing_goes_to_a_person_and_stays_at_one(self):
        calls = self.lose_answers("send_payment", times=99)
        self.start()
        self.assertEqual(self.invoke(Command(resume=True)).next, ("flag_for_human",))
        self.assertEqual(len(calls), POLICIES["issue_refund"].attempts)
        done = self.invoke(Command(resume="paid"))
        self.assertEqual(done.next, ())
        self.assertEqual(self.actions(), {"refund-T1": 3, "notify-T1": 1})

    def test_slow_payment_times_out_and_still_pays_once(self):
        patch.dict(
            policies.POLICIES,
            {"issue_refund": policies.POLICIES["issue_refund"]._replace(time_limit=0.2)},
        ).start()
        real, calls = services.send_payment, []

        def slow_once(*args):
            calls.append(args)
            if len(calls) == 1:
                time.sleep(0.5)  # Finishes after we have stopped waiting.
            return real(*args)

        patch.object(services, "send_payment", slow_once).start()
        self.start()
        started = time.perf_counter()
        done = self.invoke(Command(resume=True))
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertEqual(done.values["refund_id"], "refund-T1")
        time.sleep(0.6)  # Let the slow call land.
        self.assertEqual(self.actions(), {"refund-T1": 2, "notify-T1": 1})

    def test_message_is_sent_once_even_if_the_step_runs_again(self):
        self.lose_answers("send_message", times=2)
        self.start()
        self.invoke(Command(resume=True))
        services.notify_once("T1", "sam@example.com", "again")
        self.assertEqual(self.actions(), {"refund-T1": 1, "notify-T1": 3})


if __name__ == "__main__":
    unittest.main()
