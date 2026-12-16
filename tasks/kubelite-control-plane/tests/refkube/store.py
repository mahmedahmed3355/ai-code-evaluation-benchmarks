"""The versioned object store: resourceVersions, generations, finalizers, deletion and the event log."""

from __future__ import annotations

import copy

from . import objects, selectors

KIND_RANK = {"Deployment": 0, "ReplicaSet": 1, "Pod": 2}
SYSTEM_FIELDS = ("uid", "resourceVersion", "generation", "creationTimestamp", "deletionTimestamp")


class ApiError(Exception):
    def __init__(self, code: int, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.code, self.reason, self.message = code, reason, message or reason


def merge_patch(target, patch):
    """RFC 7386 JSON merge patch."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = copy.deepcopy(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def controller_uid(obj: dict) -> str | None:
    for r in obj["metadata"]["ownerReferences"]:
        if r.get("controller"):
            return r["uid"]
    return None


class Store:
    def __init__(self):
        self.objects: dict[tuple[str, str, str], dict] = {}
        self.rv = 0
        self.uid_seq = 0
        self.clock = 0
        self.compacted_rv = 0
        self.events: list[tuple] = []

    # ---- reads -------------------------------------------------------------------------------
    def get(self, kind, ns, name) -> dict:
        obj = self.objects.get((kind, ns, name))
        if obj is None:
            raise ApiError(404, "NotFound", f"{kind} {ns}/{name} not found")
        return copy.deepcopy(obj)

    def find(self, kind, ns, name) -> dict | None:
        obj = self.objects.get((kind, ns, name))
        return copy.deepcopy(obj) if obj is not None else None

    def list(self, kind, ns=None, selector=None) -> list[dict]:
        reqs = selector if isinstance(selector, list) else selectors.parse(selector)
        out = [
            o
            for (k, n, _), o in self.objects.items()
            if k == kind and (ns is None or n == ns) and selectors.matches(reqs, o["metadata"]["labels"])
        ]
        return [copy.deepcopy(o) for o in sorted(out, key=lambda o: (o["metadata"]["namespace"], o["metadata"]["name"]))]

    def all_sorted(self) -> list[dict]:
        return [
            copy.deepcopy(o)
            for _, o in sorted(self.objects.items(), key=lambda kv: (KIND_RANK[kv[0][0]], kv[0][1], kv[0][2]))
        ]

    def uids(self) -> set[str]:
        return {o["metadata"]["uid"] for o in self.objects.values()}

    def dependents(self, uid) -> list[dict]:
        return [o for o in self.all_sorted() if any(r["uid"] == uid for r in o["metadata"]["ownerReferences"])]

    # ---- writes ------------------------------------------------------------------------------
    def _record(self, kind, ns, old, new, final=None):
        self.events.append((self.rv, kind, ns, copy.deepcopy(old), copy.deepcopy(new), copy.deepcopy(final)))

    def create(self, kind, ns, body: dict) -> dict:
        if not isinstance(body, dict) or not isinstance(body.get("metadata"), dict):
            raise ApiError(400, "BadRequest", "metadata is required")
        if body.get("kind", kind) != kind:
            raise ApiError(400, "BadRequest", "kind does not match the URL")
        md = body["metadata"]
        if md.get("namespace", ns) != ns:
            raise ApiError(400, "BadRequest", "namespace does not match the URL")
        if not isinstance(md.get("name"), str):
            raise ApiError(422, "Invalid", "metadata.name is required")
        obj = {
            "apiVersion": objects.API_VERSION[kind],
            "kind": kind,
            "metadata": {
                "name": md["name"],
                "namespace": ns,
                "labels": copy.deepcopy(md.get("labels") or {}),
                "annotations": copy.deepcopy(md.get("annotations") or {}),
                "finalizers": copy.deepcopy(md.get("finalizers") or []),
                "ownerReferences": copy.deepcopy(md.get("ownerReferences") or []),
            },
            "spec": copy.deepcopy(body.get("spec")),
            "status": {"phase": "Pending", "ready": False, "readySinceTick": None} if kind == "Pod" else {},
        }
        try:
            objects.default_and_validate(obj, None)
        except objects.Invalid as e:
            raise ApiError(422, "Invalid", str(e)) from None
        if (kind, ns, md["name"]) in self.objects:
            raise ApiError(409, "AlreadyExists", f"{kind} {ns}/{md['name']} already exists")
        self.uid_seq += 1
        self.rv += 1
        obj["metadata"].update(
            uid=f"uid-{self.uid_seq}",
            resourceVersion=str(self.rv),
            generation=1,
            creationTimestamp=self.clock,
            deletionTimestamp=None,
        )
        self.objects[(kind, ns, md["name"])] = obj
        self._record(kind, ns, None, obj)
        return copy.deepcopy(obj)

    def _commit(self, old: dict, new: dict) -> dict:
        """Persist `new` in place of `old`. No change means no write; an object being deleted
        whose last finalizer went away is removed."""
        kind, ns, name = old["kind"], old["metadata"]["namespace"], old["metadata"]["name"]
        if new == old:
            return copy.deepcopy(old)
        if new["metadata"]["deletionTimestamp"] is not None and not new["metadata"]["finalizers"]:
            return self._remove(new)
        self.rv += 1
        new["metadata"]["resourceVersion"] = str(self.rv)
        self.objects[(kind, ns, name)] = new
        self._record(kind, ns, old, new)
        return copy.deepcopy(new)

    def _remove(self, obj: dict) -> dict:
        kind, ns, name = obj["kind"], obj["metadata"]["namespace"], obj["metadata"]["name"]
        old = self.objects.pop((kind, ns, name))
        self.rv += 1
        final = copy.deepcopy(obj)
        final["metadata"]["resourceVersion"] = str(self.rv)
        self._record(kind, ns, old, None, final)
        return final

    def update(self, kind, ns, name, body: dict, *, status: bool = False, patch: bool = False) -> dict:
        old = self.objects.get((kind, ns, name))
        if old is None:
            raise ApiError(404, "NotFound", f"{kind} {ns}/{name} not found")
        if not isinstance(body, dict):
            raise ApiError(400, "BadRequest", "body must be an object")
        if patch:
            body = merge_patch(old, body)
        md = body.get("metadata")
        if not isinstance(md, dict):
            raise ApiError(400, "BadRequest", "metadata is required")
        if body.get("kind", kind) != kind or md.get("name", name) != name or md.get("namespace", ns) != ns:
            raise ApiError(400, "BadRequest", "kind, name and namespace must match the URL")
        want_rv = md.get("resourceVersion")
        if want_rv is not None and want_rv != old["metadata"]["resourceVersion"]:
            raise ApiError(409, "Conflict", "the object has been modified")
        new = copy.deepcopy(old)
        if status:
            if not isinstance(body.get("status"), dict):
                raise ApiError(422, "Invalid", "status must be an object")
            new["status"] = copy.deepcopy(body["status"])
        else:
            new["spec"] = copy.deepcopy(body.get("spec"))
            for key, empty in (("labels", {}), ("annotations", {}), ("finalizers", []), ("ownerReferences", [])):
                val = md.get(key)
                new["metadata"][key] = copy.deepcopy(val) if val is not None else empty
            try:
                objects.default_and_validate(new, old)
            except objects.Invalid as e:
                raise ApiError(422, "Invalid", str(e)) from None
            if old["metadata"]["deletionTimestamp"] is not None:
                added = set(new["metadata"]["finalizers"]) - set(old["metadata"]["finalizers"])
                if added:
                    raise ApiError(422, "Invalid", "finalizers may not be added to an object being deleted")
            if new["spec"] != old["spec"]:
                new["metadata"]["generation"] = old["metadata"]["generation"] + 1
        return self._commit(old, new)

    def delete(self, kind, ns, name, policy: str = "Background") -> dict:
        old = self.objects.get((kind, ns, name))
        if old is None:
            raise ApiError(404, "NotFound", f"{kind} {ns}/{name} not found")
        if policy not in ("Background", "Foreground", "Orphan"):
            raise ApiError(400, "BadRequest", "propagationPolicy must be Background, Foreground or Orphan")
        if old["metadata"]["deletionTimestamp"] is not None:
            return copy.deepcopy(old)
        new = copy.deepcopy(old)
        fins = new["metadata"]["finalizers"]
        if policy == "Foreground":
            fins.append("foregroundDeletion")
        elif policy == "Orphan":
            fins.append("orphan")
        if not fins:
            return self._remove(new)
        new["metadata"]["deletionTimestamp"] = self.clock
        return self._commit(old, new)

    # ---- watch -------------------------------------------------------------------------------
    def compact(self):
        self.compacted_rv = self.rv
        self.events = []

    def watch(self, kind, ns, since: int, selector=None) -> list[dict]:
        if since < self.compacted_rv:
            raise ApiError(410, "Expired", "too old resource version")
        reqs = selectors.parse(selector)
        out = []
        for ev in self.events:
            rv, k, n, old, new, final = ev
            if rv <= since or k != kind or n != ns:
                continue
            was = old is not None and selectors.matches(reqs, old["metadata"]["labels"])
            now = new is not None and selectors.matches(reqs, new["metadata"]["labels"])
            if new is None:
                if was:
                    out.append({"type": "DELETED", "object": final})
            elif was and now:
                out.append({"type": "MODIFIED", "object": new})
            elif now:
                out.append({"type": "ADDED", "object": new})
            elif was:
                out.append({"type": "DELETED", "object": new})
        return copy.deepcopy(out)
