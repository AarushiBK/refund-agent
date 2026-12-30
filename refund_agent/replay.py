"""Replay recorded tickets through the graph with every outside service faked.

Each ticket runs from the start in its own process and its own data folder. The
service used by the step that originally failed raises the recorded error as many
times in a row as it did then, and counts its calls. Tickets that crashed after
approval crash at the payment instead, and are restarted. Nothing real is contacted.
"""

import csv
import json
import os
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from langgraph.types import Command

from . import graph as graph_module
from . import llm, services

TIME_LIMIT_SECONDS = 60
WORKERS = 8  # Mostly waiting between retries, so more than the usual number is fine.

CATEGORIES = {
    "damaged_item": "damaged",
    "wrong_item": "wrong_item",
    "not_delivered": "not_received",
    "changed_mind": "changed_mind",
    "late_delivery": "other_refund_request",
    "duplicate_charge": "other_refund_request",
}
# The file has no delivery dates, so these are assumptions.
ASSUMED_DELIVERED_DAYS_AGO = {"not_delivered": None, "changed_mind": 60}
DEFAULT_DELIVERED_DAYS_AGO = 5

COLUMNS = [
    "case",
    "failed_node",
    "recorded_error",
    "outcome",
    "attempts",
    "fake_service_calls",
    "seconds",
    "final_answer",
    "side_effects",
    "payment_requests",
    "payments_made",
    "emails_sent",
    "crashes",
    "times_approval_asked",
]


class RecordedError(Exception):
    """The error the original run hit."""

    def __init__(self, code: str, kind: str):
        super().__init__(f"{code} {kind}")
        self.status_code = int(code)


class SimulatedCrash(BaseException):
    """The program stopping dead. Not an Exception, so no retry or fallback catches it."""


class FakeService:
    """Raises `error` for the first `failures` calls, and counts every call."""

    def __init__(self, work, error=None, failures: int = 0, work_before_error=False):
        self.work = work
        self.error = error
        self.failures = failures
        self.work_before_error = work_before_error
        self.calls = 0

    def __call__(self, *args):
        self.calls += 1
        if self.calls <= self.failures:
            if self.work_before_error:
                self.work(*args)
            raise self.error
        return self.work(*args)


def cents(amount: str) -> int:
    return round(float(amount) * 100)


def run_case(case: dict) -> dict:
    """Run one ticket. Replaces services for the whole process, so use a fresh one."""
    ticket_id, reason, step = case["ticket_id"], case["refund_reason"], case["error_at_step"]
    total, requested = cents(case["order_total"]), cents(case["refund_amount_requested"])
    # Like real providers given an idempotency key, these act once per key.
    payments, emails = {}, {}
    payment_requests = 0

    def pay(key, order_id, amount_cents):
        nonlocal payment_requests
        payment_requests += 1
        payments.setdefault(key, amount_cents)
        return key

    order = {
        "order_id": case["order_id"],
        "email": case["shopper_id"],
        "item": "unknown",
        "total_cents": total,
        "delivered_days_ago": ASSUMED_DELIVERED_DAYS_AGO.get(reason, DEFAULT_DELIVERED_DAYS_AGO),
        "refunded": False,
    }
    work = {
        "classify_ticket": lambda message: CATEGORIES[reason],
        "check_order": lambda order_id: order,
        # These two steps call no service in this agent, so the step itself is faked.
        "decide_refund": graph_module.NODES["decide_refund"],
        "approval_gate": graph_module.NODES["approval_gate"],
        "issue_refund": pay,
        "notify_shopper": lambda key, email, text: emails.setdefault(key, text),
    }
    fakes = {name: FakeService(function) for name, function in work.items()}
    failing = fakes[step]
    recorded = RecordedError(case["recorded_error_code"], case["recorded_error_type"])
    if case["crash_after_approval"] == "true" and step == "issue_refund":
        failing.error, failing.failures = SimulatedCrash(), 1
    else:
        failing.error, failing.failures = recorded, int(case["consecutive_error_count"])
    # The money left, but the answer was lost.
    failing.work_before_error = (
        step == "issue_refund" and case["payment_attempted_in_original_run"] == "true"
    )
    llm.classify = fakes["classify_ticket"]
    services.get_order = fakes["check_order"]
    services.send_payment = fakes["issue_refund"]
    services.send_message = fakes["notify_shopper"]
    for name in ("decide_refund", "approval_gate"):
        graph_module.NODES[name] = lambda state, fake=fakes[name]: fake(state)

    config = graph_module.thread_config(ticket_id)
    graph_input = {
        "ticket_id": ticket_id,
        "order_id": case["order_id"],
        "shopper_email": case["shopper_id"],
        "message": case["ticket_message"],
        "requested_cents": requested,
    }
    crashes, approvals_asked = 0, 0
    started = time.perf_counter()
    while True:
        # Reopening the database means a restart only knows what was saved.
        with graph_module.open_graph() as graph:
            try:
                graph.invoke(graph_input, config, durability="sync")
            except SimulatedCrash:
                crashes += 1
                graph_input = None
                continue
            snapshot = graph.get_state(config)
        if not snapshot.next:
            break
        if snapshot.next[0] == "approval_gate":
            approvals_asked += 1
            if requested <= total:
                # Stand-in for the approver, following the file.
                graph_input = Command(resume=case["needs_human_approval"] == "true")
                continue
        break
    seconds = time.perf_counter() - started
    # Resuming after approval calls approval_gate once more; that isn't another attempt.
    attempts = min(failing.calls, failing.failures + 1)

    paused = snapshot.next[0] if snapshot.next else None
    if paused is None:
        answer = snapshot.values["notification"]
    elif paused == "hand_to_person":
        answer = f"None yet. {step} failed {attempts} times; a person must retry or close it."
    elif paused == "flag_for_human":
        answer = "None yet. A person must check whether the payment went out."
    elif paused == "approval_gate":
        answer = "None yet. A person must decide: more was requested than the order total."
    else:
        answer = f"None yet. Paused at {paused}."

    effects = [f"card refunded ${amount / 100:.2f}" for amount in payments.values()]
    effects += ["email sent"] * len(emails)
    ledger = services.refund_status(case["order_id"])
    if ledger:
        effects.append(f"ledger row: {ledger}")
    return {
        "case": ticket_id,
        "failed_node": step,
        "recorded_error": str(recorded),
        "outcome": "waiting for a person" if paused else "finished",
        "attempts": attempts,
        "fake_service_calls": failing.calls,
        "seconds": round(seconds, 3),
        "final_answer": answer,
        "side_effects": "; ".join(effects) or "none",
        "payment_requests": payment_requests,
        "payments_made": len(payments),
        "emails_sent": len(emails),
        "crashes": crashes,
        "times_approval_asked": approvals_asked,
    }


