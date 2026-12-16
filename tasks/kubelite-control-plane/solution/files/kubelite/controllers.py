"""Controllers run by POST /debug/tick: garbage collector, deployment, replicaset, kubelet (in that order)."""

from __future__ import annotations

import copy
import hashlib
import json

from . import selectors
from .store import ApiError, Store, controller_uid

REVISION = "deployment.kubernetes.io/revision"
HASH_LABEL = "pod-template-hash"


def seq(obj: dict) -> int:
    return int(obj["metadata"]["uid"].split("-", 1)[1])


def resolve(value, replicas: int, round_up: bool) -> int:
    if isinstance(value, int):
        return value
    pct = int(value[:-1])
    return (pct * replicas + 99) // 100 if round_up else (pct * replicas) // 100


def template_hash(template: dict) -> str:
    raw = json.dumps(template, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:10]


def revision(obj: dict) -> int:
    try:
        return int(obj["metadata"]["annotations"].get(REVISION, "0"))
    except ValueError:
        return 0


def _avail(rs: dict) -> int:
    return rs["status"].get("availableReplicas", 0)


def _set_replicas(store: Store, rs: dict, n: int) -> dict:
    rs = store.get("ReplicaSet", rs["metadata"]["namespace"], rs["metadata"]["name"])
    rs["spec"]["replicas"] = n
    return store.update("ReplicaSet", rs["metadata"]["namespace"], rs["metadata"]["name"], rs)


def _deleting(obj: dict) -> bool:
    return obj["metadata"]["deletionTimestamp"] is not None


# ---- garbage collector ---------------------------------------------------------------------------
def run_gc(store: Store) -> None:
    for _ in range(100):
        if not _gc_pass(store):
            return


def _gc_pass(store: Store) -> bool:
    rv = store.rv
    for obj in store.all_sorted():
        cur = store.find(obj["kind"], obj["metadata"]["namespace"], obj["metadata"]["name"])
        if cur is None or not _deleting(cur):
            continue
        uid = cur["metadata"]["uid"]
        if "orphan" in cur["metadata"]["finalizers"]:
            for dep in store.dependents(uid):
                dep["metadata"]["ownerReferences"] = [r for r in dep["metadata"]["ownerReferences"] if r["uid"] != uid]
                store.update(dep["kind"], dep["metadata"]["namespace"], dep["metadata"]["name"], dep)
            cur = store.get(cur["kind"], cur["metadata"]["namespace"], cur["metadata"]["name"])
            cur["metadata"]["finalizers"].remove("orphan")
            store.update(cur["kind"], cur["metadata"]["namespace"], cur["metadata"]["name"], cur)
            continue
        if "foregroundDeletion" in cur["metadata"]["finalizers"]:
            for dep in store.dependents(uid):
                if not _deleting(dep):
                    store.delete(dep["kind"], dep["metadata"]["namespace"], dep["metadata"]["name"], "Foreground")
            blocking = [
                d
                for d in store.dependents(uid)
                if any(r["uid"] == uid and r.get("blockOwnerDeletion") for r in d["metadata"]["ownerReferences"])
            ]
            if not blocking:
                cur = store.get(cur["kind"], cur["metadata"]["namespace"], cur["metadata"]["name"])
                cur["metadata"]["finalizers"].remove("foregroundDeletion")
                store.update(cur["kind"], cur["metadata"]["namespace"], cur["metadata"]["name"], cur)
    for obj in store.all_sorted():
        cur = store.find(obj["kind"], obj["metadata"]["namespace"], obj["metadata"]["name"])
        if cur is None or _deleting(cur) or not cur["metadata"]["ownerReferences"]:
            continue
        live = store.uids()
        if not any(r["uid"] in live for r in cur["metadata"]["ownerReferences"]):
            store.delete(cur["kind"], cur["metadata"]["namespace"], cur["metadata"]["name"], "Background")
    return store.rv != rv


# ---- deployment controller -----------------------------------------------------------------------
def run_deployments(store: Store, memory: dict) -> None:
    for d in store.list("Deployment"):
        cur = store.find("Deployment", d["metadata"]["namespace"], d["metadata"]["name"])
        if cur is not None and not _deleting(cur):
            sync_deployment(store, cur, memory)


def _owned_rs(store: Store, d: dict) -> list[dict]:
    uid = d["metadata"]["uid"]
    rss = [
        rs
        for rs in store.list("ReplicaSet", d["metadata"]["namespace"])
        if controller_uid(rs) == uid and not _deleting(rs)
    ]
    return sorted(rss, key=seq)


