"""One scheduling cycle: queue, filters, scores, binding and preemption."""

from __future__ import annotations

from collections import Counter

from .disruption import matching_pdbs, pdb_status
from .model import (
    Store,
    label_selector_matches,
    node_allocatable,
    node_term_matches,
    pod_requests,
    seq,
)

UNSCHEDULABLE_TAINT = "node.kubernetes.io/unschedulable"
R_UNSCHED = "node(s) were unschedulable"
R_AFFINITY = "node(s) didn't match Pod's node affinity/selector"
R_TAINT = "node(s) had untolerated taint"
R_ANTI = "node(s) didn't match pod anti-affinity rules"
R_EXISTING_ANTI = "node(s) didn't satisfy existing pods anti-affinity rules"


def tolerates(tols: list[dict], taint: dict) -> bool:
    for t in tols:
        if t["effect"] and t["effect"] != taint["effect"]:
            continue
        if t["operator"] == "Exists":
            if t["key"] == "" or t["key"] == taint["key"]:
                return True
        elif t["key"] == taint["key"] and t["value"] == taint["value"]:
            return True
    return False


def _node_affinity_ok(pod: dict, node: dict) -> bool:
    labels = node["metadata"]["labels"]
    for k, v in pod["spec"]["nodeSelector"].items():
        if labels.get(k) != v:
            return False
    req = pod["spec"]["affinity"].get("nodeAffinity", {}).get("requiredDuringSchedulingIgnoredDuringExecution")
    if req is not None:
        return any(node_term_matches(t, labels) for t in req["nodeSelectorTerms"])
    return True


def _anti_terms(pod: dict) -> list[dict]:
    return pod["spec"]["affinity"].get("podAntiAffinity", {}).get("requiredDuringSchedulingIgnoredDuringExecution", [])


class View:
    """The cluster as the scheduler sees it, optionally with some pods removed (for preemption)."""

    def __init__(self, store: Store, removed: set[str] | None = None):
        self.store = store
        self.removed = removed or set()

    def bound(self, node: str | None = None) -> list[dict]:
        return [
            p
            for p in self.store.pods_sorted()
            if p["spec"]["nodeName"] is not None
            and (node is None or p["spec"]["nodeName"] == node)
            and p["metadata"]["uid"] not in self.removed
        ]

    def used(self, pod: dict, node: str) -> tuple[int, int, int]:
        cpu = mem = 0
        bound = self.bound(node)
        for p in bound:
            c, m = pod_requests(p)
            cpu, mem = cpu + c, mem + m
        for p in self.store.pods_sorted():
            if (
                p["spec"]["nodeName"] is None
                and p["status"]["nominatedNodeName"] == node
                and p["metadata"]["uid"] != pod["metadata"]["uid"]
                and p["spec"]["priority"] >= pod["spec"]["priority"]
            ):
                c, m = pod_requests(p)
                cpu, mem = cpu + c, mem + m
        return cpu, mem, len(bound)


def filter_node(view: View, pod: dict, node: dict) -> list[str]:
    """Reasons of the first failing filter (empty list: the pod fits)."""
    tols = pod["spec"]["tolerations"]
    if node["spec"]["unschedulable"] and not tolerates(
        tols, {"key": UNSCHEDULABLE_TAINT, "value": "", "effect": "NoSchedule"}
    ):
        return [R_UNSCHED]
    if not _node_affinity_ok(pod, node):
        return [R_AFFINITY]
    for taint in node["spec"]["taints"]:
        if taint["effect"] in ("NoSchedule", "NoExecute") and not tolerates(tols, taint):
            return [R_TAINT]
    name = node["metadata"]["name"]
    a_cpu, a_mem, a_pods = node_allocatable(node)
    u_cpu, u_mem, u_pods = view.used(pod, name)
    r_cpu, r_mem = pod_requests(pod)
    reasons = []
    if r_cpu > 0 and u_cpu + r_cpu > a_cpu:
        reasons.append("Insufficient cpu")
    if r_mem > 0 and u_mem + r_mem > a_mem:
        reasons.append("Insufficient memory")
    if u_pods + 1 > a_pods:
        reasons.append("Too many pods")
    if reasons:
        return reasons
    labels = node["metadata"]["labels"]
    nodes = view.store.nodes
    ns = pod["metadata"]["namespace"]
    for term in _anti_terms(pod):
        key = term["topologyKey"]
        if key not in labels:
            continue
        spaces = term.get("namespaces") or [ns]
        for q in view.bound():
            other = nodes[q["spec"]["nodeName"]]["metadata"]["labels"]
            if (
                other.get(key) == labels[key]
                and q["metadata"]["namespace"] in spaces
                and label_selector_matches(term["labelSelector"], q["metadata"]["labels"])
            ):
                return [R_ANTI]
    for q in view.bound():
        other = nodes[q["spec"]["nodeName"]]["metadata"]["labels"]
        for term in _anti_terms(q):
            key = term["topologyKey"]
            spaces = term.get("namespaces") or [q["metadata"]["namespace"]]
            if (
                key in other
                and labels.get(key) == other[key]
                and ns in spaces
                and label_selector_matches(term["labelSelector"], pod["metadata"]["labels"])
            ):
                return [R_EXISTING_ANTI]
    return []


