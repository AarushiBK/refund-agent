"""The payment step's failure policy: one attempt, a time limit, then a person."""

import contextvars
import threading

from langgraph.types import RetryPolicy

# Repeating a payment is only safe if the provider ignores repeated keys. Until a
# real provider is confirmed to do that, never repeat one automatically.
PAYMENT_RETRY = RetryPolicy(max_attempts=1)
PAYMENT_TIME_LIMIT = 20  # seconds


class PaymentTimeout(Exception):
    """The provider didn't answer in time. The payment may still go through."""


def call_with_limit(seconds: float, function, *args):
    """Stop waiting for a call after a time limit.

    LangGraph's own timeouts only work for async nodes. Python can't stop a running
    thread, so the call may still finish later. Treat a timeout as "unknown".
    """
    result, errors = [], []

    def work():
        try:
            result.append(function(*args))
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
    thread.start()
    thread.join(seconds)
    if errors:
        raise errors[0]
    if not result:
        raise PaymentTimeout(f"no answer after {seconds} seconds")
    return result[0]
