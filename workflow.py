"""Sign-off: a spend needs a human approval, and is charged exactly once.

Workflow:  plan -> ask for approval -> WAIT (durable) -> charge -> reconcile
Each step also writes one fact to an audit graph (audit.py, Relate by Neo4j).

Two ideas:
1. The approval is a ticket = sha256(run id | action | amount). The workflow only
   accepts an approval whose ticket matches the action it is about to run, so
   "approve A, execute B" is refused.
2. The same ticket is the idempotency key of the charge. If the process dies after
   the billing call but before the result is recorded, the activity runs again on
   restart, sends the same key, and billing returns the first charge.
"""
import hashlib
import json
import logging
import os
import time
import urllib.request
from datetime import timedelta

from dapr.ext.workflow import DaprWorkflowContext, WorkflowActivityContext, when_any

import audit
import planner

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("signoff")

BILLING_URL = os.environ.get("BILLING_URL", "http://localhost:5002")
PENDING_DIR = "pending"
APPROVAL_EVENT = "approval"
MAX_APPROVAL_ATTEMPTS = 3


def make_ticket(run_id: str, action: str, amount_usd: float) -> str:
    """Deterministic, so the workflow gets the same value on every replay."""
    text = f"{run_id}|{action}|{amount_usd:.2f}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _post_json(url: str, body: dict) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read())


# ── Activities ───────────────────────────────────────────────────────────────

def plan_activity(ctx: WorkflowActivityContext, goal: str) -> dict:
    """Ask the CrewAI planning agent for one spend request (see planner.py).

    Runs once per run: the result is saved in the workflow history, so a restart does
    not call the LLM again and the plan cannot change while an approval is pending.
    """
    logger.info(f"PLAN: goal = {goal!r}")
    plan = planner.make_plan(goal)
    logger.info(f"PLAN: {plan['action']} for ${plan['amount_usd']:.2f}, planned by {plan['planned_by']}.")
    return plan


def request_approval_activity(ctx: WorkflowActivityContext, request: dict) -> None:
    """Publish what needs approval. Overwrites the same file, so a retry is harmless."""
    os.makedirs(PENDING_DIR, exist_ok=True)
    path = os.path.join(PENDING_DIR, request["run_id"] + ".json")
    with open(path, "w") as f:
        json.dump(request, f, indent=2)
    logger.info(
        f"WAITING FOR APPROVAL: run {request['run_id']} wants to run "
        f"{request['action']} for ${request['amount_usd']:.2f}. Safe to kill the app now."
    )


def charge_activity(ctx: WorkflowActivityContext, charge: dict) -> dict:
    """Call billing with the ticket as idempotency key, then pause before returning.

    The pause is the dangerous window: money is already taken, the workflow does not
    know yet. Kill the app here. On restart this activity runs again from the top.
    """
    result = _post_json(BILLING_URL + "/charge", {
        "key": charge["ticket"], "action": charge["action"], "amount_usd": charge["amount_usd"],
    })
    if result["duplicate"]:
        logger.info(f"CHARGE: billing already has ticket {charge['ticket']}; no second charge "
                    f"(attempt {result['attempts']}).")
    else:
        logger.info(f"CHARGE: charged ${charge['amount_usd']:.2f} with ticket {charge['ticket']}.")
    delay = int(os.environ.get("CRASH_DELAY_SECONDS", "25"))
    logger.info(f"CHARGE: recording the result takes ~{delay}s. KILL THE APP NOW to test "
                f"a crash after the money moved (POST /crash/kill).")
    time.sleep(delay)
    return result


def reconcile_activity(ctx: WorkflowActivityContext, ticket: str) -> dict:
    ledger = _get_json(BILLING_URL + "/charges")
    mine = [c for c in ledger["charges"] if c["key"] == ticket]
    summary = {
        "charges_for_this_run": len(mine),
        "charge_attempts_for_this_run": mine[0]["attempts"] if mine else 0,
        "amount_usd": mine[0]["amount_usd"] if mine else 0,
    }
    logger.info(f"RECONCILE: {summary}")
    return summary


def audit_activity(ctx: WorkflowActivityContext, event: dict) -> None:
    """Write one fact into the audit graph (Relate). Every write is a MERGE, so running
    this twice after a crash leaves the graph unchanged."""
    kind = event["kind"]
    if kind == "request":
        audit.record_request(event["run_id"], event["goal"], event["action"], event["amount_usd"])
    elif kind == "decision":
        audit.record_decision(event["run_id"], event["ticket"], event["approver"],
                              event["action"], event["amount_usd"], event["accepted"])
    elif kind == "charge":
        audit.record_charge(event["run_id"], event["ticket"], event["amount_usd"], event["attempts"])
    logger.info(f"AUDIT: wrote {kind} for run {event['run_id']} to the graph.")


# ── Workflow ─────────────────────────────────────────────────────────────────

def signoff_workflow(ctx: DaprWorkflowContext, goal: str):
    run_id = ctx.instance_id

    plan = yield ctx.call_activity(plan_activity, input=goal)
    ticket = make_ticket(run_id, plan["action"], plan["amount_usd"])

    yield ctx.call_activity(request_approval_activity, input={
        "run_id": run_id, "action": plan["action"], "amount_usd": plan["amount_usd"],
        "reason": plan["reason"], "planned_by": plan["planned_by"],
    })
    yield ctx.call_activity(audit_activity, input={
        "kind": "request", "run_id": run_id, "goal": goal,
        "action": plan["action"], "amount_usd": plan["amount_usd"],
    })

    timeout = ctx.create_timer(timedelta(minutes=60))
    approver = None
    refused = []
    for _ in range(MAX_APPROVAL_ATTEMPTS):
        approval_event = ctx.wait_for_external_event(APPROVAL_EVENT)
        winner = yield when_any([approval_event, timeout])
        if winner == timeout:
            return {"status": "expired", "run_id": run_id, "refused": refused}
        approval = approval_event.get_result()
        accepted = approval.get("ticket") == ticket
        yield ctx.call_activity(audit_activity, input={
            "kind": "decision", "run_id": run_id, "ticket": approval.get("ticket"),
            "approver": approval.get("approver"), "action": approval.get("action"),
            "amount_usd": approval.get("amount_usd"), "accepted": accepted,
        })
        if accepted:
            approver = approval.get("approver")
            break
        # Approved something else (different action or amount): do not spend.
        refused.append(approval)

    if approver is None:
        return {"status": "refused", "run_id": run_id, "refused": refused}

    charge = yield ctx.call_activity(charge_activity, input={
        "ticket": ticket, "action": plan["action"], "amount_usd": plan["amount_usd"],
    })
    summary = yield ctx.call_activity(reconcile_activity, input=ticket)
    yield ctx.call_activity(audit_activity, input={
        "kind": "charge", "run_id": run_id, "ticket": ticket,
        "amount_usd": summary["amount_usd"], "attempts": summary["charge_attempts_for_this_run"],
    })

    return {
        "status": "completed", "run_id": run_id, "approved_by": approver, "ticket": ticket,
        "action": plan["action"], "amount_usd": plan["amount_usd"],
        "planned_by": plan["planned_by"], "reason": plan["reason"],
        "refused_approvals": refused, "billing": summary,
    }