def _strip_hash(template: dict) -> dict:
    t = copy.deepcopy(template)
    t["metadata"]["labels"].pop(HASH_LABEL, None)
    return t


def _split(store: Store, d: dict):
    owned = _owned_rs(store, d)
    template = d["spec"]["template"]
    new = next((rs for rs in owned if _strip_hash(rs["spec"]["template"]) == template), None)
    old = [rs for rs in owned if new is None or rs["metadata"]["uid"] != new["metadata"]["uid"]]
    return owned, new, old


def _limits(d: dict) -> tuple[int, int]:
    spec = d["spec"]
    if spec["strategy"]["type"] != "RollingUpdate":
        return 0, 0
    r = spec["replicas"]
    ru = spec["strategy"]["rollingUpdate"]
    surge = resolve(ru["maxSurge"], r, True)
    unav = resolve(ru["maxUnavailable"], r, False)
    if surge == 0 and unav == 0:
        unav = 1
    return surge, unav


def _create_new_rs(store: Store, d: dict, old: list[dict], replicas: int) -> dict | None:
    template = copy.deepcopy(d["spec"]["template"])
    h = template_hash(template)
    template["metadata"]["labels"][HASH_LABEL] = h
    selector = copy.deepcopy(d["spec"]["selector"])
    selector.setdefault("matchLabels", {})[HASH_LABEL] = h
    body = {
        "kind": "ReplicaSet",
        "metadata": {
            "name": f"{d['metadata']['name']}-{h}",
            "labels": copy.deepcopy(template["metadata"]["labels"]),
            "annotations": {REVISION: str(max((revision(r) for r in old), default=0) + 1)},
            "ownerReferences": [
                {
                    "kind": "Deployment",
                    "name": d["metadata"]["name"],
                    "uid": d["metadata"]["uid"],
                    "controller": True,
                    "blockOwnerDeletion": True,
                }
            ],
        },
        "spec": {
            "replicas": replicas,
            "minReadyTicks": d["spec"]["minReadyTicks"],
            "selector": selector,
            "template": template,
        },
    }
    try:
        return store.create("ReplicaSet", d["metadata"]["namespace"], body)
    except ApiError:
        return None


def sync_deployment(store: Store, d: dict, memory: dict) -> None:
    ns, name = d["metadata"]["namespace"], d["metadata"]["name"]
    spec = d["spec"]
    r = spec["replicas"]
    if not spec["paused"]:
        owned, new, old = _split(store, d)
        max_old = max((revision(x) for x in old), default=0)
        surge, unav = _limits(d)
        rolling = spec["strategy"]["type"] == "RollingUpdate"

        # 1. the new ReplicaSet and its revision
        if new is None and rolling:
            current = sum(x["spec"]["replicas"] for x in old)
            n = 0 if r == 0 else max(0, min(r + surge - current, r))
            new = _create_new_rs(store, d, old, n)
        elif new is not None and revision(new) <= max_old:
            new["metadata"]["annotations"][REVISION] = str(max_old + 1)
            new = store.update("ReplicaSet", ns, new["metadata"]["name"], new)

        # 2. the deployment's own revision annotation
        if new is not None:
            cur = store.get("Deployment", ns, name)
            cur["metadata"]["annotations"][REVISION] = new["metadata"]["annotations"][REVISION]
            d = store.update("Deployment", ns, name, cur)

        # 3. scaling
        if rolling:
            _rolling(store, d, new, old, surge, unav)
        else:
            _recreate(store, d, new, old)

    _status(store, d, memory)


def _rolling(store: Store, d: dict, new: dict | None, old: list[dict], surge: int, unav: int) -> None:
    r = d["spec"]["replicas"]
    if new is None:
        return
    new = store.get("ReplicaSet", new["metadata"]["namespace"], new["metadata"]["name"])
    old = [store.get("ReplicaSet", x["metadata"]["namespace"], x["metadata"]["name"]) for x in old]
    new_r = new["spec"]["replicas"]
    if new_r > r:
        target = r
    elif new_r < r:
        current = new_r + sum(x["spec"]["replicas"] for x in old)
        target = new_r + max(0, min(r + surge - current, r - new_r))
    else:
        target = new_r
    if target != new_r:
        _set_replicas(store, new, target)
        return

    all_r = new_r + sum(x["spec"]["replicas"] for x in old)
    min_avail = r - unav
    new_unavail = new_r - _avail(new)
    budget = all_r - min_avail - new_unavail
    if budget <= 0:
        return
    for x in old:
        if budget <= 0:
            break
        unhealthy = x["spec"]["replicas"] - _avail(x)
        if x["spec"]["replicas"] == 0 or unhealthy <= 0:
            continue
        down = min(budget, unhealthy)
        x["spec"]["replicas"] -= down
        _set_replicas(store, x, x["spec"]["replicas"])
        budget -= down
    budget = _avail(new) + sum(_avail(x) for x in old) - min_avail
    for x in old:
        if budget <= 0:
            break
        if x["spec"]["replicas"] == 0:
            continue
        down = min(x["spec"]["replicas"], budget)
        x["spec"]["replicas"] -= down
        _set_replicas(store, x, x["spec"]["replicas"])
        budget -= down


