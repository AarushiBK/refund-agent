"""Runs the approved agent, unchanged, for the page."""

import hashlib
import logging
import os
import signal
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from langgraph.types import Command

import refund_agent
from refund_agent import llm, services
from refund_agent.graph import open_graph, thread_config
from refund_agent.policies import PaymentTimeout, call_with_limit

from .tickets import Ticket

AGENT_VERSION = "v1.0.0"
# Fingerprint of refund_agent/ at the v1.0.0 tag.
APPROVED_FINGERPRINT = "4b0e672f1f20958ab49f899c0ee6ae6b1df7291e556ae4fa45b1989d8ef515d7"
MODEL_TIME_LIMIT = 90  # seconds

log = logging.getLogger(__name__)
_classify = llm.classify
_create_refund = services.create_refund
CRASH_DELAY = 3  # seconds, so the browser gets its answer before the program dies


def agent_fingerprint() -> str:
    folder = Path(refund_agent.__file__).parent
    digest = hashlib.sha256()
    for path in sorted([*folder.glob("*.py"), *folder.glob("*.json")]):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def check_version() -> None:
    if agent_fingerprint() != APPROVED_FINGERPRINT:
        raise RuntimeError(f"refund_agent/ is not the approved {AGENT_VERSION}")


def classify(message: str) -> str:
    """v1.0.0 saves error text to disk, so pass on only the error's type, not its text."""
    try:
        return call_with_limit(MODEL_TIME_LIMIT, _classify, message)
    except PaymentTimeout:
        problem = "The model took too long to answer"
    except Exception as error:
        status = getattr(error, "status_code", None)
        problem = f"The model call failed ({type(error).__name__}{f' {status}' if status else ''})"
    raise RuntimeError(problem)


class Runner:
    def __init__(self, tickets: list[Ticket]):
        self.tickets = {ticket.ticket_id: ticket for ticket in tickets}
        self._locks = {ticket_id: threading.Lock() for ticket_id in self.tickets}
        self._starting = threading.Lock()
        orders = {ticket.order_id: ticket.order for ticket in tickets}

        def get_order(order_id: str) -> dict | None:
            order = orders.get(order_id)
            return order and {**order, "refunded": services.refund_status(order_id) == "paid"}

        self._crash_on = None

        def create_refund(ticket_id: str, order_id: str, amount_cents: int) -> str:
            """v1.0.0's create_refund, plus trace lines and the simulated crash."""
            already_paid = services.refund_status(order_id) == "paid"
            refund_id = _create_refund(ticket_id, order_id, amount_cents)
            if already_paid:
                record(ticket_id, "skipped", f"{refund_id} is already in the ledger, so nothing was paid")
            if ticket_id == self._crash_on:
                # The ledger is written, but LangGraph only saves the checkpoint
                # once issue_refund returns, which it never does.
                record(
                    ticket_id,
                    "crash",
                    f"{refund_id} was written to the ledger, but the checkpoint after "
                    "issue_refund was not saved",
                )
                time.sleep(CRASH_DELAY)
                os.kill(os.getpid(), signal.SIGKILL)
            return refund_id

        services.create_refund = create_refund
        # v1.0.0's stand-in for payments stays as it is: no real money moves.
        services.get_order = get_order
        services.send_message = lambda shopper, text: None  # Shown on the page instead.
        llm.classify = classify

    def running(self, ticket_id: str) -> bool:
        return self._locks[ticket_id].locked()

    def start_all(self) -> None:
        """Run every new ticket in the background, up to its pause for approval."""
        if self._starting.acquire(blocking=False):
            threading.Thread(target=self._start_all, daemon=True).start()

    def _start_all(self) -> None:
        try:
            for ticket in self.tickets.values():
                if not ticket.declined:
                    self._start(ticket)
        finally:
            self._starting.release()

    @property
    def starting(self) -> bool:
        return self._starting.locked()

    def _start(self, ticket: Ticket) -> None:
        with self._locks[ticket.ticket_id], open_graph() as graph:
            if graph.get_state(thread_config(ticket.ticket_id)).created_at is None:
                self._invoke(
                    graph,
                    ticket.ticket_id,
                    {
                        "ticket_id": ticket.ticket_id,
                        "order_id": ticket.order_id,
                        "shopper_email": ticket.shopper_id,
                        "message": ticket.message,
                        "requested_cents": ticket.requested_cents,
                    },
                )

    def answer(self, ticket_id: str, step: str, checkpoint_id: str, value) -> bool:
        """Answer a paused step. False if the ticket has moved on since the page loaded."""
        with self._locks[ticket_id], open_graph() as graph:
            snapshot = graph.get_state(thread_config(ticket_id))
            if (
                not snapshot.interrupts
                or snapshot.next != (step,)
                or snapshot.config["configurable"]["checkpoint_id"] != checkpoint_id
            ):
                return False
            self._invoke(graph, ticket_id, Command(resume=value))
            return True

    def approve_and_crash(self, ticket_id: str, checkpoint_id: str) -> bool:
        """Testing: approve, let the payment reach the ledger, then kill this process."""
        if self.starting or any(lock.locked() for lock in self._locks.values()):
            return False  # Don't take other tickets down too.

        def work():
            self._crash_on = ticket_id
            try:
                self.answer(ticket_id, "approval_gate", checkpoint_id, True)
            finally:
                self._crash_on = None

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        while thread.is_alive() and not self.running(ticket_id):
            time.sleep(0.01)
        return True

    def resume(self, ticket_id: str) -> bool:
        """Continue a ticket that stopped partway, from its last checkpoint."""
        with self._locks[ticket_id], open_graph() as graph:
            snapshot = graph.get_state(thread_config(ticket_id))
            if not snapshot.next or snapshot.interrupts:
                return False
            checkpoint_id = snapshot.config["configurable"]["checkpoint_id"]
            record(
                ticket_id,
                "resume",
                f"reloaded checkpoint …{checkpoint_id[-12:]}, continuing at {snapshot.next[0]}",
            )
            self._invoke(graph, ticket_id, None)
            return True

    def _invoke(self, graph, ticket_id: str, graph_input) -> None:
        try:
            # "sync" finishes saving each step before the next one starts.
            graph.invoke(graph_input, thread_config(ticket_id), durability="sync")
        except Exception as error:  # The checkpoint shows where it stopped.
            log.warning("%s stopped: %s", ticket_id, type(error).__name__)

    def view(self, graph, ticket: Ticket) -> dict:
        view = {"ticket": ticket, "status": "declined", "trace": [], "values": {}}
        if ticket.declined:
            return view
        history = list(graph.get_state_history(thread_config(ticket.ticket_id)))
        if not history:
            running = self.running(ticket.ticket_id)
            return {**view, "status": "running" if running else "not started"}
        latest = history[0]
        step = latest.next[0] if latest.next else None
        if step is None:
            status = "finished"
        elif self.running(ticket.ticket_id):
            status = "running"
        elif latest.interrupts:
            status = {
                "approval_gate": "needs approval",
                "review_category": "needs category check",
                "flag_for_human": "payment unclear",
            }[step]
        else:
            status = "stopped"
        return {
            "ticket": ticket,
            "status": status,
            "saved_step": step,
            "checkpoint_id": latest.config["configurable"]["checkpoint_id"],
            "values": latest.values,
            "trace": trace(history, events(ticket.ticket_id)),
            "in_ledger": services.refund_status(ticket.order_id) == "paid",
        }


