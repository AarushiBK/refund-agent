"""Graph wiring and the on-disk checkpointer."""

from collections.abc import Iterator
from contextlib import contextmanager

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from . import nodes, services
from .state import RefundState


def build_graph(checkpointer):
    builder = StateGraph(RefundState)
    builder.add_sequence(
        [
            nodes.classify_ticket,
            nodes.check_order,
            nodes.decide_refund,
            nodes.approval_gate,
            nodes.issue_refund,
            nodes.notify_shopper,
        ]
    )
    builder.add_edge(START, "classify_ticket")
    builder.add_edge("notify_shopper", END)
    return builder.compile(checkpointer=checkpointer)


@contextmanager
def open_graph() -> Iterator:
    path = services.data_dir() / "checkpoints.sqlite"
    with SqliteSaver.from_conn_string(str(path)) as checkpointer:
        yield build_graph(checkpointer)


def thread_config(ticket_id: str) -> dict:
    return {"configurable": {"thread_id": ticket_id}}
