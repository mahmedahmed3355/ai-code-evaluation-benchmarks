"""Memory probe injected into the agent's processes via PYTHONPATH.

When MEMPROBE_DIR is set, a daemon thread samples all live CPU tensors visible to
the garbage collector, deduplicated by storage, and records
  * peak total bytes of live tensor storage, and
  * peak bytes of the single largest storage.
Results go to MEMPROBE_DIR/rank<RANK>_<pid>.json (only for processes with RANK set).
"""
import os

_dir = os.environ.get("MEMPROBE_DIR")
if _dir and os.environ.get("RANK") is not None:
    import atexit
    import gc
    import json
    import sys
    import threading
    import time

    _peak = {"total": 0, "max_single": 0, "samples": 0}
    _path = os.path.join(_dir, f"rank{os.environ['RANK']}_{os.getpid()}.json")
    _interval = float(os.environ.get("MEMPROBE_INTERVAL", "0.01"))

    def _sample():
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
        changed = False
        if total > _peak["total"]:
            _peak["total"], changed = total, True
        if biggest > _peak["max_single"]:
            _peak["max_single"], changed = biggest, True
        return changed

    def _dump():
        try:
            tmp = _path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(_peak, f)
            os.replace(tmp, _path)
        except Exception:
            pass

    def _loop():
        last = 0.0
        while True:
            if _sample() or time.time() - last > 1.0:
                _dump()
                last = time.time()
            time.sleep(_interval)

    threading.Thread(target=_loop, daemon=True).start()
    atexit.register(_dump)
