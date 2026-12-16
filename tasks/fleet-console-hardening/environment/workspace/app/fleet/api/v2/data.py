"""/api/v2/exports, /api/v2/reports, /api/v2/jobs and /api/v2/search"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import FileResponse

from ...schemas import models
from ...services import exports, jobs, reports, search
from ...services.common import Principal
from ..deps import get_conn, get_principal, require_role

router = APIRouter(tags=["data"])


@router.post("/exports", status_code=202)
def create_export(body: models.ExportCreate, principal: Principal = Depends(require_role("operator")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return exports.request_export(conn, principal, kind=body.kind, fmt=body.format, filters=body.filters,
                                  compress=body.compress)


@router.get("/exports")
def list_exports(principal: Principal = Depends(require_role("operator")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": exports.list_exports(conn, principal.tenant_id)}


@router.get("/exports/{export_id}")
def get_export(export_id: str, principal: Principal = Depends(require_role("operator")),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return exports.present(exports.get_export(conn, principal.tenant_id, export_id))


@router.get("/exports/{export_id}/download")
def download_export(export_id: str, principal: Principal = Depends(require_role("operator")),
                    conn: sqlite3.Connection = Depends(get_conn)) -> FileResponse:
    path, filename = exports.export_file(conn, principal.tenant_id, export_id)
    media = "application/gzip" if filename.endswith(".gz") else (
        "text/csv" if filename.endswith(".csv") else "application/json")
    return FileResponse(path, media_type=media, filename=filename)


@router.post("/exports/{export_id}/share", status_code=201)
def share_export(export_id: str, body: models.ExportShare, principal: Principal = Depends(require_role("operator")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return exports.create_share(conn, principal, export_id, body.ttl_seconds)


@router.get("/reports/telemetry")
def telemetry_report(metric: str, group_by: str = "device", order: str = "bucket",
                     hours: int = Query(default=24, ge=1, le=2160), tag: str | None = Query(default=None, max_length=32),
                     limit: int = Query(default=100, ge=1, le=500),
                     principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return reports.run_report(conn, principal.tenant_id, {"metric": metric, "group_by": group_by, "order": order,
                                                          "hours": hours, "tag": tag, "limit": limit})


@router.get("/reports/saved")
def list_saved(principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": reports.list_saved(conn, principal.tenant_id)}


@router.post("/reports/saved", status_code=201)
def create_saved(body: models.SavedReportCreate, principal: Principal = Depends(require_role("operator")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return reports.create_saved(conn, principal, body.name, body.params)


@router.delete("/reports/saved/{report_id}", status_code=204)
def delete_saved(report_id: str, principal: Principal = Depends(require_role("operator")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    reports.delete_saved(conn, principal, report_id)
    return Response(status_code=204)


@router.post("/reports/saved/{report_id}/run", status_code=202)
def run_saved(report_id: str, principal: Principal = Depends(require_role("operator")),
              conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return reports.queue_saved_run(conn, principal, report_id)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, principal: Principal = Depends(get_principal),
            conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return jobs.present(jobs.get_job(conn, principal.tenant_id, job_id))


@router.get("/search")
def global_search(q: str, types: str | None = None, principal: Principal = Depends(get_principal),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
    return search.search(conn, principal.tenant_id, q, type_list)