SHOWN = ["message", "order", "category", "decision", "reason", "amount_cents", "approved", "refund_id", "needs_human", "notification"]


def describe(name: str, value):
    if name == "order":
        return f"found, total ${value['total_cents'] / 100:,.2f}" if value else "not found"
    return value


def _events_db() -> sqlite3.Connection:
    conn = sqlite3.connect(services.data_dir() / "page_events.sqlite")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ticket_id TEXT, time TEXT, kind TEXT, detail TEXT)")
    return conn


def record(ticket_id: str, kind: str, detail: str) -> None:
    """Save something the checkpoints can't show, such as a crash."""
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    with closing(_events_db()) as conn, conn:
        conn.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (ticket_id, now, kind, detail))


def events(ticket_id: str) -> list[dict]:
    with closing(_events_db()) as conn:
        rows = conn.execute(
            "SELECT time, kind, detail FROM events WHERE ticket_id = ? ORDER BY rowid", (ticket_id,)
        ).fetchall()
    return [
        {"event": kind, "detail": detail, "at": time, "time": time[:19].replace("T", " ")}
        for time, kind, detail in rows
    ]


def trace(history, event_rows: list[dict]) -> list[dict]:
    """Saved checkpoints with only what each step changed, and events, oldest first."""
    rows, before, finished = [], {}, None
    for snapshot in reversed(history):
        values = snapshot.values
        step = snapshot.next[0] if snapshot.next else None
        if step != "__start__":
            rows.append(
                {
                    "finished": finished if finished != "__start__" else "ticket received",
                    "next": step or "end",
                    "saved": {
                        name: describe(name, values[name])
                        for name in SHOWN
                        if name in values and (name not in before or values[name] != before[name])
                    },
                    "error": next((str(task.error) for task in snapshot.tasks if task.error), None),
                    "checkpoint_id": snapshot.config["configurable"]["checkpoint_id"],
                    "at": snapshot.created_at,
                    "time": snapshot.created_at[:19].replace("T", " "),
                }
            )
        before, finished = values, step
    return sorted(rows + event_rows, key=lambda row: datetime.fromisoformat(row["at"]))


def ledger() -> list[dict]:
    """Every row in v1.0.0's payment ledger."""
    path = services.data_dir() / "refunds.sqlite"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM refunds ORDER BY ticket_id").fetchall()
    return [{**dict(row), "key": services.payment_key(row["ticket_id"])} for row in rows]


def storage_is_temporary() -> bool:
    """On Render, only a persistent disk survives restarts."""
    return bool(os.environ.get("RENDER")) and not os.path.ismount(services.data_dir())
