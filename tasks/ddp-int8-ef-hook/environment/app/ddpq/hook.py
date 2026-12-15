"""Prototype int8 gradient compression hook (pure PyTorch). Work in progress."""
import torch
import torch.distributed as dist

BLOCK = 256


class Int8Hook:
    def __init__(self, world_size):
        self.world = world_size
        self.err = {}  # bucket index -> error buffer

    def __call__(self, state, bucket):
        buf = bucket.buffer()
        i = bucket.index()
        e = self.err.get(i)
        if e is None or e.numel() != buf.numel():
            e = torch.zeros_like(buf)
        c = buf + e
        n = c.numel()
        pad = (-n) % BLOCK
        cp = torch.nn.functional.pad(c, (0, pad)).view(-1, BLOCK)
        s = cp.abs().amax(dim=1, keepdim=True) / 127.0
        q = (cp / s.clamp_min(1e-30)).to(torch.int8)
        self.err[i] = (q.float() * s - cp).view(-1)[:n]
        work = dist.all_reduce(q, async_op=True)

        def finish(fut):
            summed = fut.value()[0]
            return (summed.float() * s / self.world).view(-1)[:n]

        return work.get_future().then(finish)
