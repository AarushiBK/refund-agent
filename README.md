# Refund agent

A LangGraph workflow that takes a refund ticket from classification to a reply,
pausing for a person before any refund is issued.

```mermaid
flowchart TD
    START([start]) --> classify_ticket --> check_order --> decide_refund
    classify_ticket -. not a refund request? .-> review_category["review_category (pauses for a person)"]
    review_category -.-> check_order
    decide_refund --> approval_gate["approval_gate (pauses for a person)"]
    approval_gate --> issue_refund --> notify_shopper --> END([end])
    issue_refund -. payment unclear .-> flag_for_human["flag_for_human (pauses for a person)"]
    flag_for_human -. was paid .-> notify_shopper
    flag_for_human -. was not paid .-> issue_refund
```

| Node | What it does |
| --- | --- |
| `classify_ticket` | Asks the model (OpenRouter or Ollama) for the ticket category. The only model call. |
| `check_order` | Looks up the order and checks that the email matches. |
| `decide_refund` | Applies the refund policy in code. |
| `approval_gate` | Pauses for approval if a refund is due. Denials pass through. |
| `issue_refund` | Issues an approved refund, at most once per order. Otherwise does nothing. |
| `review_category` | Side step: pauses for a person to check tickets the model thinks aren't refund requests. |
| `flag_for_human` | Side step: pauses when a payment was started but its result is unknown. |
| `notify_shopper` | Tells the shopper the outcome. |

The order, payment and messaging systems are stand-ins in `refund_agent/services.py`:
orders come from `sample_orders.json`, refunds go to a local table, and messages are
printed. **No real money moves** until you replace them.

## Setup

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Then choose a model provider.

### Ollama (free, runs on your computer)

