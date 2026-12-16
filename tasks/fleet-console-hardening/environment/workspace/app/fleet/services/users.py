"""Tenant user management: listing, invitations, role changes, profiles."""
from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from ..config import get_settings
from ..security import passwords
from . import audit
from .auth_service import _deliver_mail, get_user, revoke_all_sessions
from .common import (
    ROLE_RANK,
    ROLES,
    BadRequest,
    Conflict,
    Forbidden,
    NotFound,
    Principal,
    Unprocessable,
    page_bounds,
    role_at_most,
)

PUBLIC_USER_FIELDS = (
    "id", "tenant_id", "email", "name", "role", "is_platform_admin", "disabled",
    "timezone", "locale", "last_login_at", "created_at",
)

# Fields a user may change on their own profile.
SELF_EDITABLE_FIELDS = ("name", "timezone", "locale")


def present(user: dict[str, Any]) -> dict[str, Any]:
    data = {key: user.get(key) for key in PUBLIC_USER_FIELDS}
    data["is_platform_admin"] = bool(data["is_platform_admin"])
    data["disabled"] = bool(data["disabled"])
    return data


def list_users(conn: sqlite3.Connection, tenant_id: str, *, limit: int | None = None, offset: int | None = None,
               fields: list[str] | None = None) -> list[dict[str, Any]]:
    settings = get_settings()
    limit, offset = page_bounds(limit, offset, default=settings.default_page_size, maximum=settings.max_page_size)
    rows = db.fetch_all(
        conn,
        "SELECT * FROM users WHERE tenant_id = ? ORDER BY created_at, email LIMIT ? OFFSET ?",
        (tenant_id, limit, offset),
    )
    if fields:
        allowed = tuple(db.table_columns(conn, "users"))
        return [select_fields(r, fields, allowed) for r in rows]
    return [present(r) for r in rows]


def select_fields(row: dict[str, Any], fields: list[str], allowed: tuple[str, ...]) -> dict[str, Any]:
    """Sparse fieldsets (``?fields=id,email``) for list endpoints."""
    unknown = [f for f in fields if f not in allowed]
    if unknown:
        raise Unprocessable(f"unknown fields: {', '.join(unknown)}")
    return {f: row[f] for f in dict.fromkeys(fields)}


def get_tenant_user(conn: sqlite3.Connection, tenant_id: str, user_id: str) -> dict[str, Any]:
    user = db.fetch_one(conn, "SELECT * FROM users WHERE id = ? AND tenant_id = ?", (user_id, tenant_id))
    if user is None:
        raise NotFound("user not found")
    return user


PROFILE_FIELDS = SELF_EDITABLE_FIELDS + ("role", "is_platform_admin", "disabled")


def update_profile(conn: sqlite3.Connection, principal: Principal, changes: dict[str, Any]) -> dict[str, Any]:
    values = {key: changes[key] for key in PROFILE_FIELDS if key in changes and changes[key] is not None}
    if "is_platform_admin" in values:
        values["is_platform_admin"] = 1 if values["is_platform_admin"] else 0
    if "disabled" in values:
        values["disabled"] = 1 if values["disabled"] else 0
    if values:
        db.update(conn, "users", principal.user_id, values)
        audit.record(conn, "user.profile_updated", principal=principal, target_type="user",
                     target_id=principal.user_id, details={"fields": sorted(values)})
    user = get_user(conn, principal.user_id)
    return present(user)


def _owner_count(conn: sqlite3.Connection, tenant_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM users WHERE tenant_id = ? AND role = 'owner' AND disabled = 0",
        (tenant_id,),
    ).fetchone()
    return row["n"]


def _check_can_assign(principal: Principal, role: str) -> None:
    if role not in ROLE_RANK:
        raise Unprocessable(f"role must be one of {', '.join(ROLES)}")


def change_user(conn: sqlite3.Connection, principal: Principal, user_id: str, *, role: str | None = None,
                disabled: bool | None = None, name: str | None = None) -> dict[str, Any]:
    principal.require_role("admin")
    with db.transaction(conn, immediate=True):
        target = get_tenant_user(conn, principal.tenant_id, user_id)
        if not role_at_most(principal.role, target["role"]):
            raise Forbidden("cannot modify a user with a higher role than your own")
        values: dict[str, Any] = {}
        if role is not None and role != target["role"]:
            _check_can_assign(principal, role)
            if target["id"] == principal.user_id:
                raise Forbidden("you cannot change your own role")
            if target["role"] == "owner" and _owner_count(conn, principal.tenant_id) <= 1:
                raise Conflict("a tenant must keep at least one owner")
            values["role"] = role
        if disabled is not None and bool(disabled) != bool(target["disabled"]):
            if target["id"] == principal.user_id:
                raise Forbidden("you cannot disable yourself")
            if disabled and target["role"] == "owner" and _owner_count(conn, principal.tenant_id) <= 1:
                raise Conflict("a tenant must keep at least one owner")
            values["disabled"] = 1 if disabled else 0
        if name is not None:
            values["name"] = name
        if values:
            db.update(conn, "users", user_id, values, tenant_id=principal.tenant_id)
            if values.get("disabled") or "role" in values:
                revoke_all_sessions(conn, user_id)
    if "role" in values:
        audit.record(conn, "user.role_changed", principal=principal, target_type="user", target_id=user_id,
                     details={"from": target["role"], "to": values["role"]})
    if "disabled" in values:
        audit.record(conn, "user.disabled" if values["disabled"] else "user.enabled", principal=principal,
                     target_type="user", target_id=user_id)
    return present(get_tenant_user(conn, principal.tenant_id, user_id))


