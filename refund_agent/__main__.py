"""Command line: python -m refund_agent {start,classify,approve,reject,resolve,retry,close,status,waiting,replay}"""

import argparse
import json
import sys
from pathlib import Path

from langgraph.types import Command

from .graph import FAIL_POINTS, GIVE_UP_NODE, NODES, SIDE_NODES, open_graph, thread_config, ticket_ids
from .llm import CATEGORIES
from .replay import show_replay


# What a ticket paused at each step needs, and the commands that continue it.
PAUSES = {
    "review_category": ("category needs checking", "classify {id} CATEGORY"),
    "approval_gate": ("refund needs approval", "approve {id}  or  reject {id}"),
    "flag_for_human": ("payment unclear", "resolve {id} --paid  or  resolve {id} --not-paid"),
    "hand_to_person": ("a step kept failing", "retry {id}  or  close {id}"),
}


def paused_at(snapshot) -> str | None:
    """The step where the ticket is waiting for a person, if any."""
    return snapshot.next[0] if snapshot.interrupts else None


def show_flowchart(snapshot) -> None:
    names = list(NODES)
    current = snapshot.next[0] if snapshot.next else None
    if current in SIDE_NODES:  # Side steps are only drawn when the ticket is there.
        names.insert(names.index(SIDE_NODES[current]) + 1, current)
    elif current == GIVE_UP_NODE:
        names.insert(names.index(snapshot.values["failed_step"]) + 1, current)
    position = names.index(current) if current else len(names)
    for i, name in enumerate(names):
        if current == GIVE_UP_NODE and name == snapshot.values["failed_step"]:
            line = f"[!] {name}  <- gave up"
        elif i < position:
            line = f"[x] {name}"
        elif i > position:
            line = f"[ ] {name}"
        elif paused_at(snapshot):
            line = f"[?] {name}  <- {PAUSES[name][0]}"
        elif snapshot.tasks[0].error:
            line = f"[!] {name}  <- failed"
        else:
            line = f"[ ] {name}  <- next"
        print(line if i == 0 else f" |\n{line}")
    print()


def show(snapshot) -> None:
    step = paused_at(snapshot)
    if step:
        ticket_id = snapshot.values["ticket_id"]
        print(f"Waiting for a person: {PAUSES[step][0]}")
        print(json.dumps(snapshot.interrupts[0].value, indent=2))
        if step == "review_category":
            print(f"Categories: {', '.join(CATEGORIES)}")
        elif step == "flag_for_human":
            print("Look up payment_key with the payment provider first.")
        print(f"Next: {PAUSES[step][1].format(id=ticket_id)}")
    elif snapshot.next:
        print(f"Stopped before {snapshot.next[0]}. Use retry to continue.")
    elif snapshot.values.get("closed"):
        print("Closed by a person. The shopper was not messaged.")
    else:
        print(f"Finished. Refund: {snapshot.values.get('refund_id') or 'none'}")


def show_waiting(graph) -> None:
    """List every unfinished ticket, longest wait first."""
    snapshots = [(id, graph.get_state(thread_config(id))) for id in ticket_ids(graph)]
    unfinished = [(id, s) for id, s in snapshots if s.next]
    if not unfinished:
        print("No tickets are waiting.")
    for ticket_id, snapshot in sorted(unfinished, key=lambda item: item[1].created_at):
        step = paused_at(snapshot)
        if step:
            problem, action = PAUSES[step]
        else:
            problem, action = f"stopped before {snapshot.next[0]}", "retry {id}"
        since = snapshot.created_at[:16].replace("T", " ")
        print(f"{ticket_id}: {problem} (since {since} UTC)")
        print(f"    {action.format(id=ticket_id)}")


def run(args) -> None:
    if args.command == "waiting":
        with open_graph() as graph:
            show_waiting(graph)
        return

    if args.command == "replay":
        show_replay(args.file)
        return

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
            if paused_at(snapshot) == GIVE_UP_NODE:
                graph_input = Command(resume="retry")
            elif snapshot.interrupts or not snapshot.next:
                sys.exit(f"Ticket {args.ticket_id} has no failed step to retry")
            else:
                graph_input = None
        elif args.command == "close":
            if paused_at(snapshot) != GIVE_UP_NODE:
                sys.exit(f"Ticket {args.ticket_id} has no failed step, so it can't be closed")
            graph_input = Command(resume="close")
        elif args.command == "resolve":
            if paused_at(snapshot) != "flag_for_human":
                sys.exit(f"Ticket {args.ticket_id} is not flagged for a person")
            graph_input = Command(resume=args.outcome)
        elif args.command == "classify":
            if paused_at(snapshot) != "review_category":
                sys.exit(f"Ticket {args.ticket_id} is not waiting for a category check")
            graph_input = Command(resume=args.category)
        else:
            if paused_at(snapshot) != "approval_gate":
                sys.exit(f"Ticket {args.ticket_id} is not waiting for approval")
            graph_input = Command(resume=args.command == "approve")

        for update in graph.stream(
            graph_input, config, stream_mode="updates", durability="sync"
        ):
            for name in update:
                if name in PAUSES or name in NODES:
                    print(f"[x] {name}", flush=True)
        show(graph.get_state(config))


def main() -> None:
    parser = argparse.ArgumentParser(prog="refund_agent")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [
        ("start", "process a new ticket"),
        ("classify", "confirm or correct the category of a ticket"),
        ("approve", "approve a waiting refund"),
        ("reject", "reject a waiting refund"),
        ("resolve", "settle a refund flagged because its payment is unclear"),
        ("retry", "continue a ticket after a failed step"),
        ("close", "take over a ticket whose step kept failing, and end it here"),
        ("status", "show where a ticket is"),
        ("waiting", "list every unfinished ticket"),
        ("replay", "run recorded tickets from a CSV with all services faked"),
    ]:
        command = commands.add_parser(name, help=help_text)
        if name == "waiting":
            continue
        if name == "replay":
            command.add_argument("file", type=Path)
            continue
        command.add_argument("ticket_id")
        if name != "status":
            command.add_argument(
                "--fail-at", choices=FAIL_POINTS, help="testing: raise an error at this point"
            )
        if name == "classify":
            command.add_argument("category", choices=CATEGORIES)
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
