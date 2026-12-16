"""PodDisruptionBudgets, the eviction API and node drain."""

from __future__ import annotations

from .model import ApiError, Store, label_selector_matches


def _scaled(value, total: int) -> int:
    if isinstance(value, int):
        return value
    return (int(value[:-1]) * total + 99) // 100


def matching_pdbs(store: Store, pod: dict) -> list[dict]:
    ns = pod["metadata"]["namespace"]
    return [
        b
        for (bns, _), b in sorted(store.pdbs.items())
        if bns == ns and label_selector_matches(b["spec"]["selector"], pod["metadata"]["labels"])
    ]


def pdb_status(store: Store, pdb: dict) -> dict:
    ns = pdb["metadata"]["namespace"]
    pods = [
        p
        for p in store.pods_sorted()
        if p["metadata"]["namespace"] == ns and label_selector_matches(pdb["spec"]["selector"], p["metadata"]["labels"])
    ]
    expected = len(pods)
    healthy = sum(1 for p in pods if p["status"]["phase"] == "Running")
    if "minAvailable" in pdb["spec"]:
        desired = _scaled(pdb["spec"]["minAvailable"], expected)
    else:
        desired = max(0, expected - _scaled(pdb["spec"]["maxUnavailable"], expected))
    return {
        "expectedPods": expected,
        "currentHealthy": healthy,
        "desiredHealthy": desired,
        "disruptionsAllowed": max(0, healthy - desired),
    }


def with_status(store: Store, pdb: dict) -> dict:
    return {**pdb, "status": pdb_status(store, pdb)}


def evict(store: Store, ns: str, name: str) -> None:
    pod = store.pods.get((ns, name))
    if pod is None:
        raise ApiError(404, "NotFound", f"pod {ns}/{name} not found")
    if pod["status"]["phase"] == "Running":
        budgets = matching_pdbs(store, pod)
        if len(budgets) > 1:
            raise ApiError(500, "InternalError", "pod matches more than one PodDisruptionBudget")
        if budgets and pdb_status(store, budgets[0])["disruptionsAllowed"] <= 0:
            raise ApiError(429, "TooManyRequests", "eviction would violate the pod's disruption budget")
    del store.pods[(ns, name)]


def drain(store: Store, node_name: str) -> dict:
    node = store.nodes.get(node_name)
    if node is None:
        raise ApiError(404, "NotFound", f"node {node_name} not found")
    node["spec"]["unschedulable"] = True
    evicted, blocked = [], []
    for pod in store.bound_on(node_name):
        ns, name = pod["metadata"]["namespace"], pod["metadata"]["name"]
        try:
            evict(store, ns, name)
            evicted.append(f"{ns}/{name}")
        except ApiError as e:
            blocked.append({"pod": f"{ns}/{name}", "reason": e.reason})
    return {"evicted": evicted, "blocked": blocked}
