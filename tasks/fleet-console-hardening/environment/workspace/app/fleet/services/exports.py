"""Data exports (devices or telemetry as CSV/JSON), produced by the worker."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from .. import db
from ..config import get_settings
from . import audit, inventory, jobs
from .common import NotFound, Principal, Unauthorized, Unprocessable

EXPORT_KINDS = ("devices", "telemetry", "alerts")
EXPORT_FORMATS = ("csv", "json")
ALLOWED_FILTERS = ("site_id", "group_id", "device_ids", "since", "metric")


def _check_filters(conn: sqlite3.Connection, tenant_id: str, filters: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(filters) - set(ALLOWED_FILTERS))
    if unknown:
        raise Unprocessable(f"unknown filters: {', '.join(unknown)}")
    clean: dict[str, Any] = {}
    if filters.get("site_id"):
        inventory.get_site(conn, tenant_id, filters["site_id"])
        clean["site_id"] = filters["site_id"]
    if filters.get("group_id"):
        inventory.get_group(conn, tenant_id, filters["group_id"])
        clean["group_id"] = filters["group_id"]
    if filters.get("device_ids"):
        ids = filters["device_ids"]
        if not isinstance(ids, list) or len(ids) > 500 or not all(isinstance(i, str) for i in ids):
            raise Unprocessable("device_ids must be a list of at most 500 ids")
        for device_id in ids:
            if not conn.execute("SELECT 1 FROM devices WHERE id = ? AND tenant_id = ?", (device_id, tenant_id)).fetchone():
                raise NotFound(f"device {device_id} not found")
        clean["device_ids"] = ids
    if filters.get("since"):
        clean["since"] = str(filters["since"])
    if filters.get("metric"):
        clean["metric"] = str(filters["metric"])
    return clean


def request_export(conn: sqlite3.Connection, principal: Principal, *, kind: str, fmt: str,
                   filters: dict[str, Any] | None, compress: bool = False) -> dict[str, Any]:
    principal.require_role("operator")
    if kind not in EXPORT_KINDS:
        raise Unprocessable(f"kind must be one of {', '.join(EXPORT_KINDS)}")
    if fmt not in EXPORT_FORMATS:
        raise Unprocessable(f"format must be one of {', '.join(EXPORT_FORMATS)}")
    clean = _check_filters(conn, principal.tenant_id, filters or {})
    job = jobs.enqueue(conn, "export", tenant_id=principal.tenant_id, user_id=principal.user_id,
                       params={"kind": kind, "format": fmt, "filters": clean, "compress": bool(compress)})
    audit.record(conn, "export.requested", principal=principal, target_type="export", target_id=job["id"],
                 details={"kind": kind, "format": fmt})
    return present(job)


def present(job: dict[str, Any]) -> dict[str, Any]:
    params = db.loads(job["params"], {})
    result = db.loads(job["result"], None) or {}
    return {
        "id": job["id"],
        "status": job["status"],
        "kind": params.get("kind"),
        "format": params.get("format"),
        "filters": params.get("filters", {}),
        "compress": params.get("compress", False),
        "rows": result.get("rows"),
        "filename": result.get("filename"),
        "error": job["error"],
        "created_at": job["created_at"],
        "finished_at": job["finished_at"],
    }


def get_export(conn: sqlite3.Connection, tenant_id: str, export_id: str) -> dict[str, Any]:
    return jobs.get_job(conn, tenant_id, export_id, kind="export")


def list_exports(conn: sqlite3.Connection, tenant_id: str) -> list[dict[str, Any]]:
    return [present(j) for j in jobs.list_jobs(conn, tenant_id, "export")]


def export_file(conn: sqlite3.Connection, tenant_id: str, export_id: str) -> tuple[Path, str]:
    job = get_export(conn, tenant_id, export_id)
    if job["status"] != "succeeded" or not job["result_path"]:
        raise NotFound("export is not ready")
    base = (get_settings().export_dir / tenant_id).resolve()
    path = (get_settings().export_dir / job["result_path"]).resolve()
    if base not in path.parents or not path.is_file():
        raise NotFound("export file missing")
    result = db.loads(job["result"], {}) or {}
    return path, result.get("filename") or path.name


def legacy_export_file(tenant_id: str, name: str) -> Path:
    """Resolve ``/api/v1/exports/files/<name>`` for the old dashboard."""
    if not name:
        raise NotFound("file not found")
    base = get_settings().export_dir / tenant_id
    path = base / name
    if not path.is_file():
        raise NotFound("file not found")
    return path


# Share links -----------------------------------------------------------------
# A share link lets someone without a console account download one finished
# export until the link expires (at most SHARE_MAX_TTL seconds). The link is a
# signed token, so nothing is stored server-side.

SHARE_MIN_TTL = 60
SHARE_MAX_TTL = 7 * 24 * 3600


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _share_key() -> bytes:
    return hashlib.sha256(b"export-share|" + get_settings().jwt_secret.encode()).digest()


def create_share(conn: sqlite3.Connection, principal: Principal, export_id: str, ttl_seconds: int) -> dict[str, Any]:
    principal.require_role("operator")
    export_file(conn, principal.tenant_id, export_id)  # must exist and be finished
    expires = int(time.time()) + ttl_seconds
    payload = json.dumps({"t": principal.tenant_id, "e": export_id, "exp": expires},
                         sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.new(_share_key(), f"{principal.tenant_id}:{export_id}".encode(), hashlib.sha256).digest()
    token = f"{_b64(payload)}.{_b64(signature)}"
    audit.record(conn, "export.shared", principal=principal, target_type="export", target_id=export_id,
                 details={"expires": expires})
    return {"url": f"/share/exports/{token}", "token": token, "expires_at": expires}


def resolve_share(conn: sqlite3.Connection, token: str) -> tuple[Path, str]:
    try:
        payload_b64, signature_b64 = token.split(".", 1)
        claims = json.loads(_unb64(payload_b64))
        tenant_id, export_id, expires = str(claims["t"]), str(claims["e"]), int(claims["exp"])
        expected = hmac.new(_share_key(), f"{tenant_id}:{export_id}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(signature_b64), expected):
            raise Unauthorized("invalid share link")
    except Unauthorized:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise Unauthorized("invalid share link") from exc
    if expires < time.time():
        raise Unauthorized("share link has expired")
    return export_file(conn, tenant_id, export_id)
