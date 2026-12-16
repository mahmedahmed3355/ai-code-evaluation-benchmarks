"""Label selectors: the string form used in ?labelSelector= and the structured form in spec.selector."""

from __future__ import annotations

import re

KEY = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_./]*[A-Za-z0-9])?$")


class SelectorError(ValueError):
    pass


def _split_terms(text: str) -> list[str]:
    terms, depth, cur = [], 0, []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise SelectorError("unbalanced parenthesis")
        if ch == "," and depth == 0:
            terms.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if depth != 0:
        raise SelectorError("unbalanced parenthesis")
    terms.append("".join(cur))
    return [t.strip() for t in terms]


def _key(k: str) -> str:
    k = k.strip()
    if not KEY.match(k):
        raise SelectorError(f"invalid key {k!r}")
    return k


def _values(body: str) -> frozenset[str]:
    body = body.strip()
    if not (body.startswith("(") and body.endswith(")")):
        raise SelectorError("set values must be parenthesised")
    vals = [v.strip() for v in body[1:-1].split(",")]
    if not vals or any(v == "" for v in vals):
        raise SelectorError("empty set value")
    return frozenset(vals)


def parse(text: str | None) -> list[tuple[str, str, frozenset[str]]]:
    """Parse a selector string into requirements (key, op, values). Empty string selects everything."""
    if text is None or text.strip() == "":
        return []
    reqs = []
    for term in _split_terms(text):
        if term == "":
            raise SelectorError("empty term")
        m = re.match(r"^(\S+)\s+(in|notin)\s*(\(.*\))$", term)
        if m:
            reqs.append((_key(m.group(1)), "In" if m.group(2) == "in" else "NotIn", _values(m.group(3))))
            continue
        if term.startswith("!"):
            reqs.append((_key(term[1:]), "DoesNotExist", frozenset()))
            continue
        for op, name in (("!=", "NotEquals"), ("==", "Equals"), ("=", "Equals")):
            if op in term:
                k, v = term.split(op, 1)
                v = v.strip()
                if v == "" or not KEY.match(v):
                    raise SelectorError(f"invalid value {v!r}")
                reqs.append((_key(k), "NotIn" if name == "NotEquals" else "In", frozenset([v])))
                break
        else:
            reqs.append((_key(term), "Exists", frozenset()))
    return reqs


def from_structured(sel: dict | None) -> list[tuple[str, str, frozenset[str]]]:
    sel = sel or {}
    reqs = [(k, "In", frozenset([v])) for k, v in sorted((sel.get("matchLabels") or {}).items())]
    for e in sel.get("matchExpressions") or []:
        reqs.append((e["key"], e["operator"], frozenset(e.get("values") or [])))
    return reqs


def matches(reqs, labels: dict | None) -> bool:
    labels = labels or {}
    for key, op, values in reqs:
        present = key in labels
        if op == "In" and not (present and labels[key] in values):
            return False
        if op == "NotIn" and (not present or labels[key] in values):
            return False
        if op == "Exists" and not present:
            return False
        if op == "DoesNotExist" and present:
            return False
    return True
