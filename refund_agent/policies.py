"""How each step deals with failure: attempts, waits, time limits, and what to retry."""

import contextvars
import os
import sqlite3
import threading
from typing import NamedTuple

import openai
from langgraph.types import RetryPolicy


class StepPolicy(NamedTuple):
    attempts: int  # including the first
    first_wait: float  # seconds; doubles after each failure, plus up to 1s of jitter
    time_limit: float | None  # seconds per call to the outside service


POLICIES = {
    # The model is often busy for a few seconds, and asking again is harmless.
    "classify_ticket": StepPolicy(attempts=4, first_wait=1, time_limit=30),
    # A read-only lookup that should be quick.
    "check_order": StepPolicy(attempts=4, first_wait=0.5, time_limit=10),
    # These two call no outside service, so there is little to wait for.
    "decide_refund": StepPolicy(attempts=3, first_wait=0.5, time_limit=None),
    "approval_gate": StepPolicy(attempts=3, first_wait=0.5, time_limit=None),
    # Money: few tries, longer waits. Every try sends the same payment key.
    "issue_refund": StepPolicy(attempts=3, first_wait=2, time_limit=20),
    # The refund is already paid by now, so try hardest to tell the shopper.
    "notify_shopper": StepPolicy(attempts=5, first_wait=1, time_limit=15),
}


class ToolTimeout(Exception):
    """An outside service took too long. It may still have done the work."""


class ServiceError(Exception):
    """Replaces an error whose text contained the API key."""

    def __init__(self, text: str, temporary: bool):
        super().__init__(text)
        self.temporary = temporary


def without_key(error: BaseException) -> BaseException:
    """LangGraph saves error text to disk, so the API key must never be in it."""
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key or key not in f"{error!r} {error}":
        return error
    text = f"{type(error).__name__}: {error}".replace(key, "[hidden]")
    return ServiceError(text, is_worth_retrying(error))


def is_worth_retrying(error: Exception) -> bool:
    """True for problems that can clear up by themselves.

    A wrong key, a bad request or a bug fails the same way every time, so it isn't.
    """
    if isinstance(error, ServiceError):
        return error.temporary
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        return status in (408, 429) or status >= 500
    if isinstance(error, sqlite3.OperationalError):
        return "locked" in str(error)
    return isinstance(
        error, (ToolTimeout, TimeoutError, ConnectionError, openai.APIConnectionError)
    )


def retry_policy(step: str) -> RetryPolicy:
    policy = POLICIES[step]
    return RetryPolicy(
        max_attempts=policy.attempts,
        initial_interval=policy.first_wait,
        backoff_factor=2,
        max_interval=30,
        jitter=policy.first_wait > 0,
        retry_on=is_worth_retrying,
    )


def call_with_limit(step: str, function, *args):
    """Call an outside service, giving up on the wait after the step's time limit.

    LangGraph's own timeouts only work for async nodes. Python can't stop a running
    thread, so a slow call may still finish later: anything that acts on the world
    must therefore carry a key that makes repeating it harmless.
    """
    limit = POLICIES[step].time_limit
    result, errors = [], []

    def work():
        try:
            result.append(function(*args))
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
    thread.start()
    thread.join(limit)
    if errors:
        raise without_key(errors[0])
    if not result:
        raise ToolTimeout(f"{step}: no answer after {limit} seconds")
    return result[0]
