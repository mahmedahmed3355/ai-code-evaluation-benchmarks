"""Telemetry aggregate reports (ad-hoc and saved)."""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import Any

from .. import db
from ..util import validation
from . import audit, jobs
from .common import NotFound, Principal, Unprocessable

# Column expressions are chosen from these fixed tables; user input only
# selects a key and never reaches the SQL text.
GROUP_BY_SQL = {
    "device": "t.device_id",
    "site": "COALESCE(d.site_id, '-')",
    "model": "d.model",
    "day": "substr(t.ts, 1, 10)",
}
ORDER_SQL = {
    "avg_desc": "avg_value DESC, bucket ASC",
    "avg_asc": "avg_value ASC, bucket ASC",
    "samples_desc": "samples DESC, bucket ASC",
    "bucket": "bucket ASC",
}
MAX_REPORT_ROWS = 500


def normalise_params(params: dict[str, Any]) -> dict[str, Any]:
    metric = validation.validate_metric(str(params.get("metric", "")))
    group_by = params.get("group_by", "device")
    order = params.get("order", "bucket")
    hours = params.get("hours", 24)
    if not isinstance(hours, int) or isinstance(hours, bool) or not 1 <= hours <= 24 * 90:
        raise Unprocessable("hours must be an integer between 1 and 2160")
    tag = params.get("tag") or None
    if tag is not None:
        tag = validation.normalise_tags([str(tag)])[0]
    limit = params.get("limit", 100)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_REPORT_ROWS:
        raise Unprocessable(f"limit must be between 1 and {MAX_REPORT_ROWS}")
    return {"metric": metric, "group_by": group_by, "order": order, "hours": hours, "tag": tag, "limit": limit}


def build_query(tenant_id: str, params: dict[str, Any]) -> tuple[str, list[Any]]:
    since = (db.utcnow() - timedelta(hours=params["hours"])).isoformat(timespec="microseconds")
    group_expr = GROUP_BY_SQL.get(params["group_by"], params["group_by"])
    order_expr = ORDER_SQL.get(params["order"], params["order"])
    sql = (
        f"SELECT {group_expr} AS bucket, COUNT(*) AS samples, ROUND(AVG(t.value), 4) AS avg_value, "
        "MIN(t.value) AS min_value, MAX(t.value) AS max_value "
        "FROM telemetry t JOIN devices d ON d.id = t.device_id "
        "WHERE t.tenant_id = ? AND d.tenant_id = ? AND t.metric = ? AND t.ts >= ?"
    )
    args: list[Any] = [tenant_id, tenant_id, params["metric"], since]
    if params.get("tag"):
        sql += " AND d.tags LIKE ?"
        args.append(f"%,{params['tag']},%")
    sql += f" GROUP BY bucket ORDER BY {order_expr} LIMIT ?"
    args.append(params["limit"])
    return sql, args


def run_report(conn: sqlite3.Connection, tenant_id: str, params: dict[str, Any]) -> dict[str, Any]:
    params = normalise_params(params)
    sql, args = build_query(tenant_id, params)
    rows = db.fetch_all(conn, sql, args)
    return {"params": params, "rows": rows}


# Saved reports ---------------------------------------------------------------

def present_saved(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "name": row["name"], "params": db.loads(row["params"], {}),
            "created_by": row["created_by"], "created_at": row["created_at"]}


def list_saved(conn: sqlite3.Connection, tenant_id: str) -> list[dict[str, Any]]:
    return [present_saved(r) for r in db.fetch_all(
        conn, "SELECT * FROM saved_reports WHERE tenant_id = ? ORDER BY created_at", (tenant_id,))]


def get_saved(conn: sqlite3.Connection, tenant_id: str, report_id: str) -> dict[str, Any]:
    row = db.fetch_one(conn, "SELECT * FROM saved_reports WHERE id = ? AND tenant_id = ?", (report_id, tenant_id))
    if row is None:
        raise NotFound("saved report not found")
    return row


def create_saved(conn: sqlite3.Connection, principal: Principal, name: str, params: dict[str, Any]) -> dict[str, Any]:
    principal.require_role("operator")
    row = {
        "id": db.new_id("rpt"),
        "tenant_id": principal.tenant_id,
        "name": name,
        "params": db.dumps(normalise_params(params)),
        "created_by": principal.user_id,
        "created_at": db.now_iso(),
    }
    db.insert(conn, "saved_reports", row)
    audit.record(conn, "report.saved", principal=principal, target_type="report", target_id=row["id"])
    return present_saved(row)


def delete_saved(conn: sqlite3.Connection, principal: Principal, report_id: str) -> None:
    principal.require_role("operator")
    get_saved(conn, principal.tenant_id, report_id)
    conn.execute("DELETE FROM saved_reports WHERE id = ? AND tenant_id = ?", (report_id, principal.tenant_id))


def queue_saved_run(conn: sqlite3.Connection, principal: Principal, report_id: str) -> dict[str, Any]:
    principal.require_role("operator")
    report = get_saved(conn, principal.tenant_id, report_id)
    job = jobs.enqueue(conn, "report_run", tenant_id=principal.tenant_id, user_id=principal.user_id,
                       params={"report_id": report["id"]})
    return jobs.present(job)
