"""Tenant API keys for automation (CI pipelines, integrations, scripts).

A key is created by a tenant admin and carries a role (never above the
creator's own role) plus a list of scopes such as ``devices:read`` or
``firmware:write``. Keys are accepted by the v2 API only. A key stops working
when it is revoked, when it expires, when its tenant is disabled, or when the
user who created it is disabled or removed.

Scopes are ``<resource>:<action>`` where action is ``read`` or ``write``; a
``write`` scope also allows reading the same resource.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
from datetime import timedelta
from typing import Any

from .. import db
from . import audit
from .common import Forbidden, NotFound, Principal, Unauthorized, Unprocessable

KEY_PREFIX = "fak_"
SCOPE_RESOURCES = ("devices", "telemetry", "alerts", "firmware", "ota", "exports", "inventory", "webhooks")
SCOPE_ACTIONS = ("read", "write")
MAX_KEYS_PER_TENANT = 50
MAX_TTL_DAYS = 365

# First path segment under /api/v2 -> scope resource. Anything not listed here
# (users, invitations, tenant, billing, audit, auth, api-keys, platform admin
# ...) is not reachable with an API key at all.
PATH_RESOURCES = {
    "devices": "devices",
    "search": "devices",
    "dashboard": "devices",
    "telemetry": "telemetry",
    "reports": "telemetry",
    "alerts": "alerts",
    "alert-rules": "alerts",
    "firmware": "firmware",
    "ota": "ota",
    "exports": "exports",
    "jobs": "exports",
    "sites": "inventory",
    "groups": "inventory",
    "webhooks": "webhooks",
}


def looks_like_api_key(token: str) -> bool:
    return token.startswith(KEY_PREFIX)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _parse_scopes(scopes: list[str]) -> list[str]:
    if not scopes:
        raise Unprocessable("an API key needs at least one scope")
    clean = []
    for scope in scopes:
        resource, _, action = str(scope).strip().lower().partition(":")
        if resource not in SCOPE_RESOURCES or action not in SCOPE_ACTIONS:
            raise Unprocessable(f"invalid scope {scope!r}")
        clean.append(f"{resource}:{action}")
    return sorted(set(clean))


def present(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "prefix": row["prefix"],
        "role": row["role"],
        "scopes": [s for s in row["scopes"].split(",") if s],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "last_used_at": row["last_used_at"],
        "revoked_at": row["revoked_at"],
    }


def create_key(conn: sqlite3.Connection, principal: Principal, *, name: str, role: str, scopes: list[str],
               ttl_days: int | None = None) -> dict[str, Any]:
    principal.require_role("admin")
    if principal.via == "api-key":
        raise Forbidden("API keys cannot manage API keys")
    clean_scopes = _parse_scopes(scopes)
    ttl = MAX_TTL_DAYS if ttl_days is None else ttl_days
    if not 1 <= ttl <= MAX_TTL_DAYS:
        raise Unprocessable(f"ttl_days must be between 1 and {MAX_TTL_DAYS}")
    count = conn.execute("SELECT COUNT(*) AS n FROM api_keys WHERE tenant_id = ? AND revoked_at IS NULL",
                         (principal.tenant_id,)).fetchone()["n"]
    if count >= MAX_KEYS_PER_TENANT:
        raise Unprocessable("too many active API keys")
    token = KEY_PREFIX + secrets.token_hex(20)
    row = {
        "id": db.new_id("key"),
        "tenant_id": principal.tenant_id,
        "name": name,
        "prefix": token[:12],
        "key_hash": _hash(token),
        "role": role,
        "scopes": ",".join(clean_scopes),
        "created_by": principal.user_id,
        "created_at": db.now_iso(),
        "expires_at": (db.utcnow() + timedelta(days=ttl)).isoformat(timespec="microseconds"),
        "last_used_at": None,
        "revoked_at": None,
    }
    db.insert(conn, "api_keys", row)
    audit.record(conn, "api_key.created", principal=principal, target_type="api_key", target_id=row["id"],
                 details={"role": role, "scopes": clean_scopes})
    result = present(row)
    result["key"] = token  # shown once
    return result


def list_keys(conn: sqlite3.Connection, tenant_id: str) -> list[dict[str, Any]]:
    rows = db.fetch_all(conn, "SELECT * FROM api_keys WHERE tenant_id = ? ORDER BY created_at DESC LIMIT 200",
                        (tenant_id,))
    return [present(r) for r in rows]


def revoke_key(conn: sqlite3.Connection, principal: Principal, key_id: str) -> None:
    principal.require_role("admin")
    if principal.via == "api-key":
        raise Forbidden("API keys cannot manage API keys")
    changed = conn.execute(
        "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND tenant_id = ? AND revoked_at IS NULL",
        (db.now_iso(), key_id, principal.tenant_id),
    ).rowcount
    if not changed:
        raise NotFound("API key not found or already revoked")
    audit.record(conn, "api_key.revoked", principal=principal, target_type="api_key", target_id=key_id)


# Integrations tend to call the API in tight loops; key lookups are cached
# briefly so that every request does not hit the api_keys table.
_KEY_CACHE_TTL = 60.0
_key_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_key_cache_lock = threading.Lock()


def _load_key(conn: sqlite3.Connection, token: str) -> dict[str, Any] | None:
    digest = _hash(token)
    with _key_cache_lock:
        hit = _key_cache.get(digest)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    row = db.fetch_one(
        conn,
        """SELECT k.*, u.email AS creator_email, u.is_platform_admin AS creator_platform
           FROM api_keys k
           JOIN users u ON u.id = k.created_by
           JOIN tenants t ON t.id = k.tenant_id
           WHERE k.prefix = ? AND k.key_hash = ? AND k.revoked_at IS NULL AND t.disabled = 0""",
        (token[:12], digest),
    )
    if row is not None:
        with _key_cache_lock:
            _key_cache[digest] = (time.monotonic() + _KEY_CACHE_TTL, row)
    return row


def authenticate(conn: sqlite3.Connection, token: str, *, ip: str = "") -> Principal:
    row = _load_key(conn, token)
    if row is None:
        raise Unauthorized("invalid or revoked API key")
    expires = db.parse_iso(row["expires_at"])
    if expires is None or expires < db.utcnow():
        raise Unauthorized("API key has expired")
    conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (db.now_iso(), row["id"]))
    return Principal(
        user_id=row["created_by"],
        tenant_id=row["tenant_id"],
        email=row["creator_email"],
        role=row["role"],
        is_platform_admin=False,
        ip=ip,
        via="api-key",
        claims={"key_id": row["id"], "scopes": [s for s in row["scopes"].split(",") if s]},
    )


def check_scope(principal: Principal, method: str, path: str) -> None:
    """Enforce the key's scopes for one v2 request (no-op for interactive users)."""
    if principal.via != "api-key":
        return
    if not path.startswith("/api/v2/"):
        raise Forbidden("API keys are accepted by the v2 API only")
    segment = path[len("/api/v2/"):].split("/", 1)[0]
    resource = PATH_RESOURCES.get(segment)
    if resource is None:
        raise Forbidden("this endpoint is not available to API keys")
    action = "read" if method.upper() in ("GET", "HEAD") else "write"
    needed = f"{resource}:{action}"
    granted = principal.claims.get("scopes", [])
    # a write scope also grants read access to the same resource
    if any(scope == needed or scope.startswith(resource + ":") for scope in granted):
        return
    raise Forbidden(f"API key lacks the {resource}:{action} scope")