def run_in_process(case: dict, folder: Path, time_limit: float) -> dict:
    env = {**os.environ, "REFUND_DATA_DIR": str(folder / case["ticket_id"])}
    env.pop("OPENROUTER_API_KEY", None)  # Not needed: the model is faked.
    row = dict.fromkeys(COLUMNS, "unknown")
    row.update(
        case=case["ticket_id"],
        failed_node=case["error_at_step"],
        recorded_error=f"{case['recorded_error_code']} {case['recorded_error_type']}",
    )
    try:
        done = subprocess.run(
            [sys.executable, "-m", "refund_agent.replay"],
            input=json.dumps(case),
            cwd=Path(__file__).resolve().parent.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=time_limit,
        )
    except subprocess.TimeoutExpired:
        return {**row, "outcome": "hang", "seconds": time_limit}
    if done.returncode != 0:
        problem = (done.stderr.strip().splitlines() or ["no error output"])[-1]
        return {**row, "outcome": "unexpected error", "final_answer": problem}
    return json.loads(done.stdout)


def replay(csv_path: Path, time_limit: float = TIME_LIMIT_SECONDS) -> tuple[list[dict], Path]:
    with open(csv_path, newline="", encoding="utf-8-sig") as file:
        cases = list(csv.DictReader(file))
    folder = services.data_dir().resolve() / "replay" / f"{datetime.now():%Y%m%d-%H%M%S-%f}"
    folder.mkdir(parents=True)
    with ThreadPoolExecutor(WORKERS) as pool:
        rows = list(pool.map(lambda case: run_in_process(case, folder, time_limit), cases))
    write_reports(rows, folder)
    return rows, folder


def summary(rows: list[dict]) -> list[str]:
    outcomes = Counter(row["outcome"] for row in rows)
    known = [row for row in rows if row["payments_made"] != "unknown"]
    return [
        f"{len(rows)} tickets: " + ", ".join(f"{n} {name}" for name, n in outcomes.most_common()),
        f"Paid more than once: {sum(row['payments_made'] > 1 for row in known)}",
        f"Emailed more than once: {sum(row['emails_sent'] > 1 for row in known)}",
        f"Asked for approval more than once: {sum(row['times_approval_asked'] > 1 for row in known)}",
        "Refunded but not told: "
        + (", ".join(r["case"] for r in known if r["payments_made"] and not r["emails_sent"]) or "none"),
        "All payments and emails were simulated.",
    ]


def write_reports(rows: list[dict], folder: Path) -> None:
    with open(folder / "report.csv", "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    lines = ["# Replay report", "", *(f"- {line}" for line in summary(rows)), ""]
    lines += ["| " + " | ".join(COLUMNS) + " |", "|" + " --- |" * len(COLUMNS)]
    for row in rows:
        cells = (str(row[column]).replace("|", "\\|") for column in COLUMNS)
        lines.append("| " + " | ".join(cells) + " |")
    (folder / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def show_replay(csv_path: Path) -> None:
    rows, folder = replay(csv_path)
    columns = ["case", "failed_node", "outcome", "attempts", "seconds", "side_effects"]
    widths = {c: max(len(c), *(len(str(row[c])) for row in rows)) for c in columns}
    for row in [dict(zip(columns, columns)), *rows]:
        print("  ".join(str(row[c]).ljust(widths[c]) for c in columns).rstrip())
    print("", *summary(rows), f"Full report: {folder / 'report.csv'}", sep="\n")


if __name__ == "__main__":
    print(json.dumps(run_case(json.load(sys.stdin))))
