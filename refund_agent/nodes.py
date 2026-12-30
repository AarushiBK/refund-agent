"""The six main graph nodes in the order they run, and the side steps for people."""

from langgraph.errors import NodeError
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt

from . import llm, services
from .policies import call_with_limit
from .state import RefundState

REFUND_WINDOW_DAYS = 30


def classify_ticket(state: RefundState) -> dict:
    return {"category": call_with_limit("classify_ticket", llm.classify, state["message"])}


def review_category(state: RefundState) -> dict:
    """Pause so a person can check a ticket the model thinks isn't a refund request."""
    answer = None
    while answer not in llm.CATEGORIES:
        answer = interrupt(
            {
                "question": "The model thinks this is not a refund request. Is that right?",
                "ticket_id": state["ticket_id"],
                "order_id": state["order_id"],
                "message": state["message"],
            }
        )
    return {"category": answer}


def check_order(state: RefundState) -> dict:
    order = call_with_limit("check_order", services.get_order, state["order_id"])
    if order and order["email"].lower() != state["shopper_email"].lower():
        order = None  # Same result as a missing order, so we don't reveal it exists.
    return {"order": order}


def decide_refund(state: RefundState) -> dict:
    """Apply the refund policy in code, so ticket text can't talk its way to a refund."""

    def deny(reason: str) -> dict:
        return {"decision": "deny", "reason": reason, "amount_cents": 0}

    order = state["order"]
    if state["category"] == "not_a_refund_request":
        return deny("your message did not appear to ask for a refund")
    if order is None:
        return deny("we could not find that order under your email address")
    if order["refunded"]:
        return deny("this order has already been refunded")

    days = order["delivered_days_ago"]
    if days is None and state["category"] != "not_received":
        return deny("the order has not been delivered yet")
    if days is not None and days > REFUND_WINDOW_DAYS:
        return deny(f"the order was delivered more than {REFUND_WINDOW_DAYS} days ago")

    total = order["total_cents"]
    return {
        "decision": "refund",
        "reason": "the order is eligible under the refund policy",
        "amount_cents": min(state.get("requested_cents", total), total),
    }


def approval_gate(state: RefundState) -> dict:
    """Pause for a person before any refund. Denials pass straight through."""
    if state["decision"] != "refund":
        return {"approved": False}
    # This node runs again from the top on resume, so keep side effects out of it.
    answer = interrupt(
        {
            "ticket_id": state["ticket_id"],
            "order": state["order"],
            "category": state["category"],
            "message": state["message"],
            "requested_cents": state.get("requested_cents"),
            "amount_cents": state["amount_cents"],
        }
    )
    if answer is True:
        return {"approved": True}
    return {"approved": False, "reason": "the request was declined after review"}


def issue_refund(state: RefundState, runtime: Runtime | None = None) -> dict:
    if not state["approved"]:
        return {"refund_id": None, "needs_human": False}
    # Above 1 only when the retry policy is repeating this step within one run.
    retrying = runtime is not None and runtime.execution_info.node_attempt > 1
    try:
        refund_id = services.create_refund(
            state["ticket_id"], state["order_id"], state["amount_cents"], retrying
        )
    except services.PaymentUnclear:
        return {"refund_id": None, "needs_human": True}
    except services.AlreadyRefunded:
        return {
            "refund_id": None,
            "needs_human": False,
            "reason": "a refund for this order was already started under another ticket",
        }
    return {"refund_id": refund_id, "needs_human": False}


def flag_for_human(state: RefundState) -> dict:
    """Pause until a person has checked whether an unclear payment went out."""
    ticket_id, order_id = state["ticket_id"], state["order_id"]
    key = services.payment_key(ticket_id)
    answer = None
    while answer not in ("paid", "not_paid"):
        answer = interrupt(
            {
                "problem": "A payment was started but its result was never saved.",
                "ticket_id": ticket_id,
                "order_id": order_id,
                "amount_cents": state["amount_cents"],
                "payment_key": key,
            }
        )
    if answer == "paid":
        services.mark_paid(ticket_id, order_id, key)
        return {"refund_id": key, "needs_human": False}
    services.release_claim(ticket_id, order_id)
    return {"refund_id": None, "needs_human": False}


def notify_shopper(state: RefundState) -> dict:
    if state["refund_id"]:
        text = (
            f"We have refunded ${state['amount_cents'] / 100:.2f} for order "
            f"{state['order_id']}. Reference: {state['refund_id']}."
        )
    else:
        text = f"We have not issued a refund for order {state['order_id']}: {state['reason']}."
    services.notify_once(state["ticket_id"], state["shopper_email"], text)
    return {"notification": text}


def give_up(state: RefundState, error: NodeError) -> Command:
    """Runs when a step has used up its attempts, or hit an error not worth retrying."""
    if error.node == "issue_refund":
        # The payment may have gone out, so a person must check before anything else.
        return Command(update={"refund_id": None, "needs_human": True}, goto="flag_for_human")
    return Command(
        update={"failed_step": error.node, "failure": f"{type(error.error).__name__}: {error.error}"[:300]},
        goto="hand_to_person",
    )


def hand_to_person(state: RefundState) -> dict:
    """Pause until a person retries the failed step or takes over the ticket."""
    answer = None
    while answer not in ("retry", "close"):
        answer = interrupt(
            {
                "problem": f"{state['failed_step']} could not be completed.",
                "error": state["failure"],
                "ticket_id": state["ticket_id"],
                "order_id": state["order_id"],
                "message": state["message"],
                "refund_id": state.get("refund_id"),
            }
        )
    return {"closed": answer == "close"}
