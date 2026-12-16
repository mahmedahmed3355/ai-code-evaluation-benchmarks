"""Input validation helpers shared across API versions, the worker and the CLI."""
from __future__ import annotations

import re
import unicodedata

# Device serial numbers: upper-case alphanumeric segments separated by single
# hyphens, e.g. ``FX200-0001-A7``. Maximum 40 characters.
SERIAL_MAX_LEN = 40
_SERIAL_RE = re.compile(r"^[A-Z0-9]+(?:-[A-Z0-9]+)*$")

_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,31}$")
_METRIC_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_MODEL_RE = re.compile(r"^[A-Z][A-Z0-9-]{1,23}$")
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")


def validate_serial(value: str) -> str:
    value = value.strip()
    if not value or len(value) > SERIAL_MAX_LEN:
        raise ValueError(f"serial must be 1-{SERIAL_MAX_LEN} characters")
    if not _SERIAL_RE.match(value):
        raise ValueError("serial must be upper-case alphanumeric segments separated by single hyphens")
    return value


def validate_slug(value: str) -> str:
    if not _SLUG_RE.match(value):
        raise ValueError("slug must be lower-case letters, digits and hyphens")
    return value


def validate_metric(value: str) -> str:
    if not _METRIC_RE.match(value):
        raise ValueError("metric names are lower_snake_case, max 32 characters")
    return value


def validate_model(value: str) -> str:
    if not _MODEL_RE.match(value):
        raise ValueError("model must look like FX-200")
    return value


def validate_email(value: str) -> str:
    value = value.strip().lower()
    if not _EMAIL_RE.match(value):
        raise ValueError("invalid email address")
    return value


def normalise_tags(tags: list[str] | str | None) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = [t for t in tags.split(",") if t.strip()]
    result: list[str] = []
    for tag in tags:
        tag = tag.strip().lower()
        if not _TAG_RE.match(tag):
            raise ValueError(f"invalid tag {tag!r}")
        if tag not in result:
            result.append(tag)
    if len(result) > 16:
        raise ValueError("at most 16 tags per device")
    return result


def tags_to_column(tags: list[str]) -> str:
    # Stored with surrounding commas so ``,tag,`` matching is exact.
    return "," + ",".join(tags) + "," if tags else ""


def tags_from_column(value: str | None) -> list[str]:
    if not value:
        return []
    return [t for t in value.split(",") if t]


def safe_display_filename(name: str) -> str:
    """Return a display-only file name: no directories, no control characters."""
    name = unicodedata.normalize("NFC", name or "")
    name = name.replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    name = name.strip().lstrip(".")
    return name[:120] or "file"