def _recreate(store: Store, d: dict, new: dict | None, old: list[dict]) -> None:
    r = d["spec"]["replicas"]
    ns = d["metadata"]["namespace"]
    if any(x["spec"]["replicas"] > 0 for x in old):
        for x in old:
            if x["spec"]["replicas"] > 0:
                _set_replicas(store, x, 0)
        return
    old_uids = {x["metadata"]["uid"] for x in old}
    if any(controller_uid(p) in old_uids for p in store.list("Pod", ns)):
        return
    if new is None:
        _create_new_rs(store, d, old, r)
    elif new["spec"]["replicas"] != r:
        _set_replicas(store, new, r)


def _condition(prev: list, ctype: str, status: str, reason: str, tick: int, progress_tick: int | None = None) -> dict:
    before = next((c for c in prev if c.get("type") == ctype), None)
    changed = before is None or before.get("status") != status or before.get("reason") != reason
    cond = {
        "type": ctype,
        "status": status,
        "reason": reason,
        "lastTransitionTick": tick if changed else before.get("lastTransitionTick"),
    }
    if progress_tick is not None:
        cond["lastProgressTick"] = progress_tick
    return cond


def _status(store: Store, d: dict, memory: dict) -> None:
    ns, name = d["metadata"]["namespace"], d["metadata"]["name"]
    d = store.get("Deployment", ns, name)
    spec = d["spec"]
    r = spec["replicas"]
    owned, new, old = _split(store, d)
    total = sum(x["status"].get("replicas", 0) for x in owned)
    updated = new["status"].get("replicas", 0) if new is not None else 0
    ready = sum(x["status"].get("readyReplicas", 0) for x in owned)
    available = sum(_avail(x) for x in owned)
    _, unav = _limits(d)
    min_avail = r - unav
    complete = updated == r and total == r and available == r

    if complete and not spec["paused"]:
        _cleanup_history(store, d, old)

    mem = memory.get(d["metadata"]["uid"])
    signal = [new["metadata"]["name"] if new else None, updated, ready, available, total]
    if mem is None or mem["generation"] != d["metadata"]["generation"] or spec["paused"]:
        mem = {"generation": d["metadata"]["generation"], "progress": store.clock}
    elif signal != mem["signal"]:
        mem["progress"] = store.clock
    mem["signal"] = signal
    memory[d["metadata"]["uid"]] = mem

    prev = d["status"].get("conditions", [])
    if spec["paused"]:
        prog = ("Unknown", "DeploymentPaused")
    elif complete:
        prog = ("True", "NewReplicaSetAvailable")
    elif store.clock - mem["progress"] > spec["progressDeadlineTicks"]:
        prog = ("False", "ProgressDeadlineExceeded")
    else:
        prog = ("True", "ReplicaSetUpdated")
    avail_ok = available >= min_avail
    status = {
        "observedGeneration": d["metadata"]["generation"],
        "replicas": total,
        "updatedReplicas": updated,
        "readyReplicas": ready,
        "availableReplicas": available,
        "unavailableReplicas": max(r - available, 0),
        "conditions": [
            _condition(
                prev,
                "Available",
                "True" if avail_ok else "False",
                "MinimumReplicasAvailable" if avail_ok else "MinimumReplicasUnavailable",
                store.clock,
            ),
            _condition(prev, "Progressing", prog[0], prog[1], store.clock, mem["progress"]),
        ],
    }
    if status != d["status"]:
        d = store.get("Deployment", ns, name)
        d["status"] = status
        store.update("Deployment", ns, name, d, status=True)


def _cleanup_history(store: Store, d: dict, old: list[dict]) -> None:
    limit = d["spec"]["revisionHistoryLimit"]
    excess = len(old) - limit
    if excess <= 0:
        return
    for rs in sorted(old, key=lambda x: (revision(x), seq(x)))[:excess]:
        if rs["spec"]["replicas"] == 0 and rs["status"].get("replicas", 0) == 0:
            store.delete("ReplicaSet", rs["metadata"]["namespace"], rs["metadata"]["name"], "Background")


