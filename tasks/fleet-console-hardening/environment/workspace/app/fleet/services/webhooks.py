"""Customer webhooks and their delivery records.

Deliveries are performed by the worker (``webhook_delivery`` jobs). The API
validates destinations when a webhook is created or changed; the worker
re-validates on every attempt because DNS answers can change.
"""
from __future__ import annotations

import secrets
import sqlite3
from typing import Any

from .. import db
from ..security import egress
from . import audit, jobs
from .common import NotFound, Principal, Unprocessable, page_bounds

EVENTS = (
    "alert.created",
    "device.created",
    "device.offline",
    "export.completed",
    "ota.rollout_created",
    "firmware.imported",
    "webhook.test",
)


def present(hook: dict[str, Any], *, include_secret: bool = False) -> dict[str, Any]:
    data = {
        "id": hook["id"],
        "url": hook["url"],
        "events": [e for e in hook["events"].split(",") if e],
        "description": hook["description"],
        "active": bool(hook["active"]),
        "created_by": hook["created_by"],
        "created_at": hook["created_at"],
        "secret_hint": hook["secret"][:4] + "…",
    }
    if include_secret:
        data["secret"] = hook["secret"]
    return data


def _validate_events(events: list[str]) -> str:
    if not events:
        raise Unprocessable("subscribe to at least one event")
    unknown = [e for e in events if e not in EVENTS]
    if unknown:
        raise Unprocessable(f"unknown events: {', '.join(unknown)}")
    return ",".join(sorted(set(events)))


def validate_destination(url: str) -> str:
    url = url.strip()
    if len(url) > 2000:
        raise Unprocessable("URL is too long")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise Unprocessable("webhook URL must be http(s)")
    return url


def get_webhook(conn: sqlite3.Connection, tenant_id: str, webhook_id: str) -> dict[str, Any]:
    row = db.fetch_one(conn, "SELECT * FROM webhooks WHERE id = ? AND tenant_id = ?", (webhook_id, tenant_id))
    if row is None:
        raise NotFound("webhook not found")
    return row


def list_webhooks(conn: sqlite3.Connection, tenant_id: str) -> list[dict[str, Any]]:
    rows = db.fetch_all(conn, "SELECT * FROM webhooks WHERE tenant_id = ? ORDER BY created_at", (tenant_id,))
    return [present(r) for r in rows]


def create_webhook(conn: sqlite3.Connection, principal: Principal, url: str, events: list[str],
                   description: str = "") -> dict[str, Any]:
    principal.require_role("admin")
    row = {
        "id": db.new_id("whk"),
        "tenant_id": principal.tenant_id,
        "url": validate_destination(url),
        "secret": "whsec_" + secrets.token_urlsafe(24),
        "events": _validate_events(events),
        "description": description,
        "active": 1,
        "created_by": principal.user_id,
        "created_at": db.now_iso(),
    }
    db.insert(conn, "webhooks", row)
    audit.record(conn, "webhook.created", principal=principal, target_type="webhook", target_id=row["id"],
                 details={"url": row["url"], "events": row["events"]})
    return present(row, include_secret=True)


def update_webhook(conn: sqlite3.Connection, principal: Principal, webhook_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    principal.require_role("admin")
    get_webhook(conn, principal.tenant_id, webhook_id)
    values: dict[str, Any] = {}
    if changes.get("url") is not None:
        values["url"] = validate_destination(changes["url"])
    if changes.get("events") is not None:
        values["events"] = _validate_events(changes["events"])
    if changes.get("description") is not None:
        values["description"] = changes["description"]
    if changes.get("active") is not None:
        values["active"] = 1 if changes["active"] else 0
    db.update(conn, "webhooks", webhook_id, values, tenant_id=principal.tenant_id)
    audit.record(conn, "webhook.updated", principal=principal, target_type="webhook", target_id=webhook_id,
                 details={"fields": sorted(values)})
    return present(get_webhook(conn, principal.tenant_id, webhook_id))


def delete_webhook(conn: sqlite3.Connection, principal: Principal, webhook_id: str) -> None:
    principal.require_role("admin")
    get_webhook(conn, principal.tenant_id, webhook_id)
    conn.execute("DELETE FROM webhooks WHERE id = ? AND tenant_id = ?", (webhook_id, principal.tenant_id))
    audit.record(conn, "webhook.deleted", principal=principal, target_type="webhook", target_id=webhook_id)


def _queue_delivery(conn: sqlite3.Connection, hook: dict[str, Any], event: str, data: dict[str, Any]) -> dict[str, Any]:
    payload = {"event": event, "tenant_id": hook["tenant_id"], "created_at": db.now_iso(), "data": data}
    delivery = {
        "id": db.new_id("dlv"),
        "tenant_id": hook["tenant_id"],
        "webhook_id": hook["id"],
        "event": event,
        "payload": db.dumps(payload),
        "status": "pending",
        "response_status": None,
        "response_excerpt": None,
        "error": None,
        "attempts": 0,
        "created_at": db.now_iso(),
        "delivered_at": None,
    }
    db.insert(conn, "webhook_deliveries", delivery)
    jobs.enqueue(conn, "webhook_delivery", tenant_id=hook["tenant_id"], user_id=None,
                 params={"delivery_id": delivery["id"]})
    return delivery


def send_test(conn: sqlite3.Connection, principal: Principal, webhook_id: str) -> dict[str, Any]:
    principal.require_role("admin")
    hook = get_webhook(conn, principal.tenant_id, webhook_id)
    delivery = _queue_delivery(conn, hook, "webhook.test", {"message": "Test delivery from Fleet Console"})
    return present_delivery(delivery)


def emit(conn: sqlite3.Connection, tenant_id: str, event: str, data: dict[str, Any]) -> int:
    hooks = db.fetch_all(conn, "SELECT * FROM webhooks WHERE tenant_id = ? AND active = 1", (tenant_id,))
    count = 0
    for hook in hooks:
        if event in hook["events"].split(","):
            _queue_delivery(conn, hook, event, data)
            count += 1
    return count


def present_delivery(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "webhook_id": row["webhook_id"],
        "event": row["event"],
        "payload": db.loads(row["payload"], {}),
        "status": row["status"],
        "response_status": row["response_status"],
        "response_excerpt": row["response_excerpt"],
        "error": row["error"],
        "attempts": row["attempts"],
        "created_at": row["created_at"],
        "delivered_at": row["delivered_at"],
    }


def list_deliveries(conn: sqlite3.Connection, tenant_id: str, webhook_id: str, *, limit: int | None = None,
                    offset: int | None = None, max_page: int = 200) -> list[dict[str, Any]]:
    get_webhook(conn, tenant_id, webhook_id)
    limit, offset = page_bounds(limit, offset, default=50, maximum=max_page)
    rows = db.fetch_all(
        conn,
        "SELECT * FROM webhook_deliveries WHERE webhook_id = ? AND tenant_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (webhook_id, tenant_id, limit, offset),
    )
    return [present_delivery(r) for r in rows]
