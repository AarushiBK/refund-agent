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
    hand_to_person["hand_to_person (pauses for a person)"] -. retry .-> failed["the step that failed"]
    failed -. out of attempts .-> hand_to_person
    hand_to_person -. close .-> END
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
| `hand_to_person` | Side step: pauses when any other step has used up its attempts. |
| `notify_shopper` | Tells the shopper the outcome. |

The order, payment and messaging systems are stand-ins in `refund_agent/services.py`:
orders come from `sample_orders.json`, refunds go to a local table, and messages are
printed. **No real money moves** until you replace them.

## Results: does each ticket pay once?

Payments are simulated. The recorded ticket file and the `data/` folder are not in this
repo because they hold shopper data, so the results are copied here.

### Recorded tickets that prove it

I chose these three from the 40-ticket replay. This table is from `main`, run on 31 December
2026 (UTC). The numbers for the released version are in the next section.

| Ticket | What happened in the recorded run | Payment requests | `payments_made` | Crashes | How the replay ended |
| --- | --- | --- | --- | --- | --- |
| **RT-1010** ($275.00) | Crashed after approval, `payment_attempted_in_original_run` true | 1 | **1** | 1 | Waiting for a person |
| **RT-1031** ($79.95) | Error 500 after the payment was attempted | 2 | **1** | 0 | Finished |
| **RT-1005** ($54.25) | Error 500 before any payment was attempted | 1 | **1** | 0 | Finished |

- **RT-1010 proves a restart doesn't pay again.** The money had gone out when the program
  crashed. After the restart, `issue_refund` found the unfinished ledger row, sent no second
  request, and asked a person to check.
- **RT-1031 proves a retry doesn't pay again.** The payment went out but the reply was lost,
  so the agent asked twice. Both requests used the key `refund-RT-1031`, and the provider
  paid once. This relies on the provider honouring repeated keys, as the simulated one does.
- **RT-1005 is the clean case on `main`.** Nothing had been paid when the error happened, so the retry
  paid once and the ticket finished without a person. It shows the checks don't block a
  refund that is still owed. Every ticket in the file has a recorded error, so this is the
  closest to an ordinary run.

Across all 40 tickets on `main`, none was paid more than once: 28 finished and 12 waited for
a person.

### v1.0.0 next to main

`v1.0.0` is the version that ships. I checked out the tag and ran the same three tickets and
the `LIVE-1` crash on both versions on 31 December 2026 (UTC).

| Ticket | `payments_made`, v1.0.0 | `payments_made`, main | Where v1.0.0 stopped | Where main stopped |
| --- | --- | --- | --- | --- |
| RT-1010 | **1** | **1** | Waiting for a person | Waiting for a person |
| RT-1031 | **1** | **1** | Waiting for a person | Finished |
| RT-1005 | **0** | **1** | Waiting for a person | Finished |
| LIVE-1, before `resolve` | **0** | **0** | Waiting for a person | Waiting for a person |
| LIVE-1, after `resolve` | **1** | **1** | Finished | Finished |

**Why they differ:** v1.0.0 tries a payment once and sends any unclear result to a person.
`main` tries up to 3 times. So on v1.0.0 RT-1005 is not paid automatically: the shopper is
still owed the money until a person answers.

I then answered the three waiting tickets on v1.0.0, based on whether the replay had paid:

| Ticket | Answer | Paid before the answer | Paid after the answer | Total payments | Refund ID |
| --- | --- | --- | --- | --- | --- |
| RT-1010 | `--paid` | 1 | 0 | **1** | `refund-RT-1010` |
| RT-1031 | `--paid` | 1 | 0 | **1** | `refund-RT-1031` |
| RT-1005 | `--not-paid` | 0 | 1 | **1** | `refund-RT-1005` |

All three finished. On v1.0.0 this depends on the person's answer being right: `--not-paid`
for a payment that did go out would send it again. That's why they check with the payment
provider first.

v1.0.0 doesn't record payment requests itself. For `LIVE-1` and the answers above, a small
wrapper outside the code counted them.

### Live crash 1: stopped before the payment was sent

