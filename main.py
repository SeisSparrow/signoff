"""HTTP front for the Sign-off workflow."""
import json
import logging
import os
import uuid

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dapr.ext.workflow import WorkflowRuntime, DaprWorkflowClient

from workflow import (
    APPROVAL_EVENT, PENDING_DIR, make_ticket, signoff_workflow,
    plan_activity, request_approval_activity, charge_activity, reconcile_activity,
    audit_activity,
)
import audit

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("signoff.api")


class _DropYieldLines(logging.Filter):
    """Hide the workflow library's per-step 'Orchestrator yielded' lines.

    They print twice for every step and bury this app's own PLAN / WAITING /
    CHARGE lines. Everything else from the library still prints.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return "Orchestrator yielded" not in record.getMessage()


logging.getLogger("durabletask-worker").addFilter(_DropYieldLines())

app = FastAPI()

workflow_runtime = WorkflowRuntime()
workflow_runtime.register_workflow(signoff_workflow)
workflow_runtime.register_activity(plan_activity)
workflow_runtime.register_activity(request_approval_activity)
workflow_runtime.register_activity(charge_activity)
workflow_runtime.register_activity(reconcile_activity)
workflow_runtime.register_activity(audit_activity)
workflow_runtime.start()

workflow_client = DaprWorkflowClient()


class StartRequest(BaseModel):
    goal: str
    id: str | None = None


class ApproveRequest(BaseModel):
    approver: str
    action: str
    amount_usd: float


@app.post("/signoff/start")
def start(request: StartRequest):
    run_id = request.id
    if not run_id:
        run_id = "run-" + uuid.uuid4().hex[:8]
    workflow_client.schedule_new_workflow(workflow=signoff_workflow, input=request.goal, instance_id=run_id)
    return {"run_id": run_id}


@app.get("/signoff/pending/{run_id}")
def pending(run_id: str):
    path = os.path.join(PENDING_DIR, run_id + ".json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="nothing pending for this run yet")
    with open(path) as f:
        return json.load(f)


@app.post("/signoff/approve/{run_id}")
def approve(run_id: str, request: ApproveRequest):
    """The approver states the action and amount they saw. The ticket is derived from that,
    so an approval for a different amount can never unlock the real charge."""
    ticket = make_ticket(run_id, request.action, request.amount_usd)
    workflow_client.raise_workflow_event(instance_id=run_id, event_name=APPROVAL_EVENT, data={
        "approver": request.approver, "action": request.action,
        "amount_usd": request.amount_usd, "ticket": ticket,
    })
    return {"run_id": run_id, "ticket": ticket, "sent": True}


@app.get("/signoff/status/{run_id}")
def status(run_id: str):
    state = workflow_client.get_workflow_state(instance_id=run_id)
    if not state:
        raise HTTPException(status_code=404, detail="no such run")
    output = None
    if state.serialized_output:
        output = json.loads(state.serialized_output)
    return {"run_id": run_id, "status": str(state.runtime_status), "output": output}


@app.get("/signoff/audit/{run_id}")
def audit_trail(run_id: str):
    """Who approved this spend, for how much, and what was actually charged.
    Answered by one Cypher query over the audit graph."""
    rows = audit.who_approved(run_id)
    if not rows:
        raise HTTPException(status_code=404, detail="no audit trail for this run")
    return {"run_id": run_id, "trail": rows}


@app.post("/crash/kill")
def kill():
    logger.warning(">>> crash: killing this process now")
    os._exit(1)
