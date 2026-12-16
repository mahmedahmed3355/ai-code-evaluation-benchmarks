"""Sites and device groups."""
from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from ..config import get_settings
from . import audit
from .common import Conflict, NotFound, Principal, page_bounds


# Sites --------------------------------------------------------------------

def list_sites(conn: sqlite3.Connection, tenant_id: str, *, limit: int | None = None,
               offset: int | None = None) -> list[dict[str, Any]]:
    s = get_settings()
    limit, offset = page_bounds(limit, offset, default=s.default_page_size, maximum=s.max_page_size)
    return db.fetch_all(
        conn,
        """SELECT s.*, (SELECT COUNT(*) FROM devices d WHERE d.site_id = s.id) AS device_count
           FROM sites s WHERE s.tenant_id = ? ORDER BY s.name LIMIT ? OFFSET ?""",
        (tenant_id, limit, offset),
    )


def get_site(conn: sqlite3.Connection, tenant_id: str, site_id: str) -> dict[str, Any]:
    row = db.fetch_one(conn, "SELECT * FROM sites WHERE id = ? AND tenant_id = ?", (site_id, tenant_id))
    if row is None:
        raise NotFound("site not found")
    return row


def create_site(conn: sqlite3.Connection, principal: Principal, name: str, address: str, timezone: str) -> dict[str, Any]:
    principal.require_role("operator")
    row = {
        "id": db.new_id("site"),
        "tenant_id": principal.tenant_id,
        "name": name,
        "address": address,
        "timezone": timezone,
        "created_at": db.now_iso(),
    }
    db.insert(conn, "sites", row)
    audit.record(conn, "site.created", principal=principal, target_type="site", target_id=row["id"])
    return row


def update_site(conn: sqlite3.Connection, principal: Principal, site_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    principal.require_role("operator")
    get_site(conn, principal.tenant_id, site_id)
    values = {k: v for k, v in changes.items() if k in ("name", "address", "timezone") and v is not None}
    db.update(conn, "sites", site_id, values, tenant_id=principal.tenant_id)
    audit.record(conn, "site.updated", principal=principal, target_type="site", target_id=site_id,
                 details={"fields": sorted(values)})
    return get_site(conn, principal.tenant_id, site_id)


def delete_site(conn: sqlite3.Connection, principal: Principal, site_id: str) -> None:
    principal.require_role("admin")
    get_site(conn, principal.tenant_id, site_id)
    in_use = conn.execute("SELECT COUNT(*) AS n FROM devices WHERE site_id = ? AND tenant_id = ?",
                          (site_id, principal.tenant_id)).fetchone()["n"]
    if in_use:
        raise Conflict("site still has devices assigned")
    conn.execute("DELETE FROM sites WHERE id = ? AND tenant_id = ?", (site_id, principal.tenant_id))
    audit.record(conn, "site.deleted", principal=principal, target_type="site", target_id=site_id)


# Groups -------------------------------------------------------------------

def list_groups(conn: sqlite3.Connection, tenant_id: str, *, limit: int | None = None,
                offset: int | None = None) -> list[dict[str, Any]]:
    s = get_settings()
    limit, offset = page_bounds(limit, offset, default=s.default_page_size, maximum=s.max_page_size)
    return db.fetch_all(
        conn,
        """SELECT g.*, (SELECT COUNT(*) FROM devices d WHERE d.group_id = g.id) AS device_count
           FROM device_groups g WHERE g.tenant_id = ? ORDER BY g.name LIMIT ? OFFSET ?""",
        (tenant_id, limit, offset),
    )


def get_group(conn: sqlite3.Connection, tenant_id: str, group_id: str) -> dict[str, Any]:
    row = db.fetch_one(conn, "SELECT * FROM device_groups WHERE id = ? AND tenant_id = ?", (group_id, tenant_id))
    if row is None:
        raise NotFound("group not found")
    return row


def create_group(conn: sqlite3.Connection, principal: Principal, name: str, description: str) -> dict[str, Any]:
    principal.require_role("operator")
    row = {
        "id": db.new_id("grp"),
        "tenant_id": principal.tenant_id,
        "name": name,
        "description": description,
        "created_at": db.now_iso(),
    }
    db.insert(conn, "device_groups", row)
    audit.record(conn, "group.created", principal=principal, target_type="group", target_id=row["id"])
    return row


def update_group(conn: sqlite3.Connection, principal: Principal, group_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    principal.require_role("operator")
    get_group(conn, principal.tenant_id, group_id)
    values = {k: v for k, v in changes.items() if k in ("name", "description") and v is not None}
    db.update(conn, "device_groups", group_id, values, tenant_id=principal.tenant_id)
    audit.record(conn, "group.updated", principal=principal, target_type="group", target_id=group_id)
    return get_group(conn, principal.tenant_id, group_id)


def delete_group(conn: sqlite3.Connection, principal: Principal, group_id: str) -> None:
    principal.require_role("admin")
    get_group(conn, principal.tenant_id, group_id)
    with db.transaction(conn, immediate=True):
        conn.execute("UPDATE devices SET group_id = NULL WHERE group_id = ? AND tenant_id = ?",
                     (group_id, principal.tenant_id))
        conn.execute("DELETE FROM device_groups WHERE id = ? AND tenant_id = ?", (group_id, principal.tenant_id))
    audit.record(conn, "group.deleted", principal=principal, target_type="group", target_id=group_id)


def set_group_members(conn: sqlite3.Connection, principal: Principal, group_id: str, device_ids: list[str]) -> dict[str, Any]:
    principal.require_role("operator")
    get_group(conn, principal.tenant_id, group_id)
    with db.transaction(conn, immediate=True):
        for device_id in device_ids:
            owned = conn.execute("SELECT 1 FROM devices WHERE id = ? AND tenant_id = ?",
                                 (device_id, principal.tenant_id)).fetchone()
            if not owned:
                raise NotFound(f"device {device_id} not found")
        conn.execute("UPDATE devices SET group_id = NULL WHERE group_id = ? AND tenant_id = ?",
                     (group_id, principal.tenant_id))
        for device_id in device_ids:
            conn.execute("UPDATE devices SET group_id = ? WHERE id = ? AND tenant_id = ?",
                         (group_id, device_id, principal.tenant_id))
    audit.record(conn, "group.members_set", principal=principal, target_type="group", target_id=group_id,
                 details={"count": len(device_ids)})
    group = get_group(conn, principal.tenant_id, group_id)
    group["device_ids"] = [r["id"] for r in db.fetch_all(
        conn, "SELECT id FROM devices WHERE group_id = ? AND tenant_id = ? ORDER BY id", (group_id, principal.tenant_id))]
    return group
