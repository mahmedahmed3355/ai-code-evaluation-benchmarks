"""Webhook delivery job."""
from __future__ import annotations

import hashlib
import hmac
import sqlite3
import time
from typing import Any

import httpx

from ... import __version__, db
from ...config import get_settings
from ...security import egress

EXCERPT_BYTES = 512


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def run(conn: sqlite3.Connection, job: dict[str, Any]) -> dict[str, Any]:
    params = db.loads(job["params"], {})
    delivery = db.fetch_one(conn, "SELECT * FROM webhook_deliveries WHERE id = ? AND tenant_id = ?",
                            (params.get("delivery_id"), job["tenant_id"]))
    if delivery is None:
        return {"result": {"skipped": "delivery not found"}}
    hook = db.fetch_one(conn, "SELECT * FROM webhooks WHERE id = ? AND tenant_id = ?",
                        (delivery["webhook_id"], delivery["tenant_id"]))
    if hook is None or not hook["active"]:
        conn.execute("UPDATE webhook_deliveries SET status = 'skipped', error = ? WHERE id = ?",
                     ("webhook disabled or deleted", delivery["id"]))
        return {"result": {"skipped": "webhook inactive"}}

    body = delivery["payload"].encode()
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"FleetConsole-Webhooks/{__version__}",
        "X-Fleet-Event": delivery["event"],
        "X-Fleet-Delivery": delivery["id"],
        "X-Fleet-Signature": sign(hook["secret"], timestamp, body),
    }
    values: dict[str, Any] = {"attempts": delivery["attempts"] + 1}
    try:
        with httpx.Client(timeout=get_settings().webhook_timeout, follow_redirects=True, trust_env=False) as client:
            response = client.post(hook["url"], content=body, headers=headers)
    except httpx.HTTPError as exc:
        values.update(status="failed", error=f"{exc.__class__.__name__}")
    else:
        values.update(
            status="delivered" if 200 <= response.status_code < 300 else "failed",
            response_status=response.status_code,
            response_excerpt=response.content[:EXCERPT_BYTES].decode("utf-8", errors="replace"),
            delivered_at=db.now_iso(),
        )
    db.update(conn, "webhook_deliveries", delivery["id"], values)
    return {"result": {"delivery_id": delivery["id"], "status": values["status"]}}
