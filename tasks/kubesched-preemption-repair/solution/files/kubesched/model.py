"""Objects, validation and the in-memory store."""

from __future__ import annotations

import copy
import re

from . import quantity

NAME = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
PERCENT = re.compile(r"^(0|[1-9][0-9]*)%$")
EFFECTS = ("NoSchedule", "PreferNoSchedule", "NoExecute")
SET_OPS = ("In", "NotIn", "Exists", "DoesNotExist")
NODE_OPS = SET_OPS + ("Gt", "Lt")


class ApiError(Exception):
    def __init__(self, code: int, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.code, self.reason, self.message = code, reason, message or reason


def invalid(msg: str) -> ApiError:
    return ApiError(422, "Invalid", msg)


# ---- selectors ---------------------------------------------------------------------------------
def _expr_matches(op: str, present: bool, value, values: list) -> bool:
    if op == "In":
        return present and value in values
    if op == "NotIn":
        return not present or value not in values
    if op == "Exists":
        return present
    if op == "DoesNotExist":
        return not present
    if not present:
        return False
    try:
        have, want = int(value), int(values[0])
    except ValueError:
        return False
    return have > want if op == "Gt" else have < want


def label_selector_matches(sel: dict | None, labels: dict) -> bool:
    """Pod label selector. A missing selector matches nothing; an empty one matches everything."""
    if sel is None:
        return False
    for k, v in (sel.get("matchLabels") or {}).items():
        if labels.get(k) != v:
            return False
    for e in sel.get("matchExpressions") or []:
        if not _expr_matches(e["operator"], e["key"] in labels, labels.get(e["key"]), e.get("values") or []):
            return False
    return True


def node_term_matches(term: dict, labels: dict) -> bool:
    exprs = term.get("matchExpressions") or []
    if not exprs:
        return False
    return all(_expr_matches(e["operator"], e["key"] in labels, labels.get(e["key"]), e.get("values") or []) for e in exprs)


# ---- validation --------------------------------------------------------------------------------
def _name(md, namespaced: bool, ns: str | None):
    if not isinstance(md, dict):
        raise ApiError(400, "BadRequest", "metadata is required")
    name = md.get("name")
    if not isinstance(name, str) or len(name) > 63 or not NAME.match(name):
        raise invalid("metadata.name must be a DNS label")
    if namespaced and md.get("namespace", ns) != ns:
        raise ApiError(400, "BadRequest", "namespace does not match the URL")
    labels = md.get("labels") or {}
    if not isinstance(labels, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in labels.items()):
        raise invalid("metadata.labels must map strings to strings")
    out = {"name": name, "labels": dict(labels)}
    if namespaced:
        out["namespace"] = ns
    return out


def _exprs(exprs, ops, field):
    if not isinstance(exprs, list):
        raise invalid(f"{field} must be a list")
    for e in exprs:
        if not isinstance(e, dict) or not isinstance(e.get("key"), str) or e.get("operator") not in ops:
            raise invalid(f"{field} entries need key and a valid operator")
        vals = e.get("values") or []
        if not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
            raise invalid(f"{field}.values must be strings")
        op = e["operator"]
        if op in ("In", "NotIn") and not vals:
            raise invalid(f"{field}: {op} needs values")
        if op in ("Exists", "DoesNotExist") and vals:
            raise invalid(f"{field}: {op} takes no values")
        if op in ("Gt", "Lt") and len(vals) != 1:
            raise invalid(f"{field}: {op} needs exactly one value")


def _label_selector(sel, field):
    if not isinstance(sel, dict):
        raise invalid(f"{field} is required")
    ml = sel.get("matchLabels") or {}
    if not isinstance(ml, dict) or not all(isinstance(v, str) for v in ml.values()):
        raise invalid(f"{field}.matchLabels is malformed")
    _exprs(sel.get("matchExpressions") or [], SET_OPS, f"{field}.matchExpressions")


def _taint(t):
    if not isinstance(t, dict) or not isinstance(t.get("key"), str) or not t["key"]:
        raise invalid("taints need a key")
    if t.get("effect") not in EFFECTS:
        raise invalid("taint effect must be NoSchedule, PreferNoSchedule or NoExecute")
    v = t.get("value", "")
    if not isinstance(v, str):
        raise invalid("taint value must be a string")
    return {"key": t["key"], "value": v, "effect": t["effect"]}


def node_from(body) -> dict:
    if not isinstance(body, dict):
        raise ApiError(400, "BadRequest", "body must be an object")
    md = _name(body.get("metadata"), False, None)
    spec = body.get("spec") or {}
    status = body.get("status") or {}
    if not isinstance(spec, dict) or not isinstance(status, dict):
        raise invalid("spec and status must be objects")
    unsched = spec.get("unschedulable", False)
    if not isinstance(unsched, bool):
        raise invalid("spec.unschedulable must be a boolean")
    taints = spec.get("taints") or []
    if not isinstance(taints, list):
        raise invalid("spec.taints must be a list")
    taints = [_taint(t) for t in taints]
    alloc = status.get("allocatable")
    if not isinstance(alloc, dict) or set(alloc) != {"cpu", "memory", "pods"}:
        raise invalid("status.allocatable needs exactly cpu, memory and pods")
    try:
        quantity.cpu_millis(alloc["cpu"])
        quantity.memory_bytes(alloc["memory"])
        quantity.count(alloc["pods"])
    except quantity.QuantityError as e:
        raise invalid(str(e)) from None
    return {
        "kind": "Node",
        "metadata": md,
        "spec": {"unschedulable": unsched, "taints": taints},
        "status": {"allocatable": dict(alloc)},
    }


def priority_class_from(body) -> dict:
    if not isinstance(body, dict):
        raise ApiError(400, "BadRequest", "body must be an object")
    md = _name(body.get("metadata"), False, None)
    value = body.get("value")
    if isinstance(value, bool) or not isinstance(value, int) or not -(10**9) <= value <= 10**9:
        raise invalid("value must be an integer between -1e9 and 1e9")
    policy = body.get("preemptionPolicy", "PreemptLowerPriority")
    if policy not in ("PreemptLowerPriority", "Never"):
        raise invalid("preemptionPolicy must be PreemptLowerPriority or Never")
    return {"kind": "PriorityClass", "metadata": md, "value": value, "preemptionPolicy": policy}


def _containers(cs, field, required):
    if not isinstance(cs, list) or (required and not cs):
        raise invalid(f"{field} must be a {'non-empty ' if required else ''}list")
    out, names = [], set()
    for c in cs:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not NAME.match(c["name"]):
            raise invalid(f"{field} entries need a DNS-label name")
        if c["name"] in names:
            raise invalid(f"{field} names must be unique")
        names.add(c["name"])
        req = ((c.get("resources") or {}).get("requests")) or {}
        if not isinstance(req, dict) or not set(req) <= {"cpu", "memory"}:
            raise invalid(f"{field} requests may only name cpu and memory")
        try:
            if "cpu" in req:
                quantity.cpu_millis(req["cpu"])
            if "memory" in req:
                quantity.memory_bytes(req["memory"])
        except quantity.QuantityError as e:
            raise invalid(str(e)) from None
        out.append({"name": c["name"], "resources": {"requests": dict(req)}})
    return out


def _toleration(t):
    if not isinstance(t, dict):
        raise invalid("tolerations must be objects")
    op = t.get("operator", "Equal")
    key = t.get("key", "")
    value = t.get("value", "")
    effect = t.get("effect", "")
    if op not in ("Equal", "Exists") or not isinstance(key, str) or not isinstance(value, str):
        raise invalid("bad toleration")
    if effect not in ("",) + EFFECTS:
        raise invalid("bad toleration effect")
    if op == "Exists" and value:
        raise invalid("Exists tolerations take no value")
    if op == "Equal" and not key:
        raise invalid("Equal tolerations need a key")
    return {"key": key, "operator": op, "value": value, "effect": effect}


def _affinity(a):
    if not isinstance(a, dict):
        raise invalid("affinity must be an object")
    out = {}
    na = a.get("nodeAffinity")
    if na is not None:
        if not isinstance(na, dict):
            raise invalid("nodeAffinity must be an object")
        out["nodeAffinity"] = {}
        req = na.get("requiredDuringSchedulingIgnoredDuringExecution")
        if req is not None:
            terms = req.get("nodeSelectorTerms") if isinstance(req, dict) else None
            if not isinstance(terms, list):
                raise invalid("nodeSelectorTerms must be a list")
            for t in terms:
                if not isinstance(t, dict):
                    raise invalid("nodeSelectorTerms entries must be objects")
                _exprs(t.get("matchExpressions") or [], NODE_OPS, "nodeSelectorTerms.matchExpressions")
            out["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"] = {
                "nodeSelectorTerms": copy.deepcopy(terms)
            }
        pref = na.get("preferredDuringSchedulingIgnoredDuringExecution")
        if pref is not None:
            if not isinstance(pref, list):
                raise invalid("preferred node affinity must be a list")
            for p in pref:
                w = p.get("weight") if isinstance(p, dict) else None
                if isinstance(w, bool) or not isinstance(w, int) or not 1 <= w <= 100:
                    raise invalid("preferred weight must be 1..100")
                if not isinstance(p.get("preference"), dict):
                    raise invalid("preferred term needs a preference")
                _exprs(p["preference"].get("matchExpressions") or [], NODE_OPS, "preference.matchExpressions")
            out["nodeAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"] = copy.deepcopy(pref)
    paa = a.get("podAntiAffinity")
    if paa is not None:
        terms = paa.get("requiredDuringSchedulingIgnoredDuringExecution") if isinstance(paa, dict) else None
        if not isinstance(terms, list):
            raise invalid("podAntiAffinity needs requiredDuringSchedulingIgnoredDuringExecution")
        for t in terms:
            if not isinstance(t, dict) or not isinstance(t.get("topologyKey"), str) or not t["topologyKey"]:
                raise invalid("anti-affinity terms need a topologyKey")
            _label_selector(t.get("labelSelector"), "labelSelector")
            nss = t.get("namespaces")
            if nss is not None and (not isinstance(nss, list) or not all(isinstance(n, str) for n in nss)):
                raise invalid("namespaces must be a list of strings")
        out["podAntiAffinity"] = {"requiredDuringSchedulingIgnoredDuringExecution": copy.deepcopy(terms)}
    return out


def pod_from(body, ns: str, classes: dict) -> dict:
    if not isinstance(body, dict):
        raise ApiError(400, "BadRequest", "body must be an object")
    md = _name(body.get("metadata"), True, ns)
    spec = body.get("spec")
    if not isinstance(spec, dict):
        raise invalid("spec is required")
    containers = _containers(spec.get("containers"), "spec.containers", True)
    inits = _containers(spec.get("initContainers") or [], "spec.initContainers", False)
    sel = spec.get("nodeSelector") or {}
    if not isinstance(sel, dict) or not all(isinstance(v, str) for v in sel.values()):
        raise invalid("nodeSelector must map strings to strings")
    tols = spec.get("tolerations") or []
    if not isinstance(tols, list):
        raise invalid("tolerations must be a list")
    pcn = spec.get("priorityClassName")
    if pcn is None:
        priority, policy = 0, "PreemptLowerPriority"
    elif pcn in classes:
        priority, policy = classes[pcn]["value"], classes[pcn]["preemptionPolicy"]
    else:
        raise invalid(f"no PriorityClass named {pcn!r}")
    return {
        "kind": "Pod",
        "metadata": md,
        "spec": {
            "priorityClassName": pcn,
            "priority": priority,
            "preemptionPolicy": policy,
            "nodeSelector": dict(sel),
            "tolerations": [_toleration(t) for t in tols],
            "affinity": _affinity(spec.get("affinity") or {}),
            "containers": containers,
            "initContainers": inits,
            "nodeName": None,
        },
        "status": {"phase": "Pending", "nominatedNodeName": None, "message": None},
    }


def pdb_from(body, ns: str) -> dict:
    if not isinstance(body, dict):
        raise ApiError(400, "BadRequest", "body must be an object")
    md = _name(body.get("metadata"), True, ns)
    spec = body.get("spec")
    if not isinstance(spec, dict):
        raise invalid("spec is required")
    _label_selector(spec.get("selector"), "spec.selector")
    keys = [k for k in ("minAvailable", "maxUnavailable") if k in spec]
    if len(keys) != 1:
        raise invalid("exactly one of minAvailable and maxUnavailable is required")
    v = spec[keys[0]]
    ok = (isinstance(v, int) and not isinstance(v, bool) and v >= 0) or (isinstance(v, str) and PERCENT.match(v))
    if not ok:
        raise invalid(f"{keys[0]} must be an integer >= 0 or a percentage")
    return {
        "kind": "PodDisruptionBudget",
        "metadata": md,
        "spec": {"selector": copy.deepcopy(spec["selector"]), keys[0]: v},
    }


# ---- requests ----------------------------------------------------------------------------------
def pod_requests(pod: dict) -> tuple[int, int]:
    """Effective requests: per resource, the larger of the containers' sum and the largest init container."""

    def one(c):
        r = c["resources"]["requests"]
        return (
            quantity.cpu_millis(r["cpu"]) if "cpu" in r else 0,
            quantity.memory_bytes(r["memory"]) if "memory" in r else 0,
        )

    main = [one(c) for c in pod["spec"]["containers"]]
    init = [one(c) for c in pod["spec"]["initContainers"]]
    cpu = max(sum(c for c, _ in main), max((c for c, _ in init), default=0))
    mem = max(sum(m for _, m in main), max((m for _, m in init), default=0))
    return cpu, mem


def node_allocatable(node: dict) -> tuple[int, int, int]:
    a = node["status"]["allocatable"]
    return quantity.cpu_millis(a["cpu"]), quantity.memory_bytes(a["memory"]), quantity.count(a["pods"])


# ---- store -------------------------------------------------------------------------------------
class Store:
    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.classes: dict[str, dict] = {}
        self.pods: dict[tuple[str, str], dict] = {}
        self.pdbs: dict[tuple[str, str], dict] = {}
        self.seq = 0

    def stamp(self, obj: dict) -> dict:
        self.seq += 1
        obj["metadata"]["uid"] = f"uid-{self.seq}"
        return obj

    def pods_sorted(self) -> list[dict]:
        return [self.pods[k] for k in sorted(self.pods)]

    def bound_on(self, node: str) -> list[dict]:
        return [p for p in self.pods_sorted() if p["spec"]["nodeName"] == node]


def seq(obj: dict) -> int:
    return int(obj["metadata"]["uid"].split("-", 1)[1])
