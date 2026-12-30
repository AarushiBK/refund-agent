"""Command line: python -m refund_agent {start,approve,reject,resolve,retry,status}"""

import argparse
import json
import sys

from langgraph.types import Command

from .graph import FAIL_POINTS, FALLBACK_NODE, NODES, open_graph, thread_config


def waiting_for_approval(snapshot) -> bool:
    return bool(snapshot.interrupts) and snapshot.next[0] == "approval_gate"


def flagged(snapshot) -> bool:
    return bool(snapshot.interrupts) and snapshot.next[0] == FALLBACK_NODE


def show_flowchart(snapshot) -> None:
    names = list(NODES)
    if snapshot.next == (FALLBACK_NODE,):  # Only drawn when the ticket is there.
        names.insert(names.index("notify_shopper"), FALLBACK_NODE)
    current = names.index(snapshot.next[0]) if snapshot.next else len(names)
    for i, name in enumerate(names):
        if i < current:
            line = f"[x] {name}"
        elif i > current:
            line = f"[ ] {name}"
        elif waiting_for_approval(snapshot):
            line = f"[?] {name}  <- waiting for approval"
        elif flagged(snapshot):
            line = f"[?] {name}  <- payment unclear, waiting for a person"
        elif snapshot.tasks[0].error:
            line = f"[!] {name}  <- failed"
        else:
            line = f"[ ] {name}  <- next"
        print(line if i == 0 else f" |\n{line}")
    print()


def show(snapshot) -> None:
    if waiting_for_approval(snapshot):
        print("Waiting for approval:")
        print(json.dumps(snapshot.interrupts[0].value, indent=2))
    elif flagged(snapshot):
        print("Needs a person:")
        print(json.dumps(snapshot.interrupts[0].value, indent=2))
        print("Look up payment_key with the payment provider, then use resolve")
        print("with --paid or --not-paid.")
    elif snapshot.next:
        print(f"Stopped before {snapshot.next[0]}. Use retry to continue.")
    else:
        print(f"Finished. Refund: {snapshot.values.get('refund_id') or 'none'}")


def run(args) -> None:
    config = thread_config(args.ticket_id)
    with open_graph(getattr(args, "fail_at", None)) as graph:
        snapshot = graph.get_state(config)
        exists = snapshot.created_at is not None

        if args.command == "start":
            # Invoking an existing thread with new input would restart the graph.
            if exists:
                sys.exit(f"Ticket {args.ticket_id} already exists. Use status to see it.")
            graph_input = {
                "ticket_id": args.ticket_id,
                "order_id": args.order_id,
                "shopper_email": args.email,
                "message": args.message,
            }
        elif not exists:
            sys.exit(f"No ticket {args.ticket_id}")
        elif args.command == "status":
            show_flowchart(snapshot)
            show(snapshot)
            return
        elif args.command == "retry":
            if snapshot.interrupts or not snapshot.next:
                sys.exit(f"Ticket {args.ticket_id} has no failed step to retry")
            graph_input = None
        elif args.command == "resolve":
            if not flagged(snapshot):
                sys.exit(f"Ticket {args.ticket_id} is not flagged for a person")
            graph_input = Command(resume=args.outcome)
        else:
            if not waiting_for_approval(snapshot):
                sys.exit(f"Ticket {args.ticket_id} is not waiting for approval")
            graph_input = Command(resume=args.command == "approve")

        for update in graph.stream(
            graph_input, config, stream_mode="updates", durability="sync"
        ):
            for name in update:
                if name in NODES or name == FALLBACK_NODE:
                    print(f"[x] {name}", flush=True)
        show(graph.get_state(config))


def main() -> None:
    parser = argparse.ArgumentParser(prog="refund_agent")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [
        ("start", "process a new ticket"),
        ("approve", "approve a waiting refund"),
        ("reject", "reject a waiting refund"),
        ("resolve", "settle a refund flagged because its payment is unclear"),
        ("retry", "continue a ticket after a failed step"),
        ("status", "show where a ticket is"),
    ]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("ticket_id")
        if name != "status":
            command.add_argument(
                "--fail-at", choices=FAIL_POINTS, help="testing: raise an error at this point"
            )
        if name == "resolve":
            outcome = command.add_mutually_exclusive_group(required=True)
            outcome.add_argument(
                "--paid", dest="outcome", action="store_const", const="paid",
                help="the provider shows the refund went out",
            )
            outcome.add_argument(
                "--not-paid", dest="outcome", action="store_const", const="not_paid",
                help="the provider shows no refund, so pay it now",
            )
        if name == "start":
            command.add_argument("--order-id", required=True)
            command.add_argument("--email", required=True)
            command.add_argument("--message", required=True)
    args = parser.parse_args()
    try:
        run(args)
    except RuntimeError as error:
        sys.exit(f"Error: {error}")


if __name__ == "__main__":
    main()