# ---- replicaset controller -----------------------------------------------------------------------
def run_replicasets(store: Store) -> None:
    for rs in store.list("ReplicaSet"):
        cur = store.find("ReplicaSet", rs["metadata"]["namespace"], rs["metadata"]["name"])
        if cur is not None and not _deleting(cur):
            sync_replicaset(store, cur)


def _pod_available(pod: dict, min_ready: int, clock: int) -> bool:
    st = pod["status"]
    return bool(st.get("ready")) and st.get("readySinceTick") is not None and clock - st["readySinceTick"] >= min_ready


def sync_replicaset(store: Store, rs: dict) -> None:
    ns, name, uid = rs["metadata"]["namespace"], rs["metadata"]["name"], rs["metadata"]["uid"]
    reqs = selectors.from_structured(rs["spec"]["selector"])

    for pod in store.list("Pod", ns):
        if _deleting(pod):
            continue
        cuid = controller_uid(pod)
        if cuid is None and selectors.matches(reqs, pod["metadata"]["labels"]):
            pod["metadata"]["ownerReferences"].append(
                {"kind": "ReplicaSet", "name": name, "uid": uid, "controller": True, "blockOwnerDeletion": True}
            )
            store.update("Pod", ns, pod["metadata"]["name"], pod)
        elif cuid == uid and not selectors.matches(reqs, pod["metadata"]["labels"]):
            pod["metadata"]["ownerReferences"] = [r for r in pod["metadata"]["ownerReferences"] if r["uid"] != uid]
            store.update("Pod", ns, pod["metadata"]["name"], pod)

    owned = [p for p in store.list("Pod", ns) if controller_uid(p) == uid and not _deleting(p)]
    diff = rs["spec"]["replicas"] - len(owned)
    if diff > 0:
        taken = {p["metadata"]["name"] for p in store.list("Pod", ns)}
        t = rs["spec"]["template"]
        n = 0
        for _ in range(diff):
            while f"{name}-{n}" in taken:
                n += 1
            body = {
                "kind": "Pod",
                "metadata": {
                    "name": f"{name}-{n}",
                    "labels": copy.deepcopy(t["metadata"]["labels"]),
                    "annotations": copy.deepcopy(t["metadata"]["annotations"]),
                    "ownerReferences": [
                        {"kind": "ReplicaSet", "name": name, "uid": uid, "controller": True, "blockOwnerDeletion": True}
                    ],
                },
                "spec": copy.deepcopy(t["spec"]),
            }
            try:
                store.create("Pod", ns, body)
            except ApiError:
                break
            taken.add(f"{name}-{n}")
    elif diff < 0:
        ranked = sorted(owned, key=lambda p: p["metadata"]["name"], reverse=True)
        ranked.sort(
            key=lambda p: (
                1 if p["status"].get("ready") else 0,
                0 if p["status"].get("phase") == "Pending" else 1,
                -(p["status"].get("readySinceTick") or 0),
                -seq(p),
            )
        )
        for p in ranked[:-diff]:
            store.delete("Pod", ns, p["metadata"]["name"], "Background")

    owned = [p for p in store.list("Pod", ns) if controller_uid(p) == uid and not _deleting(p)]
    min_ready = rs["spec"]["minReadyTicks"]
    status = {
        "observedGeneration": rs["metadata"]["generation"],
        "replicas": len(owned),
        "readyReplicas": sum(1 for p in owned if p["status"].get("ready")),
        "availableReplicas": sum(1 for p in owned if _pod_available(p, min_ready, store.clock)),
    }
    cur = store.get("ReplicaSet", ns, name)
    if cur["status"] != status:
        cur["status"] = status
        store.update("ReplicaSet", ns, name, cur, status=True)


# ---- kubelet -------------------------------------------------------------------------------------
def run_kubelet(store: Store) -> None:
    for pod in store.list("Pod"):
        if _deleting(pod) or pod["status"].get("phase") != "Pending":
            continue
        try:
            startup = int(pod["metadata"]["annotations"].get("kubelite.io/startup-ticks", "2"))
        except ValueError:
            startup = 2
        if store.clock - pod["metadata"]["creationTimestamp"] < startup:
            continue
        bad = any(c["image"].endswith(":bad") for c in pod["spec"]["containers"])
        pod["status"] = {
            "phase": "Running",
            "ready": not bad,
            "readySinceTick": None if bad else store.clock,
        }
        store.update("Pod", pod["metadata"]["namespace"], pod["metadata"]["name"], pod, status=True)


def tick(store: Store, memory: dict) -> None:
    store.clock += 1
    run_gc(store)
    run_deployments(store, memory)
    run_replicasets(store)
    run_kubelet(store)
