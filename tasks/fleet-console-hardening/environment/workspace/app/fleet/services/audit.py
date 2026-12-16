"""Tamper-evident audit log.

Entries form a hash chain: every entry stores the hash of the previous
entry, so editing or deleting a row is detectable with ``verify_chain``.
Only the free-text ``note`` column may be changed after the fact and it is
excluded from the hash for that reason.
"""
from __future__ import annotations

import hashlib
import sqlite3
from typing import Any

from .. import db
from .common import NotFound, Principal, page_bounds

GENESIS = "0" * 64
HASHED_FIELDS = (
    "id", "seq", "tenant_id", "actor_id", "actor_email", "action",
    "target_type", "target_id", "ip", "details", "prev_hash", "created_at",
)


def _entry_hash(entry: dict[str, Any]) -> str:
    material = "\x1f".join(str(entry.get(name) or "") for name in HASHED_FIELDS)
    return hashlib.sha256(material.encode()).hexdigest()


def record(
    conn: sqlite3.Connection,
    action: str,
    *,
    principal: Principal | None = None,
    tenant_id: str | None = None,
    target_type: str = "",
    target_id: str = "",
    details: dict[str, Any] | None = None,
    ip: str = "",
    actor_id: str | None = None,
    actor_email: str | None = None,
) -> str:
    with db.transaction(conn, immediate=True):
        last = conn.execute("SELECT seq, entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        entry: dict[str, Any] = {
            "id": db.new_id("aud"),
            "seq": (last["seq"] + 1) if last else 1,
            "tenant_id": tenant_id if tenant_id is not None else (principal.tenant_id if principal else None),
            "actor_id": actor_id or (principal.audit_actor if principal else None),
            "actor_email": actor_email or (principal.email if principal else None),
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "ip": ip or (principal.ip if principal else ""),
            "details": db.dumps(details or {}),
            "note": "",
            "prev_hash": last["entry_hash"] if last else GENESIS,
            "created_at": db.now_iso(),
        }
        if principal and principal.actor_id:
            extra = db.loads(entry["details"], {})
            extra["impersonated_user"] = principal.user_id
            entry["details"] = db.dumps(extra)
        entry["entry_hash"] = _entry_hash(entry)
        db.insert(conn, "audit_log", entry)
    return entry["id"]


def _present(row: dict[str, Any]) -> dict[str, Any]:
    row = dict(row)
    row["details"] = db.loads(row.get("details"), {})
    return row


def list_entries(conn: sqlite3.Connection, tenant_id: str, *, action: str | None = None,
                 target_id: str | None = None, limit: int | None = None, offset: int | None = None,
                 max_page: int = 200, default_page: int = 50) -> list[dict[str, Any]]:
    limit, offset = page_bounds(limit, offset, default=default_page, maximum=max_page)
    sql = "SELECT * FROM audit_log WHERE tenant_id = ?"
    params: list[Any] = [tenant_id]
    if action:
        sql += " AND action = ?"
        params.append(action)
    if target_id:
        sql += " AND target_id = ?"
        params.append(target_id)
    sql += " ORDER BY seq DESC LIMIT ? OFFSET ?"
    params += [limit, offset]
    return [_present(r) for r in db.fetch_all(conn, sql, params)]


def get_entry(conn: sqlite3.Connection, tenant_id: str, entry_id: str) -> dict[str, Any]:
    row = db.fetch_one(conn, "SELECT * FROM audit_log WHERE id = ?", (entry_id,))
    if not row:
        raise NotFound("audit entry not found")
    return _present(row)


def annotate(conn: sqlite3.Connection, tenant_id: str, entry_id: str, note: str) -> dict[str, Any]:
    get_entry(conn, tenant_id, entry_id)
    conn.execute("UPDATE audit_log SET note = ? WHERE id = ? AND tenant_id = ?", (note[:500], entry_id, tenant_id))
    return get_entry(conn, tenant_id, entry_id)


def verify_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    prev = GENESIS
    expected_seq = 1
    checked = 0
    for row in conn.execute("SELECT * FROM audit_log ORDER BY seq ASC"):
        entry = {key: row[key] for key in row.keys()}
        if entry["seq"] != expected_seq:
            return {"ok": False, "checked": checked, "broken_at": entry["id"], "reason": "sequence gap"}
        if entry["prev_hash"] != prev or _entry_hash(entry) != entry["entry_hash"]:
            return {"ok": False, "checked": checked, "broken_at": entry["id"], "reason": "hash mismatch"}
        prev = entry["entry_hash"]
        expected_seq += 1
        checked += 1
    return {"ok": True, "checked": checked}
