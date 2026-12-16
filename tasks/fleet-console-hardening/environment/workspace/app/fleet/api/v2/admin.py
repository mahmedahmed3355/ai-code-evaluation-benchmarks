"""/api/v2/admin - platform operator endpoints"""
from __future__ import annotations

import platform
import sqlite3

from fastapi import APIRouter, Depends, Query

from ... import __version__, db
from ...config import get_settings
from ...schemas import models
from ...security import signing, tokens
from ...services import audit, billing, jobs, tenants, users
from ...services.common import Forbidden, Principal
from ..deps import get_conn, require_platform_admin

router = APIRouter(prefix="/admin", tags=["platform-admin"])


@router.get("/tenants")
def list_tenants(limit: int | None = Query(default=None), offset: int | None = Query(default=None),
                 principal: Principal = Depends(require_platform_admin),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": tenants.list_tenants(conn, limit=limit, offset=offset)}


@router.post("/tenants", status_code=201)
def create_tenant(body: models.TenantCreate, principal: Principal = Depends(require_platform_admin),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return tenants.create_tenant(conn, name=body.name, slug=body.slug, plan=body.plan, owner_email=body.owner_email,
                                 owner_password=body.owner_password, owner_name=body.owner_name, principal=principal)


@router.get("/tenants/{tenant_id}")
def get_tenant(tenant_id: str, principal: Principal = Depends(require_platform_admin),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    data = tenants.present(tenants.get_tenant(conn, tenant_id))
    data["usage"] = tenants.usage(conn, tenant_id)
    return data


@router.patch("/tenants/{tenant_id}")
def update_tenant(tenant_id: str, body: models.TenantAdminUpdate, principal: Principal = Depends(require_platform_admin),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return tenants.admin_update(conn, principal, tenant_id, plan=body.plan, device_limit=body.device_limit,
                                credits_delta=body.credits_delta, disabled=body.disabled,
                                clear_device_limit=body.clear_device_limit)


@router.get("/tenants/{tenant_id}/users")
def tenant_users(tenant_id: str, principal: Principal = Depends(require_platform_admin),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    tenants.get_tenant(conn, tenant_id)
    return {"items": users.list_users(conn, tenant_id, limit=200)}


@router.post("/impersonate")
def impersonate(body: models.ImpersonateRequest, principal: Principal = Depends(require_platform_admin),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    """Issue a short-lived access token for a customer user (support sessions).

    The token carries the operator's id in the ``act`` claim, every action
    taken with it is attributed to the operator in the audit log, and no
    refresh token is issued.
    """
    target = db.fetch_one(conn, "SELECT * FROM users WHERE id = ?", (body.user_id,))
    if target is None or target["disabled"]:
        raise Forbidden("user cannot be impersonated")
    if target["is_platform_admin"]:
        raise Forbidden("platform administrators cannot be impersonated")
    issued = tokens.issue_access_token(target, actor_id=principal.user_id)
    audit.record(conn, "platform.impersonation_started", principal=principal, tenant_id=target["tenant_id"],
                 target_type="user", target_id=target["id"], details={"reason": body.reason})
    return {"access_token": issued.token, "token_type": "bearer", "expires_in": get_settings().access_ttl,
            "user_id": target["id"], "tenant_id": target["tenant_id"]}


@router.post("/firmware/catalog-sync", status_code=202)
def catalog_sync(principal: Principal = Depends(require_platform_admin),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    job = jobs.enqueue(conn, "catalog_sync", tenant_id=principal.tenant_id, user_id=principal.user_id, params={})
    return jobs.present(job)


@router.post("/vouchers", status_code=201)
def create_voucher(body: models.VoucherCreate, principal: Principal = Depends(require_platform_admin),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return billing.create_voucher(conn, principal, body.credits)


@router.get("/audit/verify")
def verify_audit(principal: Principal = Depends(require_platform_admin),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return audit.verify_chain(conn)


@router.get("/system")
def system_info(principal: Principal = Depends(require_platform_admin),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    queued = conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE status = 'queued'").fetchone()["n"]
    return {
        "version": __version__,
        "python": platform.python_version(),
        "settings": get_settings().public_view(),
        "trusted_firmware_keys": signing.trusted_key_ids(),
        "jobs_queued": queued,
        "worker_heartbeat": db.kv_get(conn, "worker.heartbeat"),
    }
