# Sign-off

An agent that has to ask before it spends money, and that charges exactly once even if it is
killed in the middle.

Built at Durable Agents Hack Day (San Francisco, 2026-12-11) on **Diagrid Catalyst** (Dapr
Workflow) and **Relate by Neo4j**.

## The problem

I run several coding agents on a cloud VM. Some of their steps cost money, for example starting a
GPU machine for an evaluation. I approve those steps by hand. Two things can go wrong:

1. **The agent runs something other than what I approved.** I approve "$0.63 for one T4 hour" and
   a different action or amount is executed. An approval that is only a yes/no flag cannot stop this.
2. **The process dies after the money moved but before the result was saved.** On restart the step
   runs again and I pay twice. With a plain retry loop every crash in that window doubles the cost
   of the step: $0.63 becomes $1.26 in this demo, and the same bug on a $500 batch job costs $500.

The user is anyone who lets an agent spend on their behalf and has to sign off on it.

## What it does

```
plan -> ask for approval -> WAIT (durable, up to 60 min) -> charge -> reconcile
                 each step also writes one fact to an audit graph
```

- **The approval is bound to the action.** A ticket is `sha256(run id | action | amount)`. The
  approver states the action and amount they saw; the workflow only continues if that ticket equals
  the ticket of the action it is about to run. Approving $6.30 does not unlock a $0.63 charge, and
  the other way round.
- **The same ticket is the idempotency key of the charge.** If the app is killed after the billing
  call, the charge activity runs again on restart, sends the same key, and billing returns the first
  charge instead of making a second one.
- **Every step is recorded in a graph**: `Goal -> SpendRequest <- Approval -> Charge`. One Cypher
  query answers "who approved this, for how much, and what was actually charged", including refused
  approvals.

## Where each tool is used

| Tool | Used for | File |
|---|---|---|
| Diagrid Catalyst (Dapr Workflow) | The whole run is one durable workflow. Completed activities are not re-run after a crash; the human approval is a durable wait on an external event with a timer. | `workflow.py`, `main.py` |
| Relate by Neo4j | Embedded graph file `audit.rl` for the audit trail. All writes are `MERGE`, so a retried activity does not create duplicates. | `audit.py` |

Not used: CrewAI and Nasiko. The plan step returns fixed sample data; there is no LLM call.

## Run it

Needs Python 3.12+, `uv`, and the Diagrid CLI logged in to Catalyst. Three terminals, all in this
folder. Full steps are in [RUN.md](RUN.md).

```bash
# terminal 1: fake billing service (stays up the whole time)
uv run uvicorn billing:app --port 5002

# terminal 2: the app + Diagrid (re-run this after every kill)
uv run diagrid dev run -f signoff.yaml --project signoff --approve
```

## The recovery test

Terminal 3. Use a new run id each time.

```bash
# 1. start a run; it plans, then waits for approval
curl -s -X POST localhost:5001/signoff/start -H 'Content-Type: application/json' \
  -d '{"goal":"run the nightly eval on a T4","id":"run-04"}'

# 2. KILL #1, while waiting for approval. Then re-run the terminal 2 command.
curl -s -X POST localhost:5001/crash/kill

# 3. approve the wrong amount: refused, nothing is charged
curl -s -X POST localhost:5001/signoff/approve/run-04 -H 'Content-Type: application/json' \
  -d '{"approver":"zhen","action":"start_gpu_vm:T4:1h","amount_usd":6.30}'

# 4. approve the right amount: the charge goes out
curl -s -X POST localhost:5001/signoff/approve/run-04 -H 'Content-Type: application/json' \
  -d '{"approver":"zhen","action":"start_gpu_vm:T4:1h","amount_usd":0.63}'

# 5. KILL #2, as soon as terminal 1 shows "POST /charge" (money moved, result not saved yet).
#    Then re-run the terminal 2 command.
curl -s -X POST localhost:5001/crash/kill

# 6. results
curl -s localhost:5001/signoff/status/run-04 | python3 -m json.tool
curl -s localhost:5001/signoff/audit/run-04  | python3 -m json.tool
```

What to expect:

| Check | Expected |
|---|---|
| After kill #1 | The same run is still waiting. Plan and approval request are not repeated. |
| Wrong-amount approval | Listed under `refused_approvals`; no charge. |
| After kill #2 | `charges_for_this_run: 1`, `charge_attempts_for_this_run: 2`. Billing saw two calls and charged once. |
| Final status | `COMPLETED`, same run id from start to end. |
| Audit graph | Two rows: the $6.30 approval with `accepted: false`, and the $0.63 one with `charged_usd: 0.63`. |

## What retried, and why it is safe

| Step | Re-run after a crash? | Why a re-run is harmless |
|---|---|---|
| plan | No, once completed (result is in workflow history) | Returns fixed data |
| request approval | Only if killed mid-step | Overwrites the same file |
| wait for approval | The wait itself survives; no step re-runs | Event and timer are held by Diagrid |
| charge | **Yes, if killed before its result is saved** | Billing dedupes on the ticket |
| reconcile | Only if killed mid-step | Read-only |
| audit writes | Only if killed mid-step | `MERGE` on run id / ticket |

## Stored state

| What | Where |
|---|---|
| Workflow history, pending event wait, timer | Diagrid Catalyst (managed) |
| Charges and attempt counts | `billing.db` (SQLite, local) |
| Audit graph | `audit.rl` (Relate, local file) |
| What is waiting for approval | `pending/<run id>.json` |

## Known limits

- Billing is a local fake service. No real cloud, no real money.
- The plan is fixed sample data: one action, $0.63. No LLM.
- Exactly-once depends on the billing side honouring the idempotency key. The workflow alone gives
  at-least-once for activities.
- The approver is a name in the request body; there is no login. The ticket proves *what* was
  approved, not *who* approved it.
- The audit graph is written by its own activities, so after a crash it can lag the workflow by one
  step until that activity re-runs.
- The pause after the charge (`CRASH_DELAY_SECONDS`, default 25) exists only to make kill #2 easy to
  hit by hand.
- Tested on one laptop with Diagrid's local dev mode; not deployed.

## Built today vs. taken from elsewhere

Everything in this repo was written on 2026-12-11. The Dapr Workflow setup (`WorkflowRuntime`,
`DaprWorkflowClient`, the `diagrid dev run` yaml) follows the pattern of Diagrid's
[catalyst-quickstarts](https://github.com/diagridio/catalyst-quickstarts). The ticket check, the
idempotent charge, the fake billing service, the kill endpoint and the audit graph are new.