With [Ollama](https://ollama.com) running:

```sh
ollama pull gemma3:4b
export OLLAMA_MODEL=gemma3:4b
```

No key is needed. When `OLLAMA_MODEL` is set, OpenRouter is not used. Small local
models misclassify more often than large ones, so check the category when approving.

### OpenRouter

Set these in your shell:

| Variable | Required | Meaning |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | yes | Your OpenRouter key |
| `OPENROUTER_MODEL` | yes | An OpenRouter model id that supports tool calling |
| `REFUND_DATA_DIR` | no | Where the databases go. Default: `data` in the current directory |

To enter the key without leaving it in your shell history:

```sh
printf 'OpenRouter key: '; read -rs OPENROUTER_API_KEY; export OPENROUTER_API_KEY
export OPENROUTER_MODEL='<provider>/<model>'
```

The key is read only from the environment. The app does not load `.env` files or
write the key to disk.

## Use

```sh
python -m refund_agent start T1 --order-id A100 --email sam@example.com \
  --message "The lamp arrived broken, I want my money back"
python -m refund_agent status T1
python -m refund_agent approve T1    # or: reject T1
```

If a step fails, such as a network error, fix the cause and run
`python -m refund_agent retry T1`. It continues from the failed step.

To see every unfinished ticket and the command that continues it:

```sh
python -m refund_agent waiting
```

If the model thinks a ticket isn't a refund request, a person confirms or corrects it
before the shopper gets an answer. A corrected ticket still goes through the refund
policy and approval.

```sh
python -m refund_agent classify T1 damaged                 # it was a refund request
python -m refund_agent classify T1 not_a_refund_request    # the model was right
```

Each step is printed as it finishes, and `status` draws the flowchart with the
ticket's current position.

### Make a step fail on purpose

`--fail-at` accepts any of the four middle steps, or `during_payment`. It affects only
the command you add it to.

```sh
python -m refund_agent start T2 --order-id A100 --email sam@example.com \
  --message "The lamp arrived broken, I want my money back" --fail-at decide_refund
python -m refund_agent status T2    # shows decide_refund as failed
python -m refund_agent retry T2     # continues from decide_refund
```

## Preventing double refunds

Before paying, `issue_refund` checks `data/refunds.sqlite`, which has one row per order:

- **Already paid by this ticket:** returns the saved refund ID without paying again.
- **Claimed by another ticket:** refuses.
- **Started, but the result is unknown:** does not pay again. The ticket goes to
  `flag_for_human`. This covers crashes, errors and payments that take over 20 seconds.

For a flagged ticket, look up its `payment_key` with the payment provider, then run one of:

```sh
python -m refund_agent resolve T3 --paid        # it went out: record it, don't pay
python -m refund_agent resolve T3 --not-paid    # it didn't: pay it now
```

A real `send_payment` must pass the key to the provider, both so you can look it up and
so the provider can reject a repeat. To try this, use `approve T3 --fail-at during_payment`
and then `retry T3`.

## The live page

`live_page/` is a web page around the v1.0.0 agent. `refund_agent/` is identical to the
`v1.0.0` tag, and the page refuses to start if any file in it has changed.

- It loads only the 8-ticket live-check file, recognised by a fingerprint of its rows.
- Tickets run up to `approval_gate`. Nothing is paid until someone clicks Approve.
- A ticket asking for more than its order total is declined and never reaches the agent.
- `issue_refund` checks the ledger first and pays under the key `refund-<ticket_id>`.
- **Approve + simulate crash** lets `issue_refund` write the payment to the ledger, then
  kills the program before the next checkpoint is saved. Resume reloads the ticket's last
  checkpoint, and `issue_refund` finds the ledger entry and doesn't pay again. The crash,
  the resume and the skipped payment each get their own line in the trace.
- The trace shows every saved checkpoint for each `ticket_id`.
- Anyone with the link can view the page. Every button needs the password, and shopper
  IDs, order numbers and messages are hidden until you sign in.
- Payments and messages are simulated, and delivery dates are assumed.

### Run it on your computer

```sh
pip install -r requirements.txt -r requirements-page.txt
export APP_PASSWORD='at least 12 characters'
gunicorn "live_page.app:create_app()" --workers 1 --threads 8 --timeout 120 --bind 127.0.0.1:8000
```

Set a model as described under Setup. Put the ticket file in this folder, or set
`TICKETS_FILE` to its path.

### Deploy it on Render

Create a Blueprint from this repo's `live-page` branch, using one of these files:

| File | Cost | Saved data |
| --- | --- | --- |
| `render.yaml` | Free | Erased by every restart, and after 15 minutes without visitors |
| `render-disk.yaml` | Paid | Kept on a disk |

**Paying exactly once across restarts needs `render-disk.yaml`.** On the free plan a
restart erases the ledger, so a ticket could be approved and paid again.

Render asks for `OPENROUTER_API_KEY` when you create the Blueprint. Then, under the
service's Environment settings:

1. Add a secret file named `live-check.csv` and paste in the ticket file's contents.
2. Copy the generated `APP_PASSWORD`. Click **Sign in** on the page and use it with any
   user name.

## Replaying recorded tickets

```sh
python -m refund_agent replay tickets.csv
```

Each ticket runs from the start in its own process, and the step that originally failed
raises the recorded error again. All services are faked. A stopped ticket is restarted up
to twice. Reports are saved in a new folder under `data/replay/`.

Categories and approvals come from the file, so this doesn't test the model's judgement.
Delivery dates are assumed in `refund_agent/replay.py`. CSV files are ignored by git.

## Checkpoints

State is saved after each step in `data/checkpoints.sqlite`, with the ticket ID as
LangGraph's `thread_id`, so a ticket can wait for approval across restarts. `start`
refuses a ticket ID that already exists, because new input would restart the graph.

The database holds shopper emails and messages in plain text. `data/` is in `.gitignore`.

## v1.0.0: what ships and why

The key prompt behind this release:

> Next propose retry, timeout and fallback changes from the initial first run report.
> v1.0.0 only ships the changes that keep double refunds at zero.

In that first run of 40 recorded tickets, 8 stopped at `issue_refund` after the money had
gone out but before the result was saved. A careless restart could have paid them again.

| # | Change | Type | Choice | Reason |
| --- | --- | --- | --- | --- |
| 1 | Try a payment once | Retry | **Keep** | Repeating a payment is only safe if the provider ignores repeated keys, and no real provider is connected to confirm that. |
| 2 | Stop waiting for a payment after 20 seconds | Timeout | **Keep** | A slow payment may still go through, so a timeout means "unknown", not "failed". |
| 3 | Send unclear payments to `flag_for_human` | Fallback | **Keep** | A person checks whether the money went out before anything is paid again. |
| 4 | Retry the other five steps | Retry | Reject for now | Finishes more tickets, but doesn't affect double refunds. |
| 5 | Time limits on the model, order lookup and email | Timeout | Reject for now | Prevents long waits, not double refunds. |
| 6 | Send other failed steps to a person (`hand_to_person`) | Fallback | Reject for now | Keeps the human loop small and focused on one question at first: did the money go out? Until then, other failures stop with an error and someone runs `retry`. |
| 7 | One key per message | Unique key | Reject for now | Worth having later, but it stops double emails, not double refunds. |
| 8 | Remove the API key from saved errors | Security | Reject for now | Not about refunds. Known risk: if a provider repeated the key in an error, it would be saved in the local `data/` folder, which git ignores. |

Already in place and kept: the approval is saved before paying, the order is reserved
before paying, and each ticket always uses the same payment key.

Replaying the 40 tickets on v1.0.0, with a fake provider that pays on every request, paid
none twice: 23 finished, 13 waited for a person and 4 stopped after three failed runs.
Payments were simulated.

## Tests

The tests replace the model call, so they need no key.

```sh
python -m unittest                                                          # all
python -m unittest tests.test_graph.RefundGraphTest.test_nodes_run_in_order  # one
```
