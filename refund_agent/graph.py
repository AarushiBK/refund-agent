"""Graph wiring and the on-disk checkpointer."""

from collections.abc import Iterator
from contextlib import contextmanager

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from . import nodes, services
from .policies import retry_policy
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
# Steps that only some tickets visit, and the main step each one follows.
SIDE_NODES = {"review_category": "classify_ticket", "flag_for_human": "issue_refund"}
GIVE_UP_NODE = "hand_to_person"  # Can follow any step except issue_refund.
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


def after_classify_ticket(state: RefundState) -> str:
    return "review_category" if state["category"] == "not_a_refund_request" else "check_order"


def after_issue_refund(state: RefundState) -> str:
    return "flag_for_human" if state["needs_human"] else "notify_shopper"


def after_flag_for_human(state: RefundState) -> str:
    # No refund ID means the person confirmed nothing was paid, so pay now.
    return "notify_shopper" if state["refund_id"] else "issue_refund"


def after_hand_to_person(state: RefundState) -> str:
    return END if state["closed"] else state["failed_step"]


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
    steps["review_category"] = nodes.review_category
    steps["flag_for_human"] = nodes.flag_for_human
    steps[GIVE_UP_NODE] = nodes.hand_to_person
    # --fail-at stands for the program crashing, which no policy can catch.
    crashing = "issue_refund" if fail_at == DURING_PAYMENT else fail_at

    builder = StateGraph(RefundState)
    for name, node in steps.items():
        if name in NODES and name != crashing:
            builder.add_node(
                name, node, retry_policy=retry_policy(name), error_handler=nodes.give_up
            )
        else:
            builder.add_node(name, node)
    builder.add_edge(START, "classify_ticket")
    builder.add_conditional_edges(
        "classify_ticket", after_classify_ticket, ["review_category", "check_order"]
    )
    builder.add_edge("review_category", "check_order")
    builder.add_edge("check_order", "decide_refund")
    builder.add_edge("decide_refund", "approval_gate")
    builder.add_edge("approval_gate", "issue_refund")
    builder.add_conditional_edges(
        "issue_refund", after_issue_refund, ["flag_for_human", "notify_shopper"]
    )
    builder.add_conditional_edges(
        "flag_for_human", after_flag_for_human, ["issue_refund", "notify_shopper"]
    )
    builder.add_conditional_edges(
        GIVE_UP_NODE, after_hand_to_person, [*(n for n in NODES if n != "issue_refund"), END]
    )
    builder.add_edge("notify_shopper", END)
    return builder.compile(checkpointer=checkpointer)


@contextmanager
def open_graph(fail_at: str | None = None) -> Iterator:
    path = services.data_dir() / "checkpoints.sqlite"
    with SqliteSaver.from_conn_string(str(path)) as checkpointer:
        yield build_graph(checkpointer, fail_at)


def ticket_ids(graph) -> list[str]:
    checkpoints = graph.checkpointer.list(None)
    return sorted({c.config["configurable"]["thread_id"] for c in checkpoints})


def thread_config(ticket_id: str) -> dict:
    return {"configurable": {"thread_id": ticket_id}}
