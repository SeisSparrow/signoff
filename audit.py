"""Audit trail as a graph, in Relate (Neo4j's embedded graph database).

    (:Goal)-[:NEEDS]->(:SpendRequest)<-[:FOR]-(:Approval)-[:AUTHORIZED]->(:Charge)
                      (:SpendRequest)-[:PAID_BY]->(:Charge)

Every write is a MERGE, so an activity that runs twice after a crash leaves one
node, not two. Relate syncs each commit to its write-ahead log before returning,
so committed rows survive a kill -9.

A Relate handle belongs to the thread that opened it and a file takes one writer,
so each call opens the file, runs, and closes, under one lock.
"""
import os
import threading

import relate

GRAPH_PATH = os.environ.get("AUDIT_GRAPH", "audit.rl")
_lock = threading.Lock()


def _run(cypher: str, params: dict) -> list:
    with _lock:
        db = relate.Database(GRAPH_PATH)
        try:
            return db.execute(cypher, params).data
        finally:
            db.close()


def record_request(run_id: str, goal: str, action: str, amount_usd: float) -> None:
    _run(
        "MERGE (g:Goal {run_id: $run_id}) SET g.text = $goal "
        "MERGE (r:SpendRequest {run_id: $run_id}) SET r.action = $action, r.amount_usd = $amount "
        "MERGE (g)-[:NEEDS]->(r)",
        {"run_id": run_id, "goal": goal, "action": action, "amount": amount_usd},
    )


def record_decision(run_id: str, ticket: str, approver: str, action: str,
                    amount_usd: float, accepted: bool) -> None:
    _run(
        "MATCH (r:SpendRequest {run_id: $run_id}) "
        "MERGE (a:Approval {run_id: $run_id, ticket: $ticket}) "
        "SET a.approver = $approver, a.action = $action, a.amount_usd = $amount, a.accepted = $accepted "
        "MERGE (a)-[:FOR]->(r)",
        {"run_id": run_id, "ticket": ticket, "approver": approver, "action": action,
         "amount": amount_usd, "accepted": accepted},
    )


def record_charge(run_id: str, ticket: str, amount_usd: float, attempts: int) -> None:
    _run(
        "MATCH (r:SpendRequest {run_id: $run_id}) "
        "MATCH (a:Approval {run_id: $run_id, ticket: $ticket}) "
        "MERGE (c:Charge {ticket: $ticket}) SET c.amount_usd = $amount, c.attempts = $attempts "
        "MERGE (r)-[:PAID_BY]->(c) "
        "MERGE (a)-[:AUTHORIZED]->(c)",
        {"run_id": run_id, "ticket": ticket, "amount": amount_usd, "attempts": attempts},
    )


def who_approved(run_id: str) -> list:
    """One row per approval attempt: who, for how much, accepted or not, and what was charged."""
    return _run(
        "MATCH (g:Goal {run_id: $run_id})-[:NEEDS]->(r:SpendRequest) "
        "OPTIONAL MATCH (a:Approval)-[:FOR]->(r) "
        "OPTIONAL MATCH (a)-[:AUTHORIZED]->(c:Charge) "
        "RETURN g.text AS goal, r.action AS action, r.amount_usd AS requested_usd, "
        "a.approver AS approver, a.amount_usd AS approved_usd, a.accepted AS accepted, "
        "c.amount_usd AS charged_usd, c.attempts AS charge_attempts "
        "ORDER BY accepted",
        {"run_id": run_id},
    )
