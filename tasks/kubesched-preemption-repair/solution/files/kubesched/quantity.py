"""Resource quantities: CPU in millicores, memory in bytes (both rounded up)."""

from __future__ import annotations

import re
from decimal import ROUND_CEILING, Decimal

CPU = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(m?)$")
MEM = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(e[0-9]+|Ki|Mi|Gi|Ti|k|M|G|T)?$")
MEM_SUFFIX = {
    None: 1,
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
}


class QuantityError(ValueError):
    pass


def _ceil(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def cpu_millis(raw) -> int:
    if isinstance(raw, bool):
        raise QuantityError("cpu must be a quantity")
    if isinstance(raw, int):
        raw = str(raw)
    if not isinstance(raw, str):
        raise QuantityError("cpu must be a quantity")
    m = CPU.match(raw)
    if not m:
        raise QuantityError(f"bad cpu quantity {raw!r}")
    value = Decimal(m.group(1))
    return _ceil(value if m.group(2) else value * 1000)


def memory_bytes(raw) -> int:
    if isinstance(raw, bool):
        raise QuantityError("memory must be a quantity")
    if isinstance(raw, int):
        raw = str(raw)
    if not isinstance(raw, str):
        raise QuantityError("memory must be a quantity")
    m = MEM.match(raw)
    if not m:
        raise QuantityError(f"bad memory quantity {raw!r}")
    suffix = m.group(2)
    if suffix and suffix.startswith("e"):
        mult = Decimal(10) ** int(suffix[1:])
    else:
        mult = Decimal(MEM_SUFFIX[suffix])
    return _ceil(Decimal(m.group(1)) * mult)


def count(raw) -> int:
    if isinstance(raw, bool):
        raise QuantityError("pods must be an integer")
    if isinstance(raw, int) and raw >= 0:
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    raise QuantityError("pods must be an integer")