def _scores(view: View, pod: dict, feasible: list[dict]) -> dict[str, int]:
    r_cpu, r_mem = pod_requests(pod)
    raw = {}
    for node in feasible:
        name = node["metadata"]["name"]
        a_cpu, a_mem, _ = node_allocatable(node)
        u_cpu, u_mem, _ = view.used(pod, name)
        cpu, mem = u_cpu + r_cpu, u_mem + r_mem
        least_c = (a_cpu - cpu) * 100 // a_cpu if a_cpu else 0
        least_m = (a_mem - mem) * 100 // a_mem if a_mem else 0
        frac_c = cpu * 100 // a_cpu if a_cpu else 0
        frac_m = mem * 100 // a_mem if a_mem else 0
        labels = node["metadata"]["labels"]
        prefs = pod["spec"]["affinity"].get("nodeAffinity", {}).get("preferredDuringSchedulingIgnoredDuringExecution", [])
        aff = sum(p["weight"] for p in prefs if node_term_matches(p["preference"], labels))
        soft = sum(
            1
            for t in node["spec"]["taints"]
            if t["effect"] == "PreferNoSchedule" and not tolerates(pod["spec"]["tolerations"], t)
        )
        raw[name] = ((least_c + least_m) // 2, 100 - abs(frac_c - frac_m), aff, soft)
    max_aff = max((v[2] for v in raw.values()), default=0)
    max_soft = max((v[3] for v in raw.values()), default=0)
    return {
        name: least
        + balanced
        + (aff * 100 // max_aff if max_aff else 0)
        + (100 - soft * 100 // max_soft if max_soft else 100)
        for name, (least, balanced, aff, soft) in raw.items()
    }


def _message(reasons: Counter, total: int) -> str:
    parts = ", ".join(f"{reasons[r]} {r}" for r in sorted(reasons))
    return f"0/{total} nodes are available" + (f": {parts}." if parts else ".")


def _fits(view: View, pod: dict, node: dict) -> bool:
    return not filter_node(view, pod, node)


def _preempt(store: Store, pod: dict):
    if pod["spec"]["preemptionPolicy"] == "Never":
        return None
    prio = pod["spec"]["priority"]
    candidates = []
    for name in sorted(store.nodes):
        node = store.nodes[name]
        potential = sorted(
            (p for p in store.bound_on(name) if p["spec"]["priority"] < prio),
            key=lambda p: (-p["spec"]["priority"], seq(p)),
        )
        if not potential:
            continue
        removed = {p["metadata"]["uid"] for p in potential}
        if not _fits(View(store, removed), pod, node):
            continue
        allowed = {
            (b["metadata"]["namespace"], b["metadata"]["name"]): pdb_status(store, b)["disruptionsAllowed"]
            for b in store.pdbs.values()
        }
        violating, safe = [], []
        for p in potential:
            hit = False
            for b in matching_pdbs(store, p):
                key = (b["metadata"]["namespace"], b["metadata"]["name"])
                allowed[key] -= 1
                if allowed[key] < 0:
                    hit = True
            (violating if hit else safe).append(p)
        victims, n_violating = [], 0
        for group, is_violating in ((violating, True), (safe, False)):
            for p in group:
                removed.discard(p["metadata"]["uid"])
                if not _fits(View(store, removed), pod, node):
                    removed.add(p["metadata"]["uid"])
                    victims.append(p)
                    n_violating += is_violating
        prios = [v["spec"]["priority"] for v in victims]
        key = (n_violating, max(prios, default=-(10**10)), sum(prios), len(victims), name)
        candidates.append((key, name, victims))
    if not candidates:
        return None
    _, name, victims = min(candidates, key=lambda c: c[0])
    return name, victims


def schedule(store: Store) -> dict:
    queue = sorted(
        (p for p in store.pods_sorted() if p["spec"]["nodeName"] is None),
        key=lambda p: (-p["spec"]["priority"], seq(p)),
    )
    result = {"bound": [], "preempted": [], "unschedulable": []}
    for pod in queue:
        key = (pod["metadata"]["namespace"], pod["metadata"]["name"])
        if key not in store.pods:
            continue
        view = View(store)
        reasons: Counter = Counter()
        feasible = []
        for name in sorted(store.nodes):
            node = store.nodes[name]
            why = filter_node(view, pod, node)
            if why:
                reasons.update(why)
            else:
                feasible.append(node)
        ref = f"{key[0]}/{key[1]}"
        if feasible:
            scores = _scores(view, pod, feasible)
            best = min(scores, key=lambda n: (-scores[n], n))
            pod["spec"]["nodeName"] = best
            pod["status"] = {"phase": "Running", "nominatedNodeName": None, "message": None}
            result["bound"].append({"pod": ref, "node": best})
            continue
        message = _message(reasons, len(store.nodes))
        pod["status"]["message"] = message
        result["unschedulable"].append({"pod": ref, "message": message})
        picked = _preempt(store, pod)
        if picked is None:
            pod["status"]["nominatedNodeName"] = None
            continue
        name, victims = picked
        for v in victims:
            del store.pods[(v["metadata"]["namespace"], v["metadata"]["name"])]
        pod["status"]["nominatedNodeName"] = name
        result["preempted"].append(
            {
                "preemptor": ref,
                "node": name,
                "victims": [f"{v['metadata']['namespace']}/{v['metadata']['name']}" for v in victims],
            }
        )
    return result
