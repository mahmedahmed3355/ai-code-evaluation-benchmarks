"""int8 error-feedback DDP communication hook (SPEC.md section 5).

Error buffers are keyed by parameter name, never by bucket index: DDP rebuilds
(re-orders) buckets after the first iteration. For each distinct bucket layout
we keep one flat error tensor laid out like the bucket, and each parameter's
error buffer is a view into it, so the kernel reads and writes it in place.
"""
import torch
import torch.distributed as dist

from . import ops


class Int8EFHook:
    def __init__(self, model, world):
        self.world = world
        self.name_of = {p.data_ptr(): n for n, p in model.named_parameters()}  # param storage never moves
        self.ef = {}        # name -> 1-D fp32 tensor (view into a layout's flat buffer once seen)
        self._layouts = {}  # key -> (flat_e, starts, lens, names)

    # -- state for checkpoints ---------------------------------------------------
    def state_dict(self):
        return {n: t.detach().cpu().clone() for n, t in self.ef.items()}

    def load_state_dict(self, sd, device):
        self.ef = {n: t.to(device).reshape(-1).clone() for n, t in sd.items()}

    # -- layout handling ---------------------------------------------------------------
    def _layout(self, bucket):
        buf = bucket.buffer()
        base, es = buf.data_ptr(), buf.element_size()
        grads = bucket.gradients()
        names = [self.name_of[p.data_ptr()] for p in bucket.parameters()]
        starts = [(g.data_ptr() - base) // es for g in grads]
        lens = [g.numel() for g in grads]
        key = (tuple(names), tuple(starts), buf.numel())
        lay = self._layouts.get(key)
        if lay is None:
            flat = torch.zeros(buf.numel(), dtype=torch.float32, device=buf.device)
            lay = (flat, starts, lens, names)
            self._layouts[key] = lay
        flat = lay[0]
        for nm, st, ln in zip(names, starts, lens):
            view = flat[st : st + ln]
            cur = self.ef.get(nm)
            if cur is None or cur.data_ptr() != view.data_ptr():
                if cur is not None:
                    view.copy_(cur.reshape(-1))
                else:
                    view.zero_()
                self.ef[nm] = view
        return lay

    def __call__(self, state, bucket):
        buf = bucket.buffer()
        flat_e, starts, lens, _ = self._layout(bucket)
        q, s = ops.quantize_ef(buf, flat_e, starts, lens)
        W = self.world
        q_all = torch.empty(W * q.numel(), dtype=torch.int8, device=buf.device)
        s_all = torch.empty(W * s.numel(), dtype=torch.float32, device=buf.device)
        wq = dist.all_gather_into_tensor(q_all, q, async_op=True)
        ws = dist.all_gather_into_tensor(s_all, s, async_op=True)

        def finish(fut):
            wq.wait()
            ws.wait()
            return ops.dequant_mean(q_all.view(W, -1), s_all.view(W, -1), starts, lens)

        return ws.get_future().then(finish)
