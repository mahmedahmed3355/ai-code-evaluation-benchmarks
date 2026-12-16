"""Firmware version handling (``MAJOR.MINOR.PATCH`` with optional suffix)."""
from __future__ import annotations

import re
from functools import total_ordering

_VERSION_RE = re.compile(r"^(\d{1,4})\.(\d{1,4})\.(\d{1,4})(?:-([0-9A-Za-z.]{1,32}))?$")


class VersionError(ValueError):
    pass


@total_ordering
class Version:
    __slots__ = ("major", "minor", "patch", "suffix")

    def __init__(self, major: int, minor: int, patch: int, suffix: str = "") -> None:
        self.major, self.minor, self.patch, self.suffix = major, minor, patch, suffix

    @classmethod
    def parse(cls, text: str) -> "Version":
        match = _VERSION_RE.match(text.strip())
        if not match:
            raise VersionError(f"invalid version {text!r}")
        major, minor, patch, suffix = match.groups()
        return cls(int(major), int(minor), int(patch), suffix or "")

    def _key(self) -> tuple[int, int, int, int, str]:
        # A pre-release (``1.2.0-rc1``) sorts before the release itself.
        return (self.major, self.minor, self.patch, 0 if self.suffix else 1, self.suffix)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key() == other._key()

    def __lt__(self, other: "Version") -> bool:
        return self._key() < other._key()

    def __hash__(self) -> int:
        return hash(self._key())

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.suffix}" if self.suffix else base

    def __repr__(self) -> str:
        return f"Version({str(self)!r})"


def is_valid(text: str) -> bool:
    return bool(_VERSION_RE.match(text.strip()))


def compare(a: str, b: str) -> int:
    va, vb = Version.parse(a), Version.parse(b)
    return (va > vb) - (va < vb)


def sort_versions(values: list[str], *, reverse: bool = False) -> list[str]:
    return sorted(values, key=Version.parse, reverse=reverse)