Ticket `LIVE-1`, a made-up $45.00 refund for a sample order, run on 31 December 2026 (UTC)
with a real model (`gemma3:4b`). The output below is from `main`. v1.0.0 stopped and finished
in the same places.

| | Result |
| --- | --- |
| Where it stopped | `issue_refund`, after approval. The order was reserved, but no payment had been sent. |
| After `retry` | It did not pay. It paused at `flag_for_human` with "payment unclear". |
| What was resolved | The provider had no record of `refund-LIVE-1`, so the answer was `--not-paid`. |
| Refund ID | `refund-LIVE-1` |
| Payments made | **1**, from 1 request |
| How it finished | Finished, and the shopper was messaged once |

```console
$ python -m refund_agent approve LIVE-1 --fail-at during_payment
[x] approval_gate
Error: crashed during payment on purpose (--fail-at)

$ python -m refund_agent retry LIVE-1
[x] issue_refund
Waiting for a person: payment unclear
...
Next: resolve LIVE-1 --paid  or  resolve LIVE-1 --not-paid

$ python -m refund_agent resolve LIVE-1 --not-paid
[x] flag_for_human
[x] issue_refund
[message to sam@example.com] We have refunded $45.00 for order A100. Reference: refund-LIVE-1.
[x] notify_shopper
Finished. Refund: refund-LIVE-1

$ python -m refund_agent status LIVE-1
[x] classify_ticket
 |
[x] check_order
 |
[x] decide_refund
 |
[x] approval_gate
 |
[x] issue_refund
 |
[x] notify_shopper

Finished. Refund: refund-LIVE-1
```

The ledger row (`data/refunds.sqlite`), before and after `resolve`:

| | order_id | ticket_id | amount_cents | refund_id |
| --- | --- | --- | --- | --- |
| Before | A100 | LIVE-1 | 4500 | empty |
| After | A100 | LIVE-1 | 4500 | refund-LIVE-1 |

The payment provider's record (`data/simulated_provider.sqlite`) at the end:

| key | detail | requests |
| --- | --- | --- |
| refund-LIVE-1 | refund $45.00 for A100 | 1 |

### Live crash 2: stopped after the payment was saved

