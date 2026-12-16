"""HTTP API. `create_app()` returns an independent control plane (its own store and clock)."""

from __future__ import annotations

import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from . import controllers, selectors
from .store import ApiError, Store

PLURALS = {"deployments": "Deployment", "replicasets": "ReplicaSet", "pods": "Pod"}
GROUP_OF = {"Deployment": "apps/v1", "ReplicaSet": "apps/v1", "Pod": "v1"}


def _status(code: int, reason: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"kind": "Status", "status": "Failure", "reason": reason, "message": message, "code": code}, status_code=code
    )


def create_app() -> FastAPI:
    app = FastAPI(title="kubelite")
    store = Store()
    memory: dict = {}
    app.state.store = store

    @app.exception_handler(ApiError)
    async def _api_error(_req: Request, exc: ApiError):
        return _status(exc.code, exc.reason, exc.message)

    def _kind(group: str, plural: str) -> str:
        kind = PLURALS.get(plural)
        if kind is None or GROUP_OF[kind] != group:
            raise ApiError(404, "NotFound", f"unknown resource {group}/{plural}")
        return kind

    async def _body(req: Request):
        try:
            return json.loads(await req.body())
        except ValueError:
            raise ApiError(400, "BadRequest", "body is not valid JSON") from None

    async def collection(req: Request, group: str, ns: str, plural: str):
        kind = _kind(group, plural)
        if req.method == "POST":
            return JSONResponse(store.create(kind, ns, await _body(req)), status_code=201)
        q = req.query_params
        sel = q.get("labelSelector")
        try:
            selectors.parse(sel)
        except selectors.SelectorError as e:
            raise ApiError(400, "BadRequest", str(e)) from None
        if q.get("watch") in ("1", "true"):
            raw = q.get("resourceVersion")
            if raw is None or not raw.isdigit():
                raise ApiError(400, "BadRequest", "watch needs a numeric resourceVersion")
            events = store.watch(kind, ns, int(raw), sel)
            body = "".join(json.dumps(e, sort_keys=True) + "\n" for e in events)
            return Response(body, media_type="application/x-ndjson")
        return {
            "kind": f"{kind}List",
            "metadata": {"resourceVersion": str(store.rv)},
            "items": store.list(kind, ns, sel),
        }

    async def item(req: Request, group: str, ns: str, plural: str, name: str, sub: str | None = None):
        kind = _kind(group, plural)
        if sub not in (None, "status"):
            raise ApiError(404, "NotFound", f"unknown subresource {sub}")
        if req.method == "GET":
            return store.get(kind, ns, name)
        if req.method == "DELETE":
            if sub:
                raise ApiError(405, "MethodNotAllowed", "cannot delete a subresource")
            return store.delete(kind, ns, name, req.query_params.get("propagationPolicy", "Background"))
        store.get(kind, ns, name)
        if req.method == "PATCH":
            ctype = req.headers.get("content-type", "").split(";")[0].strip()
            if ctype not in ("application/merge-patch+json", "application/json", ""):
                raise ApiError(415, "UnsupportedMediaType", "use application/merge-patch+json")
            return store.update(kind, ns, name, await _body(req), status=sub == "status", patch=True)
        return store.update(kind, ns, name, await _body(req), status=sub == "status")

    for prefix, group in (("/apis/apps/v1", "apps/v1"), ("/api/v1", "v1")):

        async def _coll(req: Request, ns: str, plural: str, _g=group):
            return await collection(req, _g, ns, plural)

        async def _item(req: Request, ns: str, plural: str, name: str, _g=group):
            return await item(req, _g, ns, plural, name)

        async def _sub(req: Request, ns: str, plural: str, name: str, sub: str, _g=group):
            return await item(req, _g, ns, plural, name, sub)

        app.add_api_route(f"{prefix}/namespaces/{{ns}}/{{plural}}", _coll, methods=["GET", "POST"])
        app.add_api_route(
            f"{prefix}/namespaces/{{ns}}/{{plural}}/{{name}}", _item, methods=["GET", "PUT", "PATCH", "DELETE"]
        )
        app.add_api_route(
            f"{prefix}/namespaces/{{ns}}/{{plural}}/{{name}}/{{sub}}", _sub, methods=["GET", "PUT", "PATCH", "DELETE"]
        )

    @app.post("/debug/tick")
    async def _tick(n: int = 1):
        if n < 1 or n > 1000:
            raise ApiError(400, "BadRequest", "n must be between 1 and 1000")
        for _ in range(n):
            controllers.tick(store, memory)
        return {"clock": store.clock, "resourceVersion": str(store.rv)}

    @app.post("/debug/compact")
    async def _compact():
        store.compact()
        return {"compactedResourceVersion": str(store.compacted_rv)}

    @app.get("/healthz")
    async def _health():
        return {"ok": True}

    return app


app = create_app()
