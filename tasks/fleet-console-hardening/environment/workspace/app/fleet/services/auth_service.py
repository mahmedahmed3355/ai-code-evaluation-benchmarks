"""Login, token refresh, logout and password reset."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .. import db
from ..config import get_settings
from ..security import passwords, tokens
from . import audit
from .common import BadRequest, NotFound, Principal, Unauthorized, Unprocessable

# A dummy hash so that unknown e-mail addresses take as long as wrong passwords.
_DUMMY_HASH: str | None = None


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = passwords.hash_password("dummy-password-for-timing")
    return _DUMMY_HASH


def get_user(conn: sqlite3.Connection, user_id: str) -> dict[str, Any] | None:
    return db.fetch_one(conn, "SELECT * FROM users WHERE id = ?", (user_id,))


def get_user_by_email(conn: sqlite3.Connection, email: str) -> dict[str, Any] | None:
    return db.fetch_one(conn, "SELECT * FROM users WHERE email = ?", (email.strip().lower(),))


def principal_for_user(user: dict[str, Any], *, claims: dict[str, Any] | None = None, ip: str = "",
                       via: str = "jwt") -> Principal:
    claims = claims or {}
    return Principal(
        user_id=user["id"],
        tenant_id=user["tenant_id"],
        email=user["email"],
        role=user["role"],
        is_platform_admin=bool(user["is_platform_admin"]),
        actor_id=claims.get("act"),
        ip=ip,
        via=via,
        claims=claims,
    )


def _tenant_active(conn: sqlite3.Connection, tenant_id: str) -> bool:
    row = conn.execute("SELECT disabled FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
    return bool(row) and not row["disabled"]


def resolve_access_token(conn: sqlite3.Connection, token: str, *, ip: str = "") -> Principal:
    """Turn a Bearer access token into a principal (v2 API and device-free routes)."""
    try:
        claims = tokens.decode_access_token(token)
    except tokens.TokenError as exc:
        raise Unauthorized(str(exc)) from exc
    user = get_user(conn, claims["sub"])
    if user is None or user["disabled"] or not _tenant_active(conn, user["tenant_id"]):
        raise Unauthorized("account is disabled or no longer exists")
    if user["tenant_id"] != claims.get("tid"):
        raise Unauthorized("token tenant mismatch")
    changed = db.parse_iso(user["password_changed_at"])
    if changed and claims.get("iat", 0) < int(changed.timestamp()) - 1 and not claims.get("act"):
        raise Unauthorized("token issued before the last password change")
    return principal_for_user(user, claims=claims, ip=ip)


def _issue_pair(conn: sqlite3.Connection, user: dict[str, Any], family_id: str, user_agent: str = "") -> dict[str, Any]:
    access = tokens.issue_access_token(user)
    refresh = tokens.issue_refresh_token(user, family_id)
    db.insert(
        conn,
        "refresh_tokens",
        {
            "jti": refresh.jti,
            "user_id": user["id"],
            "family_id": family_id,
            "issued_at": db.now_iso(),
            "expires_at": db.iso_in(get_settings().refresh_ttl),
            "revoked_at": None,
            "replaced_by": None,
            "user_agent": user_agent[:200],
        },
    )
    return {
        "access_token": access.token,
        "refresh_token": refresh.token,
        "token_type": "bearer",
        "expires_in": get_settings().access_ttl,
        "_refresh_jti": refresh.jti,
    }


def login(conn: sqlite3.Connection, email: str, password: str, *, ip: str = "", user_agent: str = "") -> dict[str, Any]:
    user = get_user_by_email(conn, email)
    if user is None:
        passwords.verify_password(password, _dummy_hash())
        raise Unauthorized("invalid email or password")
    if not passwords.verify_password(password, user["password_hash"]):
        audit.record(conn, "auth.login_failed", tenant_id=user["tenant_id"], actor_id=user["id"],
                     actor_email=user["email"], target_type="user", target_id=user["id"], ip=ip)
        raise Unauthorized("invalid email or password")
    if user["disabled"] or not _tenant_active(conn, user["tenant_id"]):
        raise Unauthorized("account is disabled")
    with db.transaction(conn, immediate=True):
        pair = _issue_pair(conn, user, db.new_id("fam"), user_agent)
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (db.now_iso(), user["id"]))
    audit.record(conn, "auth.login", tenant_id=user["tenant_id"], actor_id=user["id"],
                 actor_email=user["email"], target_type="user", target_id=user["id"], ip=ip)
    pair.pop("_refresh_jti", None)
    return pair


def refresh(conn: sqlite3.Connection, refresh_token: str, *, ip: str = "", user_agent: str = "") -> dict[str, Any]:
    try:
        claims = tokens.decode_refresh_token(refresh_token)
    except tokens.TokenError as exc:
        raise Unauthorized(str(exc)) from exc
    with db.transaction(conn, immediate=True):
        row = db.fetch_one(conn, "SELECT * FROM refresh_tokens WHERE jti = ?", (claims["jti"],))
        if row is None or row["user_id"] != claims["sub"]:
            raise Unauthorized("unknown refresh token")
        expires = db.parse_iso(row["expires_at"])
        if expires and expires < db.utcnow():
            raise Unauthorized("refresh token expired")
        if row["revoked_at"] is not None:
            raise Unauthorized("refresh token revoked")
        user = get_user(conn, row["user_id"])
        if user is None or user["disabled"] or not _tenant_active(conn, user["tenant_id"]):
            raise Unauthorized("account is disabled")
        pair = _issue_pair(conn, user, row["family_id"], user_agent)
    pair.pop("_refresh_jti", None)
    return pair


def logout(conn: sqlite3.Connection, refresh_token: str) -> None:
    try:
        claims = tokens.decode_refresh_token(refresh_token)
    except tokens.TokenError as exc:
        raise Unauthorized(str(exc)) from exc
    row = db.fetch_one(conn, "SELECT family_id FROM refresh_tokens WHERE jti = ?", (claims["jti"],))
    if row is None:
        return
    conn.execute(
        "UPDATE refresh_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL",
        (db.now_iso(), row["family_id"]),
    )


def revoke_all_sessions(conn: sqlite3.Connection, user_id: str) -> None:
    conn.execute(
        "UPDATE refresh_tokens SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
        (db.now_iso(), user_id),
    )


def _set_password(conn: sqlite3.Connection, user_id: str, new_password: str) -> None:
    problems = passwords.password_problems(new_password)
    if problems:
        raise Unprocessable("password " + "; ".join(problems))
    conn.execute(
        "UPDATE users SET password_hash = ?, password_changed_at = ? WHERE id = ?",
        (passwords.hash_password(new_password), db.now_iso(), user_id),
    )
    revoke_all_sessions(conn, user_id)


def change_password(conn: sqlite3.Connection, principal: Principal, current: str, new: str) -> None:
    user = get_user(conn, principal.user_id)
    if user is None:
        raise NotFound("user not found")
    if not passwords.verify_password(current, user["password_hash"]):
        raise BadRequest("current password is incorrect")
    with db.transaction(conn, immediate=True):
        _set_password(conn, user["id"], new)
    audit.record(conn, "auth.password_changed", principal=principal, target_type="user", target_id=user["id"])


def _deliver_mail(to: str, subject: str, body: dict[str, Any]) -> None:
    """Development mail transport: messages are written to the outbox dir."""
    settings = get_settings()
    message = {"to": to, "subject": subject, "created_at": db.now_iso(), **body}
    name = f"{db.utcnow().strftime('%Y%m%dT%H%M%S%f')}-{db.new_id('msg')}.json"
    path = settings.outbox_dir / name
    path.write_text(json.dumps(message, indent=2))


def request_password_reset(conn: sqlite3.Connection, email: str, *, ip: str = "") -> None:
    user = get_user_by_email(conn, email)
    if user is None or user["disabled"]:
        return  # do not reveal whether the address exists
    token = passwords.random_token()
    db.insert(
        conn,
        "password_resets",
        {
            "id": db.new_id("prs"),
            "user_id": user["id"],
            "token_hash": passwords.hash_token(token),
            "created_at": db.now_iso(),
            "expires_at": db.iso_in(get_settings().reset_token_ttl),
            "used_at": None,
        },
    )
    _deliver_mail(user["email"], "Reset your Fleet Console password",
                  {"kind": "password_reset", "token": token, "user_id": user["id"]})
    audit.record(conn, "auth.password_reset_requested", tenant_id=user["tenant_id"], actor_id=user["id"],
                 actor_email=user["email"], target_type="user", target_id=user["id"], ip=ip)


def confirm_password_reset(conn: sqlite3.Connection, token: str, new_password: str, *, ip: str = "") -> None:
    token_hash = passwords.hash_token(token)
    with db.transaction(conn, immediate=True):
        row = db.fetch_one(conn, "SELECT * FROM password_resets WHERE token_hash = ?", (token_hash,))
        if row is None:
            raise BadRequest("reset token is invalid")
        expires = db.parse_iso(row["expires_at"])
        if expires is None or expires < db.utcnow():
            raise BadRequest("reset token has expired")
        conn.execute("UPDATE password_resets SET used_at = ? WHERE id = ?", (db.now_iso(), row["id"]))
        _set_password(conn, row["user_id"], new_password)
        user = get_user(conn, row["user_id"])
    audit.record(conn, "auth.password_reset", tenant_id=user["tenant_id"], actor_id=user["id"],
                 actor_email=user["email"], target_type="user", target_id=user["id"], ip=ip)
