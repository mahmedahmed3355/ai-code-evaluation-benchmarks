"""Background worker: polls the jobs table and runs jobs one at a time.

Run with ``python -m fleet.worker``.
"""
from __future__ import annotations

import logging
import signal
import sqlite3
import time
from typing import Any, Callable

from .. import db
from ..config import get_settings
from ..services import jobs
from ..services.common import ServiceError
from .jobs import catalog, deliveries, exports, firmware_import, provision, reports

log = logging.getLogger("fleet.worker")

HANDLERS: dict[str, Callable[[sqlite3.Connection, dict[str, Any]], dict[str, Any]]] = {
    "export": exports.run,
    "webhook_delivery": deliveries.run,
    "firmware_import": firmware_import.run,
    "report_run": reports.run,
    "catalog_sync": catalog.run,
    "bulk_provision": provision.run,
}

_running = True


def _stop(signum: int, frame: Any) -> None:  # pragma: no cover - signal handler
    global _running
    _running = False


def process_one(conn: sqlite3.Connection) -> bool:
    job = jobs.claim_next(conn)
    if job is None:
        return False
    handler = HANDLERS.get(job["kind"])
    started = time.perf_counter()
    try:
        if handler is None:
            raise RuntimeError(f"no handler for job kind {job['kind']!r}")
        outcome = handler(conn, job)
    except ServiceError as exc:
        jobs.fail(conn, job["id"], exc.detail)
        log.warning("job %s (%s) failed: %s", job["id"], job["kind"], exc.detail)
    except Exception as exc:  # noqa: BLE001 - a broken job must not kill the worker
        jobs.fail(conn, job["id"], str(exc) or exc.__class__.__name__)
        log.exception("job %s (%s) crashed", job["id"], job["kind"])
    else:
        jobs.finish(conn, job["id"], result=outcome.get("result"), result_path=outcome.get("result_path"))
        log.info("job %s (%s) done in %.0f ms", job["id"], job["kind"], (time.perf_counter() - started) * 1000)
    return True


def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.FileHandler(settings.log_dir / "worker.log"), logging.StreamHandler()],
    )
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    db.init_db(settings.db_path)
    conn = db.connect()
    log.info("worker started (poll interval %.2fs)", settings.worker_poll_interval)
    last_beat = 0.0
    while _running:
        now = time.time()
        if now - last_beat > 5:
            db.kv_set(conn, "worker.heartbeat", db.now_iso())
            last_beat = now
        try:
            busy = process_one(conn)
        except sqlite3.OperationalError:
            log.exception("database error, retrying")
            busy = False
        if not busy:
            time.sleep(settings.worker_poll_interval)
    conn.close()
    log.info("worker stopped")


if __name__ == "__main__":
    main()
