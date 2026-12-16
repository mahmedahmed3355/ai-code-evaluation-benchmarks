"""/api/v2/tenant, /api/v2/billing and /api/v2/audit"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse

from ...config import get_settings
from ...schemas import models
from ...services import audit, billing, tenants
from ...services.common import Principal
from ..deps import get_conn, get_principal, require_role

router = APIRouter(tags=["tenant"])


@router.get("/tenant")
def get_tenant(principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return tenants.present(tenants.get_tenant(conn, principal.tenant_id))


@router.patch("/tenant")
def update_tenant(body: models.TenantSettingsUpdate, principal: Principal = Depends(require_role("admin")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return tenants.update_settings(conn, principal, name=body.name, settings=body.settings)


@router.get("/billing")
def billing_summary(principal: Principal = Depends(require_role("admin")),
                    conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return billing.summary(conn, principal.tenant_id)


@router.post("/billing/credits/purchase")
def purchase_credits(body: models.CreditPurchase, request: Request,
                     idempotency_key: str | None = Header(default=None),
                     principal: Principal = Depends(require_role("owner")),
                     conn: sqlite3.Connection = Depends(get_conn)) -> JSONResponse:
    if not idempotency_key:
        return JSONResponse({"error": "unprocessable", "detail": "Idempotency-Key header is required"},
                            status_code=422)
    fingerprint = billing.request_fingerprint(request.method, request.url.path, body.model_dump())

    def operation() -> tuple[int, dict]:
        return 201, billing.purchase_credits(conn, principal, body.pack)

    status, payload, replayed = billing.idempotent(conn, principal=principal, key=idempotency_key,
                                                   fingerprint=fingerprint, operation=operation)
    response = JSONResponse(payload, status_code=status)
    response.headers["Idempotent-Replayed"] = "true" if replayed else "false"
    return response


@router.get("/billing/invoices")
def list_invoices(principal: Principal = Depends(require_role("admin")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": billing.list_invoices(conn, principal.tenant_id)}


@router.get("/billing/invoices/{invoice_id}")
def get_invoice(invoice_id: str, principal: Principal = Depends(require_role("admin")),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return billing.get_invoice(conn, principal.tenant_id, invoice_id)


@router.post("/billing/vouchers/redeem")
def redeem_voucher(body: models.VoucherRedeem, principal: Principal = Depends(require_role("owner")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return billing.redeem_voucher(conn, principal, body.code)


@router.get("/audit")
def list_audit(action: str | None = None, target_id: str | None = None,
               limit: int | None = Query(default=None), offset: int | None = Query(default=None),
               principal: Principal = Depends(require_role("admin")),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    s = get_settings()
    items = audit.list_entries(conn, principal.tenant_id, action=action, target_id=target_id, limit=limit,
                               offset=offset, max_page=s.max_page_size, default_page=s.default_page_size)
    return {"items": items}


@router.get("/audit/{entry_id}")
def get_audit(entry_id: str, principal: Principal = Depends(require_role("admin")),
              conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return audit.get_entry(conn, principal.tenant_id, entry_id)


@router.patch("/audit/{entry_id}")
def annotate_audit(entry_id: str, body: models.AuditAnnotate, principal: Principal = Depends(require_role("admin")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return audit.annotate(conn, principal.tenant_id, entry_id, body.note)