Ticket `RT-1045` ($212.40) from the live-check file, run on 31 December 2026 (UTC) with the
approval page from the
[`live-page` branch](https://github.com/AarushiBK/refund-agent/tree/live-page) on a local
server. The page runs the unchanged v1.0.0 agent. Its **Approve + simulate crash** button
killed the server process.

| | Result |
| --- | --- |
| Where it stopped | `issue_refund`, after the payment was in the ledger but before the next checkpoint |
| What was resolved | Nothing to decide. **Resume** found the ledger row and skipped the payment. |
| Refund ID | `refund-RT-1045` |
| Payments made | **1**. The ledger had one row after the crash, and still one after pressing Resume twice. |
| How it finished | Finished, refunded $212.40 |

The step trace, times in UTC:

| Time | Step | Saved |
| --- | --- | --- |
| 00:36:53 | `approval_gate` | approved |
| 00:36:53 | **Crash (simulated)** | refund-RT-1045 was written to the ledger, but the checkpoint after issue_refund was not saved |
| 00:36:58 | **Resume** | reloaded the checkpoint, continuing at issue_refund |
| 00:36:58 | **Payment skipped** | refund-RT-1045 is already in the ledger, so nothing was paid |
| 00:36:58 | `issue_refund` | refund ID refund-RT-1045 |
| 00:36:58 | `notify_shopper` | shopper told |

#### Check it yourself on the live page

No terminal needed. It takes about 5 minutes, and no real money moves. Ask the project owner
for the password first.

1. **Get the tickets ready.** Open the [live page](https://refund-agent-2qoe.onrender.com),
   which can take a minute to wake up. Click **Sign in** at the top right, using any user name.
   Click **Run up to approval** and wait for the cards.
2. **Crash it.** On the RT-1045 card, click **Approve + simulate crash**. After a few seconds,
   RT-1045 should be under **Needs attention**, marked **stopped**. If you see an error page,
   wait a moment and open the live page again. Under **Payment ledger**, look for
   `refund-RT-1045` and **$212.40**. That is the one payment.
3. **Resume it.** Click **Resume** on the same card. RT-1045 should now say **finished,
   refunded $212.40**.
4. **Confirm nothing was paid again.** Under **Step trace**, open RT-1045 and read down. You
   should see **Crash (simulated)**, then **Resume**, then **Payment skipped**, once each. The
   **Payment ledger** should still show `refund-RT-1045` once, for $212.40.

**Only one payment went out if you see "Payment skipped" after "Resume".** Look for that line
and don't rely on the ledger alone, because the ledger only ever keeps one line per order. If
"Payment skipped" is missing, don't approve anything else, and tell the project owner.

If RT-1045 isn't waiting for approval, use any other card. Its ticket number and amount
replace the ones above. The page forgets everything after 15 minutes without visitors, so do
all four steps in one go.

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

## When a step fails

Settings are in `refund_agent/policies.py`. The wait doubles after each failure, plus up
to a second of random delay.

| Step | Attempts | First wait | Time limit per call | If it still fails |
| --- | --- | --- | --- | --- |
| `classify_ticket` | 4 | 1s | 30s | `hand_to_person` |
| `check_order` | 4 | 0.5s | 10s | `hand_to_person` |
| `decide_refund` | 3 | 0.5s | none, no service | `hand_to_person` |
| `approval_gate` | 3 | 0.5s | none, no service | `hand_to_person` |
| `issue_refund` | 3 | 2s | 20s | `flag_for_human` |
| `notify_shopper` | 5 | 1s | 15s | `hand_to_person` |

Retried: timeouts, dropped connections, a locked database, and HTTP 408, 429 and 5xx.
Not retried: a wrong key or password (401, 403), bad requests, missing settings and bugs.
Those go to a person after one attempt.

```sh
python -m refund_agent retry T1    # try the failed step again
python -m refund_agent close T1    # take over by hand; sends the shopper nothing
```

Payments use the key `refund-<ticket_id>` and messages use `notify-<ticket_id>` on every
attempt, so a provider that supports idempotency keys acts only once. The stand-ins do
this in `data/simulated_provider.sqlite`, which counts requests per key.

## Preventing double refunds

Before paying, `issue_refund` checks `data/refunds.sqlite`, which has one row per order:

- **Already paid by this ticket:** returns the saved refund ID without paying again.
- **Claimed by another ticket:** refuses.
- **Started, but the program stopped before saving a result:** does not pay. The ticket
  goes to `flag_for_human`.

For a flagged ticket, look up its `payment_key` with the payment provider, then run one of:

```sh
python -m refund_agent resolve T3 --paid        # it went out: record it, don't pay
python -m refund_agent resolve T3 --not-paid    # it didn't: pay it now
```

A real `send_payment` must pass the key to the provider, both so you can look it up and
so the provider can reject a repeat. To try this, use `approve T3 --fail-at during_payment`
and then `retry T3`. That switch stops the program before the payment is sent, so the right
answer is `--not-paid`. See the results above for a full run.

## Replaying recorded tickets

```sh
python -m refund_agent replay tickets.csv
```

Each ticket in the file runs from the start in its own process. The service behind the
step that originally failed is swapped for a fake that raises the recorded error as many
times in a row as before, and counts its calls. Tickets that crashed after approval crash
during the payment instead, and are restarted.
No model, payment or email service is contacted.

`report.csv` and `report.md` are saved in a new folder under `data/replay/`. Outcomes are
`finished`, `waiting for a person`, `hang` (over 60 seconds) or `unexpected error`.

The replay does not test the model's judgement: categories come from the file, the
approver follows its `needs_human_approval` column, and delivery dates, which the file
lacks, are assumed in `refund_agent/replay.py`. CSV files are ignored by git.

## Checkpoints

State is saved after each step in `data/checkpoints.sqlite`, with the ticket ID as
LangGraph's `thread_id`, so a ticket can wait for approval across restarts. `start`
refuses a ticket ID that already exists, because new input would restart the graph.

The database holds shopper emails and messages in plain text. `data/` is in `.gitignore`.

## v1.0.0: what ships and why

This branch also has changes 4 to 8, and tries a payment 3 times. For the release itself,
use the `v1.0.0` tag.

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
