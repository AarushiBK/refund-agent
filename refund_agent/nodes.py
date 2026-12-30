"""The six graph nodes, in the order they run."""

from langgraph.types import interrupt

from . import llm, services
from .state import RefundState

REFUND_WINDOW_DAYS = 30


def classify_ticket(state: RefundState) -> dict:
    return {"category": llm.classify(state["message"])}


def check_order(state: RefundState) -> dict:
    order = services.get_order(state["order_id"])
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

    return {
        "decision": "refund",
        "reason": "the order is eligible under the refund policy",
        "amount_cents": order["total_cents"],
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
            "amount_cents": state["amount_cents"],
        }
    )
    if answer is True:
        return {"approved": True}
    return {"approved": False, "reason": "the request was declined after review"}


def issue_refund(state: RefundState) -> dict:
    if not state["approved"]:
        return {"refund_id": None}
    try:
        refund_id = services.create_refund(
            state["ticket_id"], state["order_id"], state["amount_cents"]
        )
    except services.AlreadyRefunded:
        return {"refund_id": None, "reason": "a refund for this order was already started under another ticket"}
    return {"refund_id": refund_id}


def notify_shopper(state: RefundState) -> dict:
    if state["refund_id"]:
        text = (
            f"We have refunded ${state['amount_cents'] / 100:.2f} for order "
            f"{state['order_id']}. Reference: {state['refund_id']}."
        )
    else:
        text = f"We have not issued a refund for order {state['order_id']}: {state['reason']}."
    services.send_message(state["shopper_email"], text)
    return {"notification": text}
