"""Defaulting and validation for Deployment, ReplicaSet and Pod."""

from __future__ import annotations

import re

from . import selectors

NAME = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
PERCENT = re.compile(r"^(0|[1-9][0-9]*)%$")
API_VERSION = {"Deployment": "apps/v1", "ReplicaSet": "apps/v1", "Pod": "v1"}


class Invalid(ValueError):
    pass


def _int(value, field, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise Invalid(f"{field} must be an integer >= {minimum}")
    return value


def _int_or_percent(value, field):
    if isinstance(value, str):
        if not PERCENT.match(value):
            raise Invalid(f"{field} must be an integer or a percentage")
        return value
    return _int(value, field)


def _selector(sel, template_labels, field="spec.selector"):
    if not isinstance(sel, dict):
        raise Invalid(f"{field} is required")
    ml = sel.get("matchLabels") or {}
    me = sel.get("matchExpressions") or []
    if not isinstance(ml, dict) or not isinstance(me, list):
        raise Invalid(f"{field} is malformed")
    if not ml and not me:
        raise Invalid(f"{field} must not be empty")
    for k, v in ml.items():
        if not isinstance(v, str) or not selectors.KEY.match(k):
            raise Invalid(f"{field}.matchLabels is malformed")
    for e in me:
        if not isinstance(e, dict) or not isinstance(e.get("key"), str):
            raise Invalid(f"{field}.matchExpressions is malformed")
        op, vals = e.get("operator"), e.get("values") or []
        if op in ("In", "NotIn"):
            if not vals or not all(isinstance(v, str) for v in vals):
                raise Invalid(f"{field}: {op} needs values")
        elif op in ("Exists", "DoesNotExist"):
            if vals:
                raise Invalid(f"{field}: {op} takes no values")
        else:
            raise Invalid(f"{field}: unknown operator {op!r}")
    if not selectors.matches(selectors.from_structured(sel), template_labels):
        raise Invalid("selector does not match template labels")


def _template(t, field="spec.template"):
    if not isinstance(t, dict):
        raise Invalid(f"{field} is required")
    md = t.setdefault("metadata", {})
    if not isinstance(md, dict):
        raise Invalid(f"{field}.metadata is malformed")
    md.setdefault("labels", {})
    md.setdefault("annotations", {})
    if not md["labels"]:
        raise Invalid(f"{field}.metadata.labels must not be empty")
    _pod_spec(t.get("spec"), f"{field}.spec")


def _pod_spec(spec, field="spec"):
    if not isinstance(spec, dict):
        raise Invalid(f"{field} is required")
    cs = spec.get("containers")
    if not isinstance(cs, list) or not cs:
        raise Invalid(f"{field}.containers must not be empty")
    names = set()
    for c in cs:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not isinstance(c.get("image"), str):
            raise Invalid(f"{field}.containers entries need name and image")
        if not NAME.match(c["name"]) or c["name"] in names:
            raise Invalid(f"{field}.containers names must be unique DNS labels")
        names.add(c["name"])


def default_and_validate(obj: dict, old: dict | None) -> None:
    """Fill in defaults in place and raise Invalid on a bad object. `old` is set on update."""
    kind = obj["kind"]
    name = obj["metadata"]["name"]
    if not isinstance(name, str) or len(name) > 63 or not NAME.match(name):
        raise Invalid("metadata.name must be a DNS label")
    md = obj["metadata"]
    for key, typ in (("labels", dict), ("annotations", dict)):
        if not isinstance(md.get(key), typ) or not all(isinstance(v, str) for v in md[key].values()):
            raise Invalid(f"metadata.{key} must map strings to strings")
    if not isinstance(md.get("finalizers"), list) or not all(isinstance(f, str) for f in md["finalizers"]):
        raise Invalid("metadata.finalizers must be a list of strings")
    if len(set(md["finalizers"])) != len(md["finalizers"]):
        raise Invalid("metadata.finalizers must be unique")
    refs = md.get("ownerReferences")
    if not isinstance(refs, list):
        raise Invalid("metadata.ownerReferences must be a list")
    for r in refs:
        if not isinstance(r, dict) or not all(isinstance(r.get(k), str) for k in ("kind", "name", "uid")):
            raise Invalid("ownerReferences need kind, name and uid")
        r.setdefault("controller", False)
        r.setdefault("blockOwnerDeletion", False)
    if sum(1 for r in refs if r["controller"]) > 1:
        raise Invalid("at most one ownerReference may be a controller")
    spec = obj.get("spec")
    if not isinstance(spec, dict):
        raise Invalid("spec is required")
    if kind == "Pod":
        _pod_spec(spec)
        return
    spec.setdefault("replicas", 1)
    _int(spec["replicas"], "spec.replicas")
    spec.setdefault("minReadyTicks", 0)
    _int(spec["minReadyTicks"], "spec.minReadyTicks")
    _template(spec.get("template"))
    _selector(spec.get("selector"), spec["template"]["metadata"]["labels"])
    if kind == "Deployment":
        if old is not None and spec["selector"] != old["spec"]["selector"]:
            raise Invalid("spec.selector is immutable")
        spec.setdefault("revisionHistoryLimit", 10)
        _int(spec["revisionHistoryLimit"], "spec.revisionHistoryLimit")
        spec.setdefault("progressDeadlineTicks", 600)
        _int(spec["progressDeadlineTicks"], "spec.progressDeadlineTicks", 1)
        spec.setdefault("paused", False)
        if not isinstance(spec["paused"], bool):
            raise Invalid("spec.paused must be a boolean")
        st = spec.setdefault("strategy", {})
        if not isinstance(st, dict):
            raise Invalid("spec.strategy is malformed")
        st.setdefault("type", "RollingUpdate")
        if st["type"] == "Recreate":
            if "rollingUpdate" in st:
                raise Invalid("rollingUpdate is not allowed with Recreate")
        elif st["type"] == "RollingUpdate":
            ru = st.setdefault("rollingUpdate", {})
            if not isinstance(ru, dict):
                raise Invalid("spec.strategy.rollingUpdate is malformed")
            ru.setdefault("maxSurge", "25%")
            ru.setdefault("maxUnavailable", "25%")
            s = _int_or_percent(ru["maxSurge"], "maxSurge")
            u = _int_or_percent(ru["maxUnavailable"], "maxUnavailable")
            if s in (0, "0%") and u in (0, "0%"):
                raise Invalid("maxSurge and maxUnavailable may not both be zero")
        else:
            raise Invalid("spec.strategy.type must be RollingUpdate or Recreate")
