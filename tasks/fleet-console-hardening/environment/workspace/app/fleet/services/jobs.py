"""Background job queue backed by the ``jobs`` table (consumed by the worker)."""
from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from .common import NotFound

JOB_KINDS = (
    "export",
    "webhook_delivery",
    "firmware_import",
    "report_run",
    "catalog_sync",
    "bulk_provision",
)


def enqueue(conn: sqlite3.Connection, kind: str, *, tenant_id: str | None, user_id: str | None,
            params: dict[str, Any]) -> dict[str, Any]:
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind {kind}")
    row = {
        "id": db.new_id("job"),
        "tenant_id": tenant_id,
        "user_id": user_id,
        "kind": kind,
        "params": db.dumps(params),
        "status": "queued",
        "result": None,
        "result_path": None,
        "error": None,
        "attempts": 0,
        "created_at": db.now_iso(),
        "started_at": None,
        "finished_at": None,
    }
    db.insert(conn, "jobs", row)
    return row


def present(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
        "params": db.loads(job["params"], {}),
        "result": db.loads(job["result"], None),
        "error": job["error"],
        "created_at": job["created_at"],
        "started_at": job["started_at"],
        "finished_at": job["finished_at"],
    }


def get_job(conn: sqlite3.Connection, tenant_id: str, job_id: str, *, kind: str | None = None) -> dict[str, Any]:
    sql = "SELECT * FROM jobs WHERE id = ? AND tenant_id = ?"
    params: list[Any] = [job_id, tenant_id]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    row = db.fetch_one(conn, sql, params)
    if row is None:
        raise NotFound("job not found")
    return row


def list_jobs(conn: sqlite3.Connection, tenant_id: str, kind: str, limit: int = 50) -> list[dict[str, Any]]:
    return db.fetch_all(
        conn,
        "SELECT * FROM jobs WHERE tenant_id = ? AND kind = ? ORDER BY created_at DESC LIMIT ?",
        (tenant_id, kind, limit),
    )


def claim_next(conn: sqlite3.Connection) -> dict[str, Any] | None:
    with db.transaction(conn, immediate=True):
        row = db.fetch_one(conn, "SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at LIMIT 1")
        if row is None:
            return None
        conn.execute(
            "UPDATE jobs SET status = 'running', started_at = ?, attempts = attempts + 1 WHERE id = ?",
            (db.now_iso(), row["id"]),
        )
    row["status"] = "running"
    return row


def finish(conn: sqlite3.Connection, job_id: str, *, result: Any = None, result_path: str | None = None) -> None:
    conn.execute(
        "UPDATE jobs SET status = 'succeeded', result = ?, result_path = ?, finished_at = ? WHERE id = ?",
        (db.dumps(result) if result is not None else None, result_path, db.now_iso(), job_id),
    )


def fail(conn: sqlite3.Connection, job_id: str, error: str) -> None:
    conn.execute(
        "UPDATE jobs SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
        (error[:1000], db.now_iso(), job_id),
    )
