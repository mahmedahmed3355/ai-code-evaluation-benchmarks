"""Saved-report runner.

Runs a saved report in the background and stores the rows on the job (and
as CSV under the reports directory for the scheduled e-mail digest).
"""
from __future__ import annotations

import csv
import io
import sqlite3
from datetime import timedelta
from typing import Any

from ... import db
from ...config import get_settings
from ...services.reports import GROUP_BY_SQL, ORDER_SQL, normalise_params


def _query(tenant_id: str, params: dict[str, Any]) -> tuple[str, list[Any]]:
    since = (db.utcnow() - timedelta(hours=int(params.get("hours", 24)))).isoformat(timespec="microseconds")
    group_expr = GROUP_BY_SQL[params.get("group_by", "device")]
    order_expr = ORDER_SQL[params.get("order", "bucket")]
    clauses = ["t.tenant_id = ?", "d.tenant_id = ?", "t.metric = ?", "t.ts >= ?"]
    args: list[Any] = [tenant_id, tenant_id, params["metric"], since]
    if params.get("tag"):
        clauses.append("d.tags LIKE ?")
        args.append(f"%,{params['tag']},%")
    sql = (
        f"SELECT {group_expr} AS bucket, COUNT(*) AS samples, ROUND(AVG(t.value), 4) AS avg_value, "
        f"MIN(t.value) AS min_value, MAX(t.value) AS max_value "
        f"FROM telemetry t JOIN devices d ON d.id = t.device_id "
        f"WHERE {' AND '.join(clauses)} GROUP BY bucket ORDER BY {order_expr} LIMIT ?"
    )
    args.append(int(params.get("limit", 100)))
    return sql, args


def run(conn: sqlite3.Connection, job: dict[str, Any]) -> dict[str, Any]:
    params = db.loads(job["params"], {})
    report = db.fetch_one(conn, "SELECT * FROM saved_reports WHERE id = ? AND tenant_id = ?",
                          (params.get("report_id"), job["tenant_id"]))
    if report is None:
        raise RuntimeError("saved report no longer exists")
    report_params = normalise_params(db.loads(report["params"], {}))
    sql, args = _query(job["tenant_id"], report_params)
    rows = db.fetch_all(conn, sql, args)

    out_dir = get_settings().report_dir / job["tenant_id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=["bucket", "samples", "avg_value", "min_value", "max_value"])
    writer.writeheader()
    writer.writerows(rows)
    (out_dir / f"{job['id']}.csv").write_text(buffer.getvalue())
    return {"result": {"report_id": report["id"], "name": report["name"], "rows": rows,
                       "generated_at": db.now_iso()}}
