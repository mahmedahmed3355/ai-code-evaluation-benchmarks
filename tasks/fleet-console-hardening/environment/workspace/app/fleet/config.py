"""Runtime configuration for the Fleet Console.

All settings are read from environment variables prefixed with ``FLEET_``.
A ``fleet.env`` file in the data directory is also honoured so that the
supervisor and the CLI see the same values as the API process.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _list(value: str | None, default: list[str]) -> list[str]:
    if value is None or not value.strip():
        return list(default)
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass
class Settings:
    data_dir: Path
    db_path: Path
    env: str
    debug: bool
    jwt_secret: str
    jwt_issuer: str
    access_ttl: int
    refresh_ttl: int
    reset_token_ttl: int
    invite_ttl: int
    password_iterations: int
    cors_origins: list[str]
    egress_allowlist: list[str]
    firmware_store_url: str
    ops_key: str
    max_page_size: int
    default_page_size: int
    webhook_timeout: float
    max_upload_bytes: int
    worker_poll_interval: float
    public_base_url: str
    extra: dict[str, str] = field(default_factory=dict)

    # Derived directories -------------------------------------------------
    @property
    def export_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def attachment_dir(self) -> Path:
        return self.data_dir / "attachments"

    @property
    def firmware_dir(self) -> Path:
        return self.data_dir / "firmware"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def keys_dir(self) -> Path:
        return self.data_dir / "keys"

    @property
    def report_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.export_dir,
            self.attachment_dir,
            self.firmware_dir,
            self.outbox_dir,
            self.keys_dir,
            self.report_dir,
            self.log_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def public_view(self) -> dict[str, object]:
        """Non-secret settings that are safe to show to platform operators."""
        return {
            "env": self.env,
            "debug": self.debug,
            "data_dir": str(self.data_dir),
            "access_ttl": self.access_ttl,
            "refresh_ttl": self.refresh_ttl,
            "cors_origins": self.cors_origins,
            "egress_allowlist": self.egress_allowlist,
            "firmware_store_url": self.firmware_store_url,
            "max_page_size": self.max_page_size,
        }


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("FLEET_DATA_DIR", "/app/data"))
    file_values = _read_env_file(data_dir / "fleet.env")

    def get(name: str, default: str | None = None) -> str | None:
        key = f"FLEET_{name}"
        if key in os.environ:
            return os.environ[key]
        return file_values.get(key, default)

    jwt_secret = get("JWT_SECRET") or ""
    if not jwt_secret:
        # A stable development secret is generated on first start so that
        # tokens survive restarts of the dev stack.
        secret_file = data_dir / ".jwt_secret"
        if secret_file.is_file():
            jwt_secret = secret_file.read_text().strip()
        else:
            import secrets

            data_dir.mkdir(parents=True, exist_ok=True)
            jwt_secret = secrets.token_urlsafe(48)
            secret_file.write_text(jwt_secret)
            secret_file.chmod(0o600)

    return Settings(
        data_dir=data_dir,
        db_path=Path(get("DB_PATH") or str(data_dir / "fleet.db")),
        env=(get("ENV", "production") or "production").lower(),
        debug=_bool(get("DEBUG"), False),
        jwt_secret=jwt_secret,
        jwt_issuer=get("JWT_ISSUER", "fleet-console") or "fleet-console",
        access_ttl=int(get("ACCESS_TTL", "900") or 900),
        refresh_ttl=int(get("REFRESH_TTL", str(30 * 24 * 3600)) or 0),
        reset_token_ttl=int(get("RESET_TOKEN_TTL", "1800") or 1800),
        invite_ttl=int(get("INVITE_TTL", str(7 * 24 * 3600)) or 0),
        password_iterations=int(get("PASSWORD_ITERATIONS", "60000") or 60000),
        cors_origins=_list(get("CORS_ORIGINS"), ["https://console.fleet.test"]),
        egress_allowlist=_list(
            get("EGRESS_ALLOWLIST"), ["127.0.0.1:8090", "127.0.0.1:8091"]
        ),
        firmware_store_url=(get("FIRMWARE_STORE_URL", "http://127.0.0.1:8090") or "").rstrip("/"),
        ops_key=get("OPS_KEY", "") or "",
        max_page_size=int(get("MAX_PAGE_SIZE", "200") or 200),
        default_page_size=int(get("DEFAULT_PAGE_SIZE", "50") or 50),
        webhook_timeout=float(get("WEBHOOK_TIMEOUT", "5") or 5),
        max_upload_bytes=int(get("MAX_UPLOAD_BYTES", str(8 * 1024 * 1024)) or 0),
        worker_poll_interval=float(get("WORKER_POLL_INTERVAL", "0.3") or 0.3),
        public_base_url=get("PUBLIC_BASE_URL", "http://127.0.0.1:8000") or "",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = load_settings()
    settings.ensure_dirs()
    return settings


def reset_settings_cache() -> None:
    get_settings.cache_clear()
