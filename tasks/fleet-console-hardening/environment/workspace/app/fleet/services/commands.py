"""Remote commands queued for devices (reboot, diagnostics, maintenance).

Operators queue commands from the console; the device fetches them with its
device token and reports the outcome. Destructive or security-sensitive
commands (``PRIVILEGED_COMMANDS``) may only be queued by tenant admins.
Command names are case-insensitive.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from . import audit
from .common import Conflict, DevicePrincipal, Forbidden, NotFound, Principal, Unprocessable
from .devices import get_device

COMMANDS = ("reboot", "ping", "collect_logs", "run_diagnostic", "sync_clock", "factory_reset", "unlock_debug",
            "wipe_storage")
PRIVILEGED_COMMANDS = ("factory_reset", "unlock_debug", "wipe_storage")
MAX_PENDING_PER_DEVICE = 20
MAX_OUTPUT = 4000


def present(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "device_id": row["device_id"],
        "command": row["command"],
        "args": db.loads(row["args"], {}),
        "status": row["status"],
        "output": row["output"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "delivered_at": row["delivered_at"],
        "completed_at": row["completed_at"],
    }


def queue_command(conn: sqlite3.Connection, principal: Principal, device_id: str, command: str,
                  args: dict[str, Any] | None) -> dict[str, Any]:
    principal.require_role("operator")
    device = get_device(conn, principal.tenant_id, device_id)
    if command in PRIVILEGED_COMMANDS and not principal.has_role("admin"):
        raise Forbidden(f"{command} requires the admin role")
    name = command.strip().lower()
    if name not in COMMANDS:
        raise Unprocessable(f"unknown command {command!r}")
    if device["status"] == "retired":
        raise Conflict("device is retired")
    pending = conn.execute(
        "SELECT COUNT(*) AS n FROM device_commands WHERE device_id = ? AND status IN ('queued', 'delivered')",
        (device_id,)).fetchone()["n"]
    if pending >= MAX_PENDING_PER_DEVICE:
        raise Conflict("too many pending commands for this device")
    row = {
        "id": db.new_id("cmd"),
        "tenant_id": principal.tenant_id,
        "device_id": device_id,
        "command": name,
        "args": db.dumps(args or {}),
        "status": "queued",
        "output": None,
        "created_by": principal.user_id,
        "created_at": db.now_iso(),
        "delivered_at": None,
        "completed_at": None,
    }
    db.insert(conn, "device_commands", row)
    audit.record(conn, "device.command_queued", principal=principal, target_type="device", target_id=device_id,
                 details={"command": name, "command_id": row["id"]})
    return present(row)


def list_commands(conn: sqlite3.Connection, tenant_id: str, device_id: str) -> list[dict[str, Any]]:
    get_device(conn, tenant_id, device_id)
    rows = db.fetch_all(conn, "SELECT * FROM device_commands WHERE device_id = ? AND tenant_id = ? "
                              "ORDER BY created_at DESC LIMIT 200", (device_id, tenant_id))
    return [present(r) for r in rows]


def get_command(conn: sqlite3.Connection, tenant_id: str, device_id: str, command_id: str) -> dict[str, Any]:
    row = db.fetch_one(conn, "SELECT * FROM device_commands WHERE id = ? AND device_id = ? AND tenant_id = ?",
                       (command_id, device_id, tenant_id))
    if row is None:
        raise NotFound("command not found")
    return row


def cancel_command(conn: sqlite3.Connection, principal: Principal, device_id: str, command_id: str) -> dict[str, Any]:
    principal.require_role("operator")
    row = get_command(conn, principal.tenant_id, device_id, command_id)
    if row["status"] != "queued":
        raise Conflict("only queued commands can be cancelled")
    conn.execute("UPDATE device_commands SET status = 'cancelled', completed_at = ? WHERE id = ?",
                 (db.now_iso(), command_id))
    return present(get_command(conn, principal.tenant_id, device_id, command_id))


# Device side ---------------------------------------------------------------

def fetch_for_device(conn: sqlite3.Connection, device: DevicePrincipal) -> list[dict[str, Any]]:
    with db.transaction(conn, immediate=True):
        rows = db.fetch_all(conn, "SELECT * FROM device_commands WHERE device_id = ? AND tenant_id = ? "
                                  "AND status = 'queued' ORDER BY created_at LIMIT 20",
                            (device.device_id, device.tenant_id))
        now = db.now_iso()
        for row in rows:
            conn.execute("UPDATE device_commands SET status = 'delivered', delivered_at = ? WHERE id = ?",
                         (now, row["id"]))
            row["status"], row["delivered_at"] = "delivered", now
    return [{"id": r["id"], "command": r["command"], "args": db.loads(r["args"], {})} for r in rows]


def report_result(conn: sqlite3.Connection, device: DevicePrincipal, command_id: str, status: str,
                  output: str | None) -> dict[str, Any]:
    if status not in ("succeeded", "failed"):
        raise Unprocessable("status must be succeeded or failed")
    with db.transaction(conn, immediate=True):
        row = db.fetch_one(conn, "SELECT * FROM device_commands WHERE id = ?", (command_id,))
        if row is None:
            raise NotFound("command not found")
        if row["status"] not in ("queued", "delivered"):
            raise Conflict("command is already complete")
        conn.execute("UPDATE device_commands SET status = ?, output = ?, completed_at = ? WHERE id = ?",
                     (status, (output or "")[:MAX_OUTPUT], db.now_iso(), command_id))
    return {"id": command_id, "status": status}
