"""State shared by every node. Everything here is written to the checkpoint database."""

from typing import TypedDict


class RefundState(TypedDict, total=False):
    # Input
    ticket_id: str
    order_id: str
    shopper_email: str
    message: str
    requested_cents: int  # optional: less than the full order, or more

    # classify_ticket
    category: str
    # check_order: None when there is no such order for this shopper
    order: dict | None
    # decide_refund
    decision: str  # "refund" | "deny"
    reason: str
    amount_cents: int
    # approval_gate
    approved: bool
    # issue_refund
    refund_id: str | None
    needs_human: bool  # a payment was started but its result is unknown
    # hand_to_person
    failed_step: str
    failure: str
    closed: bool
    # notify_shopper
    notification: str
