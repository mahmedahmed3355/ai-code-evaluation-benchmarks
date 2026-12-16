"""Over-the-air update rollouts."""
from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from ..util import versions
from . import audit, webhooks
from .common import Conflict, DevicePrincipal, NotFound, Principal, Unprocessable
from .firmware import get_image
from .inventory import get_group

UPDATE_STATES = ("pending", "downloading", "installing", "installed", "failed", "cancelled")


def _targets(conn: sqlite3.Connection, tenant_id: str, device_ids: list[str] | None,
             group_id: str | None) -> list[dict[str, Any]]:
    if bool(device_ids) == bool(group_id):
        raise Unprocessable("target either device_ids or group_id")
    if group_id:
        get_group(conn, tenant_id, group_id)
        return db.fetch_all(conn, "SELECT * FROM devices WHERE group_id = ? AND tenant_id = ? ORDER BY id",
                            (group_id, tenant_id))
    devices = []
    for device_id in dict.fromkeys(device_ids or []):
        row = db.fetch_one(conn, "SELECT * FROM devices WHERE id = ? AND tenant_id = ?", (device_id, tenant_id))
        if row is None:
            raise NotFound(f"device {device_id} not found")
        devices.append(row)
    return devices


def check_upgrade_path(image: dict[str, Any], devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the devices that need this image. Downgrades are refused."""
    target = versions.Version.parse(image["version"])
    needed = []
    for device in devices:
        if device["model"] != image["model"]:
            raise Unprocessable(f"device {device['id']} is a {device['model']}, image is for {image['model']}")
        try:
            current = versions.Version.parse(device["fw_version"])
        except versions.VersionError:
            current = versions.Version(0, 0, 0)
        if target == current:
            continue
        needed.append(device)
    return needed


def create_rollout(conn: sqlite3.Connection, principal: Principal, *, firmware_id: str, name: str,
                   device_ids: list[str] | None = None, group_id: str | None = None) -> dict[str, Any]:
    principal.require_role("admin")
    image = get_image(conn, principal.tenant_id, firmware_id)
    devices = check_upgrade_path(image, _targets(conn, principal.tenant_id, device_ids, group_id))
    if not devices:
        raise Conflict("all targeted devices already run this version")
    rollout = {
        "id": db.new_id("ota"),
        "tenant_id": principal.tenant_id,
        "firmware_id": image["id"],
        "name": name,
        "status": "active",
        "created_by": principal.user_id,
        "created_at": db.now_iso(),
        "cancelled_at": None,
    }
    with db.transaction(conn, immediate=True):
        db.insert(conn, "ota_rollouts", rollout)
        for device in devices:
            conn.execute(
                "UPDATE device_updates SET status = 'cancelled', updated_at = ? WHERE device_id = ? AND status = 'pending'",
                (db.now_iso(), device["id"]),
            )
            db.insert(conn, "device_updates", {
                "id": db.new_id("upd"),
                "tenant_id": principal.tenant_id,
                "rollout_id": rollout["id"],
                "device_id": device["id"],
                "firmware_id": image["id"],
                "status": "pending",
                "updated_at": db.now_iso(),
            })
    audit.record(conn, "ota.rollout_created", principal=principal, target_type="rollout", target_id=rollout["id"],
                 details={"firmware_id": image["id"], "version": image["version"], "devices": len(devices)})
    webhooks.emit(conn, principal.tenant_id, "ota.rollout_created",
                  {"rollout_id": rollout["id"], "version": image["version"], "devices": len(devices)})
    return get_rollout(conn, principal.tenant_id, rollout["id"])


def get_rollout(conn: sqlite3.Connection, tenant_id: str, rollout_id: str) -> dict[str, Any]:
    rollout = db.fetch_one(conn, "SELECT * FROM ota_rollouts WHERE id = ? AND tenant_id = ?", (rollout_id, tenant_id))
    if rollout is None:
        raise NotFound("rollout not found")
    counts = db.fetch_all(
        conn, "SELECT status, COUNT(*) AS n FROM device_updates WHERE rollout_id = ? GROUP BY status", (rollout_id,)
    )
    rollout["progress"] = {row["status"]: row["n"] for row in counts}
    rollout["devices"] = db.fetch_all(
        conn, "SELECT device_id, status, updated_at FROM device_updates WHERE rollout_id = ? ORDER BY device_id",
        (rollout_id,),
    )
    return rollout


def list_rollouts(conn: sqlite3.Connection, tenant_id: str) -> list[dict[str, Any]]:
    return db.fetch_all(conn, "SELECT * FROM ota_rollouts WHERE tenant_id = ? ORDER BY created_at DESC LIMIT 200",
                        (tenant_id,))


def cancel_rollout(conn: sqlite3.Connection, principal: Principal, rollout_id: str) -> dict[str, Any]:
    principal.require_role("admin")
    rollout = get_rollout(conn, principal.tenant_id, rollout_id)
    if rollout["status"] != "active":
        raise Conflict("rollout is not active")
    with db.transaction(conn, immediate=True):
        conn.execute("UPDATE ota_rollouts SET status = 'cancelled', cancelled_at = ? WHERE id = ?",
                     (db.now_iso(), rollout_id))
        conn.execute("UPDATE device_updates SET status = 'cancelled', updated_at = ? WHERE rollout_id = ? AND status = 'pending'",
                     (db.now_iso(), rollout_id))
    audit.record(conn, "ota.rollout_cancelled", principal=principal, target_type="rollout", target_id=rollout_id)
    return get_rollout(conn, principal.tenant_id, rollout_id)


# Device side ---------------------------------------------------------------

def pending_update(conn: sqlite3.Connection, device: DevicePrincipal) -> dict[str, Any] | None:
    row = db.fetch_one(
        conn,
        """SELECT u.id AS update_id, u.status, f.id AS firmware_id, f.version, f.sha256, f.size, f.signature, f.manifest
           FROM device_updates u JOIN firmware_images f ON f.id = u.firmware_id
           WHERE u.device_id = ? AND u.tenant_id = ? AND u.status IN ('pending', 'downloading', 'installing')
           ORDER BY u.updated_at DESC LIMIT 1""",
        (device.device_id, device.tenant_id),
    )
    if row is None:
        return None
    row["manifest"] = db.loads(row["manifest"], {})
    row["download_path"] = f"/device/v1/firmware/{row['firmware_id']}"
    return row


def device_may_download(conn: sqlite3.Connection, device: DevicePrincipal, firmware_id: str) -> dict[str, Any]:
    row = db.fetch_one(
        conn,
        """SELECT f.* FROM device_updates u JOIN firmware_images f ON f.id = u.firmware_id
           WHERE u.device_id = ? AND u.tenant_id = ? AND u.firmware_id = ? AND u.status != 'cancelled'""",
        (device.device_id, device.tenant_id, firmware_id),
    )
    if row is None:
        raise NotFound("no update with this firmware is assigned to the device")
    return row


def report_status(conn: sqlite3.Connection, device: DevicePrincipal, update_id: str, status: str) -> dict[str, Any]:
    if status not in ("downloading", "installing", "installed", "failed"):
        raise Unprocessable("invalid status")
    row = db.fetch_one(conn, "SELECT * FROM device_updates WHERE id = ? AND device_id = ?", (update_id, device.device_id))
    if row is None:
        raise NotFound("update not found")
    with db.transaction(conn, immediate=True):
        conn.execute("UPDATE device_updates SET status = ?, updated_at = ? WHERE id = ?", (status, db.now_iso(), update_id))
        if status == "installed":
            image = db.fetch_one(conn, "SELECT version FROM firmware_images WHERE id = ?", (row["firmware_id"],))
            conn.execute("UPDATE devices SET fw_version = ? WHERE id = ?", (image["version"], device.device_id))
    return {"update_id": update_id, "status": status}
