"""ASGI application factory for the Fleet Console API."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from fastapi import FastAPI

from .. import __version__, db
from ..config import get_settings
from . import errors
from .device.routes import router as device_router
from .share import router as share_router
from .middleware import AccessLogMiddleware, CORSMiddleware, SecurityHeadersMiddleware
from .v1.routes import router as v1_router
from .v2 import (admin, alerts, api_keys, auth, dashboard, data, devices, firmware, inventory, system, tenant,
                 users, webhooks)


def _configure_logging() -> None:
    settings = get_settings()
    access = logging.getLogger("fleet.access")
    if not access.handlers:
        handler = RotatingFileHandler(settings.log_dir / "access.log", maxBytes=20 * 1024 * 1024, backupCount=3)
        handler.setFormatter(logging.Formatter("%(message)s"))
        access.addHandler(handler)
        access.setLevel(logging.INFO)
        access.propagate = False
    app_log = logging.getLogger("fleet")
    if not app_log.handlers:
        handler = RotatingFileHandler(settings.log_dir / "api.log", maxBytes=20 * 1024 * 1024, backupCount=3)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        app_log.addHandler(handler)
        app_log.setLevel(logging.INFO)


def create_app() -> FastAPI:
    settings = get_settings()
    db.init_db(settings.db_path)
    _configure_logging()

    app = FastAPI(
        title="Fleet Console API",
        version=__version__,
        docs_url="/docs",
        openapi_url="/openapi.json",
        redoc_url=None,
    )
    errors.install(app)

    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(CORSMiddleware)
    app.add_middleware(AccessLogMiddleware)

    app.include_router(system.router)
    for module in (auth, users, api_keys, tenant, inventory, devices, alerts, firmware, webhooks, data, dashboard,
                   admin):
        app.include_router(module.router, prefix="/api/v2")
    app.include_router(v1_router)
    app.include_router(device_router)
    app.include_router(share_router)
    return app


app = create_app()
