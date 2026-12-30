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


class DeliberateFailure(RuntimeError):
    """Raised by the --fail-at test switch."""


def failing_node(name: str):
    def fail(state: RefundState) -> dict:
        raise DeliberateFailure(f"{name} failed on purpose (--fail-at)")

    return fail


def build_graph(checkpointer, fail_at: str | None = None):
    """Build the graph. fail_at names a node to replace with one that raises."""
    steps = dict(NODES)
    if fail_at is not None:
        if fail_at not in MIDDLE_NODES:
            raise ValueError(f"fail_at must be one of {MIDDLE_NODES}")
        steps[fail_at] = failing_node(fail_at)
    builder = StateGraph(RefundState)
    builder.add_sequence(list(steps.items()))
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
