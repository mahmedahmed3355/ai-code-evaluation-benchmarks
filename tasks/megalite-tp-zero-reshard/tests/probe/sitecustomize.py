"""Memory probe injected into the agent's processes via PYTHONPATH.

When MEMPROBE_DIR is set (and RANK, i.e. under torchrun), the probe records
  * peak total bytes of live CPU tensor storage (deduplicated by storage), and
  * peak bytes of the single largest storage,
into MEMPROBE_DIR/rank<RANK>_<pid>.json.

Samples are taken on the training thread only, at points every implementation passes
through: after every torch.distributed collective, after every nn.Module forward, and at
exit. (An earlier version sampled from a background thread with gc.get_objects(); that can
break CPython tuple construction on the main thread mid-import - SystemError in
_PyTuple_Resize - so it was replaced.)
"""
import os
import sys

_dir = os.environ.get("MEMPROBE_DIR")
if _dir and os.environ.get("RANK") is not None:
    import atexit
    import functools
    import gc
    import importlib.abc
    import importlib.util
    import json

    _peak = {"total": 0, "max_single": 0, "samples": 0}
    _path = os.path.join(_dir, f"rank{os.environ['RANK']}_{os.getpid()}.json")
    _COLLECTIVES = (
        "all_reduce", "all_gather", "all_gather_into_tensor", "all_gather_object", "reduce_scatter",
        "reduce_scatter_tensor", "broadcast", "all_to_all", "all_to_all_single", "reduce", "gather", "scatter",
    )

    def _dump():
        try:
            tmp = _path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(_peak, f)
            os.replace(tmp, _path)
        except Exception:
            pass

    def _sample(*_args, **_kwargs):
        torch = sys.modules.get("torch")
        if torch is None:
            return
        seen = {}
        for o in gc.get_objects():
            try:
                if isinstance(o, torch.Tensor) and o.device.type == "cpu" and o.layout == torch.strided:
                    st = o.untyped_storage()
                    ptr = st.data_ptr()
                    if ptr and ptr not in seen:
                        seen[ptr] = st.nbytes()
            except Exception:
                pass
        total = sum(seen.values())
        biggest = max(seen.values(), default=0)
        _peak["samples"] += 1
        if total > _peak["total"] or biggest > _peak["max_single"]:
            _peak["total"] = max(_peak["total"], total)
            _peak["max_single"] = max(_peak["max_single"], biggest)
            _dump()

    def _wrap(fn):
        @functools.wraps(fn)
        def inner(*a, **k):
            out = fn(*a, **k)
            _sample()
            return out

        return inner

    def _install(dist):
        for name in _COLLECTIVES:
            fn = getattr(dist, name, None)
            if callable(fn):
                setattr(dist, name, _wrap(fn))
        init = dist.init_process_group

        @functools.wraps(init)
        def init_process_group(*a, **k):
            out = init(*a, **k)
            import torch.nn.modules.module as mm

            mm.register_module_forward_hook(lambda *_: _sample())
            return out

        dist.init_process_group = init_process_group

    class _Finder(importlib.abc.MetaPathFinder):
        """Run _install right after torch.distributed finishes importing (on the importing thread)."""

        def find_spec(self, name, path=None, target=None):
            if name != "torch.distributed":
                return None
            sys.meta_path.remove(self)
            spec = importlib.util.find_spec(name)
            if spec is None or spec.loader is None:
                return spec
            original = spec.loader.exec_module

            def exec_module(module):
                original(module)
                _install(module)

            spec.loader.exec_module = exec_module
            return spec

    sys.meta_path.insert(0, _Finder())
    atexit.register(lambda: (_sample(), _dump()))
