"""Graph wiring and the on-disk checkpointer."""

from collections.abc import Iterator
from contextlib import contextmanager

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from . import nodes, services
from .state import RefundState

NODES = {
    "classify_ticket": nodes.classify_ticket,
    "check_order": nodes.check_order,
    "decide_refund": nodes.decide_refund,
    "approval_gate": nodes.approval_gate,
    "issue_refund": nodes.issue_refund,
    "notify_shopper": nodes.notify_shopper,
}
MIDDLE_NODES = list(NODES)[1:-1]
FALLBACK_NODE = "flag_for_human"
DURING_PAYMENT = "during_payment"
FAIL_POINTS = [*MIDDLE_NODES, DURING_PAYMENT]


class DeliberateFailure(RuntimeError):
    """Raised by the --fail-at test switch."""


def crash_during_payment(state: RefundState) -> dict:
    """Reserve the order as a real payment would, then crash before saving a result."""
    if not state["approved"]:
        return nodes.issue_refund(state)
    services.claim_refund(state["ticket_id"], state["order_id"], state["amount_cents"])
    raise DeliberateFailure("crashed during payment on purpose (--fail-at)")


def after_issue_refund(state: RefundState) -> str:
    return FALLBACK_NODE if state["needs_human"] else "notify_shopper"


def after_flag_for_human(state: RefundState) -> str:
    # No refund ID means the person confirmed nothing was paid, so pay now.
    return "notify_shopper" if state["refund_id"] else "issue_refund"


def failing_node(name: str):
    def fail(state: RefundState) -> dict:
        raise DeliberateFailure(f"{name} failed on purpose (--fail-at)")

    return fail


def build_graph(checkpointer, fail_at: str | None = None):
    """Build the graph. fail_at names a point where it should fail on purpose."""
    steps = dict(NODES)
    if fail_at is not None:
        if fail_at not in FAIL_POINTS:
            raise ValueError(f"fail_at must be one of {FAIL_POINTS}")
        if fail_at == DURING_PAYMENT:
            steps["issue_refund"] = crash_during_payment
        else:
            steps[fail_at] = failing_node(fail_at)
    builder = StateGraph(RefundState)
    notify_shopper = steps.pop("notify_shopper")
    builder.add_sequence(list(steps.items()))
    builder.add_node("notify_shopper", notify_shopper)
    builder.add_node(FALLBACK_NODE, nodes.flag_for_human)
    builder.add_conditional_edges(
        "issue_refund", after_issue_refund, [FALLBACK_NODE, "notify_shopper"]
    )
    builder.add_conditional_edges(
        FALLBACK_NODE, after_flag_for_human, ["issue_refund", "notify_shopper"]
    )
    builder.add_edge(START, "classify_ticket")
    builder.add_edge("notify_shopper", END)
    return builder.compile(checkpointer=checkpointer)


@contextmanager
def open_graph(fail_at: str | None = None) -> Iterator:
    path = services.data_dir() / "checkpoints.sqlite"
    with SqliteSaver.from_conn_string(str(path)) as checkpointer:
        yield build_graph(checkpointer, fail_at)


def thread_config(ticket_id: str) -> dict:
    return {"configurable": {"thread_id": ticket_id}}
