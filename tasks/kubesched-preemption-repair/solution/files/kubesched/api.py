"""HTTP API. `create_app()` returns an independent cluster (its own store)."""

from __future__ import annotations

import copy
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import disruption, model, scheduler
from .model import ApiError


def create_app() -> FastAPI:
    app = FastAPI(title="kubesched")
    store = model.Store()
    app.state.store = store

    @app.exception_handler(ApiError)
    async def _api_error(_req: Request, exc: ApiError):
        return JSONResponse(
            {"kind": "Status", "status": "Failure", "reason": exc.reason, "message": exc.message, "code": exc.code},
            status_code=exc.code,
        )

    async def body_of(req: Request):
        try:
            return json.loads(await req.body())
        except ValueError:
            raise ApiError(400, "BadRequest", "body is not valid JSON") from None

    def _list(kind, items):
        return {"kind": f"{kind}List", "items": [copy.deepcopy(i) for i in items]}

    # ---- nodes ---------------------------------------------------------------------------------
    @app.post("/api/v1/nodes", status_code=201)
    async def create_node(req: Request):
        node = model.node_from(await body_of(req))
        if node["metadata"]["name"] in store.nodes:
            raise ApiError(409, "AlreadyExists", "node exists")
        store.nodes[node["metadata"]["name"]] = store.stamp(node)
        return copy.deepcopy(node)

    @app.get("/api/v1/nodes")
    async def list_nodes():
        return _list("Node", [store.nodes[n] for n in sorted(store.nodes)])

    def _node(name):
        if name not in store.nodes:
            raise ApiError(404, "NotFound", f"node {name} not found")
        return store.nodes[name]

    @app.get("/api/v1/nodes/{name}")
    async def get_node(name: str):
        return copy.deepcopy(_node(name))

    @app.delete("/api/v1/nodes/{name}")
    async def delete_node(name: str):
        node = _node(name)
        for p in store.bound_on(name):
            del store.pods[(p["metadata"]["namespace"], p["metadata"]["name"])]
        for p in store.pods.values():
            if p["status"]["nominatedNodeName"] == name:
                p["status"]["nominatedNodeName"] = None
        del store.nodes[name]
        return copy.deepcopy(node)

    @app.post("/api/v1/nodes/{name}/cordon")
    async def cordon(name: str):
        _node(name)["spec"]["unschedulable"] = True
        return copy.deepcopy(store.nodes[name])

    @app.post("/api/v1/nodes/{name}/uncordon")
    async def uncordon(name: str):
        _node(name)["spec"]["unschedulable"] = False
        return copy.deepcopy(store.nodes[name])

    @app.post("/api/v1/nodes/{name}/drain")
    async def drain(name: str):
        return disruption.drain(store, name)

    # ---- priority classes ----------------------------------------------------------------------
    @app.post("/apis/scheduling.k8s.io/v1/priorityclasses", status_code=201)
    async def create_pc(req: Request):
        pc = model.priority_class_from(await body_of(req))
        if pc["metadata"]["name"] in store.classes:
            raise ApiError(409, "AlreadyExists", "priority class exists")
        store.classes[pc["metadata"]["name"]] = store.stamp(pc)
        return copy.deepcopy(pc)

    @app.get("/apis/scheduling.k8s.io/v1/priorityclasses")
    async def list_pc():
        return _list("PriorityClass", [store.classes[n] for n in sorted(store.classes)])

    # ---- pods ----------------------------------------------------------------------------------
    @app.post("/api/v1/namespaces/{ns}/pods", status_code=201)
    async def create_pod(ns: str, req: Request):
        pod = model.pod_from(await body_of(req), ns, store.classes)
        key = (ns, pod["metadata"]["name"])
        if key in store.pods:
            raise ApiError(409, "AlreadyExists", "pod exists")
        store.pods[key] = store.stamp(pod)
        return copy.deepcopy(pod)

    @app.get("/api/v1/namespaces/{ns}/pods")
    async def list_pods(ns: str):
        return _list("Pod", [p for p in store.pods_sorted() if p["metadata"]["namespace"] == ns])

    def _pod(ns, name):
        pod = store.pods.get((ns, name))
        if pod is None:
            raise ApiError(404, "NotFound", f"pod {ns}/{name} not found")
        return pod

    @app.get("/api/v1/namespaces/{ns}/pods/{name}")
    async def get_pod(ns: str, name: str):
        return copy.deepcopy(_pod(ns, name))

    @app.delete("/api/v1/namespaces/{ns}/pods/{name}")
    async def delete_pod(ns: str, name: str):
        pod = _pod(ns, name)
        del store.pods[(ns, name)]
        return copy.deepcopy(pod)

    @app.post("/api/v1/namespaces/{ns}/pods/{name}/eviction", status_code=201)
    async def evict(ns: str, name: str):
        disruption.evict(store, ns, name)
        return {"kind": "Status", "status": "Success", "code": 201}

    # ---- disruption budgets --------------------------------------------------------------------
    @app.post("/apis/policy/v1/namespaces/{ns}/poddisruptionbudgets", status_code=201)
    async def create_pdb(ns: str, req: Request):
        pdb = model.pdb_from(await body_of(req), ns)
        key = (ns, pdb["metadata"]["name"])
        if key in store.pdbs:
            raise ApiError(409, "AlreadyExists", "budget exists")
        store.pdbs[key] = store.stamp(pdb)
        return disruption.with_status(store, pdb)

    @app.get("/apis/policy/v1/namespaces/{ns}/poddisruptionbudgets")
    async def list_pdbs(ns: str):
        items = [disruption.with_status(store, b) for (bns, _), b in sorted(store.pdbs.items()) if bns == ns]
        return _list("PodDisruptionBudget", items)

    @app.get("/apis/policy/v1/namespaces/{ns}/poddisruptionbudgets/{name}")
    async def get_pdb(ns: str, name: str):
        pdb = store.pdbs.get((ns, name))
        if pdb is None:
            raise ApiError(404, "NotFound", "budget not found")
        return disruption.with_status(store, pdb)

    @app.delete("/apis/policy/v1/namespaces/{ns}/poddisruptionbudgets/{name}")
    async def delete_pdb(ns: str, name: str):
        pdb = store.pdbs.pop((ns, name), None)
        if pdb is None:
            raise ApiError(404, "NotFound", "budget not found")
        return copy.deepcopy(pdb)

    # ---- scheduler -----------------------------------------------------------------------------
    @app.post("/debug/schedule")
    async def run_schedule():
        return scheduler.schedule(store)

    @app.get("/healthz")
    async def health():
        return {"ok": True}

    return app


app = create_app()
