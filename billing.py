"""Fake cloud-billing service (a sandbox, no real money).

Runs as its OWN process so it survives when the workflow app is killed.
A charge is deduplicated by its idempotency key: sending the same key twice
returns the first charge and does not create a second one.
"""
import sqlite3
import time
from fastapi import FastAPI
from pydantic import BaseModel

DB = "billing.db"
app = FastAPI()


def db():
    conn = sqlite3.connect(DB)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS charges ("
        "key TEXT PRIMARY KEY, action TEXT, amount_usd REAL, created REAL, attempts INTEGER)"
    )
    return conn


class Charge(BaseModel):
    key: str
    action: str
    amount_usd: float


@app.post("/charge")
def charge(c: Charge):
    conn = db()
    with conn:
        row = conn.execute("SELECT action, amount_usd, attempts FROM charges WHERE key=?", (c.key,)).fetchone()
        if row:
            conn.execute("UPDATE charges SET attempts = attempts + 1 WHERE key=?", (c.key,))
            return {"charged": False, "duplicate": True, "key": c.key,
                    "action": row[0], "amount_usd": row[1], "attempts": row[2] + 1}
        conn.execute("INSERT INTO charges VALUES (?,?,?,?,1)", (c.key, c.action, c.amount_usd, time.time()))
    return {"charged": True, "duplicate": False, "key": c.key,
            "action": c.action, "amount_usd": c.amount_usd, "attempts": 1}


@app.get("/charges")
def charges():
    rows = db().execute("SELECT key, action, amount_usd, attempts FROM charges ORDER BY created").fetchall()
    return {
        "charge_count": len(rows),
        "total_usd": round(sum(r[2] for r in rows), 2),
        "charge_attempts": sum(r[3] for r in rows),
        "charges": [{"key": r[0], "action": r[1], "amount_usd": r[2], "attempts": r[3]} for r in rows],
    }
