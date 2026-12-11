# Sign-off: run steps

Three terminals, all in this folder.

## Terminal 1: fake billing (keeps running the whole time)
    uv sync
    uv run uvicorn billing:app --port 5002

## Terminal 2: the workflow app
    diagrid login
    uv run diagrid dev run -f signoff.yaml --project signoff --approve

## Terminal 3: drive it
    # 1. start a run
    curl -s -X POST localhost:5001/signoff/start -H 'Content-Type: application/json' -d '{"goal":"run the nightly eval on a T4 for 1 hour","id":"run-01"}'
    curl -s localhost:5001/signoff/pending/run-01

    # 2. KILL #1 while it waits for approval, then restart Terminal 2 (same command)
    curl -s -X POST localhost:5001/crash/kill
    curl -s localhost:5001/signoff/status/run-01          # still RUNNING, still waiting

    # 3. wrong amount: refused, nothing charged
    curl -s -X POST localhost:5001/signoff/approve/run-01 -H 'Content-Type: application/json' -d '{"approver":"zhen","action":"start_gpu_vm:T4:1h","amount_usd":6.30}'
    curl -s localhost:5002/charges                        # charge_count 0

    # 4. correct approval: charge happens, app says KILL THE APP NOW
    curl -s -X POST localhost:5001/signoff/approve/run-01 -H 'Content-Type: application/json' -d '{"approver":"zhen","action":"start_gpu_vm:T4:1h","amount_usd":0.63}'

    # 5. KILL #2 inside the 10 s window, then restart Terminal 2
    curl -s -X POST localhost:5001/crash/kill

    # 6. result
    curl -s localhost:5001/signoff/status/run-01          # COMPLETED
    curl -s localhost:5002/charges                        # charge_count 1, charge_attempts 2

Use a new id (run-02, ...) for every new run. Delete billing.db to reset the ledger.

## Audit graph (Relate by Neo4j)

Each run writes `Goal -> SpendRequest <- Approval -> Charge` into `audit.rl` (a local Relate file).
After a run finishes, ask who approved it:

```bash
curl -s localhost:5001/signoff/audit/run-03 | python3 -m json.tool
```

One row per approval attempt: the refused $6.30 one (`accepted: false`, nothing charged) and the
accepted $0.63 one (`charged_usd: 0.63`, `charge_attempts: 2` if you killed the app after the charge).

## Planning agent (CrewAI)

The plan step is a CrewAI agent that calls Gemini. Before starting terminal 2, put a key in the
environment:

    export GEMINI_API_KEY=...

Without a key the app still runs and uses the fallback plan (T4, 1 hour); `planned_by` in the
pending request and the final status says which one was used. The agent takes about 5 seconds.