def delete_user(conn: sqlite3.Connection, principal: Principal, user_id: str) -> None:
    principal.require_role("admin")
    target = get_tenant_user(conn, principal.tenant_id, user_id)
    if target["id"] == principal.user_id:
        raise Forbidden("you cannot delete yourself")
    if not role_at_most(principal.role, target["role"]):
        raise Forbidden("cannot delete a user with a higher role than your own")
    if target["role"] == "owner" and _owner_count(conn, principal.tenant_id) <= 1:
        raise Conflict("a tenant must keep at least one owner")
    with db.transaction(conn, immediate=True):
        # Users are soft-deleted: audit history keeps pointing at them.
        conn.execute(
            "UPDATE users SET disabled = 1, email = ? WHERE id = ? AND tenant_id = ?",
            (f"deleted+{target['id']}@invalid.fleet.test", user_id, principal.tenant_id),
        )
        revoke_all_sessions(conn, user_id)
    audit.record(conn, "user.deleted", principal=principal, target_type="user", target_id=user_id,
                 details={"email": target["email"]})


# Invitations --------------------------------------------------------------

def _present_invitation(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in ("id", "email", "role", "invited_by", "created_at", "expires_at",
                                      "accepted_at", "revoked_at")}


def invite(conn: sqlite3.Connection, principal: Principal, email: str, role: str) -> dict[str, Any]:
    principal.require_role("admin")
    _check_can_assign(principal, role)
    if db.fetch_one(conn, "SELECT id FROM users WHERE email = ?", (email,)):
        raise Conflict("a user with this email already exists")
    token = passwords.random_token()
    row = {
        "id": db.new_id("inv"),
        "tenant_id": principal.tenant_id,
        "email": email,
        "role": role,
        "token_hash": passwords.hash_token(token),
        "invited_by": principal.user_id,
        "created_at": db.now_iso(),
        "expires_at": db.iso_in(get_settings().invite_ttl),
        "accepted_at": None,
        "revoked_at": None,
    }
    db.insert(conn, "invitations", row)
    _deliver_mail(email, "You have been invited to Fleet Console",
                  {"kind": "invitation", "token": token, "invitation_id": row["id"], "tenant_id": principal.tenant_id})
    audit.record(conn, "user.invited", principal=principal, target_type="invitation", target_id=row["id"],
                 details={"email": email, "role": role})
    return _present_invitation(row)


def list_invitations(conn: sqlite3.Connection, tenant_id: str) -> list[dict[str, Any]]:
    rows = db.fetch_all(
        conn, "SELECT * FROM invitations WHERE tenant_id = ? ORDER BY created_at DESC LIMIT 200", (tenant_id,)
    )
    return [_present_invitation(r) for r in rows]


def revoke_invitation(conn: sqlite3.Connection, principal: Principal, invitation_id: str) -> None:
    principal.require_role("admin")
    changed = conn.execute(
        "UPDATE invitations SET revoked_at = ? WHERE id = ? AND tenant_id = ? AND accepted_at IS NULL AND revoked_at IS NULL",
        (db.now_iso(), invitation_id, principal.tenant_id),
    ).rowcount
    if not changed:
        raise NotFound("invitation not found or no longer pending")
    audit.record(conn, "user.invitation_revoked", principal=principal, target_type="invitation", target_id=invitation_id)


def accept_invitation(conn: sqlite3.Connection, token: str, name: str, password: str) -> dict[str, Any]:
    problems = passwords.password_problems(password)
    if problems:
        raise Unprocessable("password " + "; ".join(problems))
    with db.transaction(conn, immediate=True):
        row = db.fetch_one(conn, "SELECT * FROM invitations WHERE token_hash = ?", (passwords.hash_token(token),))
        if row is None or row["accepted_at"] or row["revoked_at"]:
            raise BadRequest("invitation is invalid or no longer pending")
        expires = db.parse_iso(row["expires_at"])
        if expires is None or expires < db.utcnow():
            raise BadRequest("invitation has expired")
        if db.fetch_one(conn, "SELECT id FROM users WHERE email = ?", (row["email"],)):
            raise Conflict("a user with this email already exists")
        user = {
            "id": db.new_id("usr"),
            "tenant_id": row["tenant_id"],
            "email": row["email"],
            "name": name,
            "password_hash": passwords.hash_password(password),
            "role": row["role"],
            "is_platform_admin": 0,
            "disabled": 0,
            "timezone": "UTC",
            "locale": "en",
            "password_changed_at": None,
            "last_login_at": None,
            "created_at": db.now_iso(),
        }
        db.insert(conn, "users", user)
        conn.execute("UPDATE invitations SET accepted_at = ? WHERE id = ?", (db.now_iso(), row["id"]))
    audit.record(conn, "user.invitation_accepted", tenant_id=row["tenant_id"], actor_id=user["id"],
                 actor_email=user["email"], target_type="user", target_id=user["id"], details={"role": user["role"]})
    return present(user)


def create_user_direct(conn: sqlite3.Connection, tenant_id: str, email: str, password: str, role: str,
                       *, name: str = "", is_platform_admin: bool = False) -> dict[str, Any]:
    """Used by tenant provisioning and the CLI; not exposed to tenant admins."""
    if role not in ROLE_RANK:
        raise Unprocessable("invalid role")
    if db.fetch_one(conn, "SELECT id FROM users WHERE email = ?", (email,)):
        raise Conflict("a user with this email already exists")
    user = {
        "id": db.new_id("usr"),
        "tenant_id": tenant_id,
        "email": email,
        "name": name,
        "password_hash": passwords.hash_password(password),
        "role": role,
        "is_platform_admin": 1 if is_platform_admin else 0,
        "disabled": 0,
        "timezone": "UTC",
        "locale": "en",
        "password_changed_at": None,
        "last_login_at": None,
        "created_at": db.now_iso(),
    }
    db.insert(conn, "users", user)
    return user
