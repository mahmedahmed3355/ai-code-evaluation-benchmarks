"""ZeRO stage-1 AdamW over the DP group, with TP-aware global gradient norm.

Every local parameter is split into dp contiguous flat slices of size
ceil(numel / dp); DP rank d keeps AdamW moments only for slice d.
"""
import math

import torch
import torch.distributed as dist

from . import mpu
from .sharding import is_replicated


def slice_bounds(n: int, dp: int, d: int):
    c = -(-n // dp)
    lo = min(n, d * c)
    return lo, min(n, lo + c), c


class ZeroAdamW:
    def __init__(self, named_params, cfg):
        self.names = [n for n, _ in named_params]
        self.params = [p for _, p in named_params]
        self.b1, self.b2 = cfg["beta1"], cfg["beta2"]
        self.wd = cfg["weight_decay"]
        self.eps = 1e-8
        dp, d = mpu.dp_size(), mpu.dp_rank()
        self.bounds = [slice_bounds(p.numel(), dp, d) for p in self.params]
        self.m = [torch.zeros(hi - lo) for lo, hi, _ in self.bounds]
        self.v = [torch.zeros(hi - lo) for lo, hi, _ in self.bounds]

    # -- gradients ------------------------------------------------------------
    @torch.no_grad()
    def sync_grads(self):
        dp = mpu.dp_size()
        if dp == 1:
            return
        for p in self.params:
            dist.all_reduce(p.grad, group=mpu.dp_group())
            p.grad.div_(dp)

    @torch.no_grad()
    def grad_norm(self) -> float:
        sq = torch.zeros((), dtype=torch.float64)
        first_tp = mpu.tp_rank() == 0
        for n, p in zip(self.names, self.params):
            if is_replicated(n) and not first_tp:
                continue  # identical on every TP rank: count once
            sq += p.grad.double().pow(2).sum()
        if mpu.tp_size() > 1:
            dist.all_reduce(sq, group=mpu.tp_group())
        return math.sqrt(sq.item())

    # -- update ------------------------------------------------------------------
    @torch.no_grad()
    def step(self, lr: float, step_index: int, clip_coef: float):
        n_t = step_index + 1
        bc1 = 1 - self.b1 ** n_t
        bc2_sqrt = math.sqrt(1 - self.b2 ** n_t)
        dp = mpu.dp_size()
        for p, m, v, (lo, hi, c) in zip(self.params, self.m, self.v, self.bounds):
            flat_p = p.data.view(-1)
            if hi > lo:
                g = p.grad.view(-1)[lo:hi]
                if clip_coef != 1.0:
                    g = g * clip_coef
                ps = flat_p[lo:hi]
                if p.dim() >= 2:
                    ps.mul_(1 - lr * self.wd)
                m.lerp_(g, 1 - self.b1)
                v.mul_(self.b2).addcmul_(g, g, value=1 - self.b2)
                denom = (v.sqrt() / bc2_sqrt).add_(self.eps)
                ps.addcdiv_(m, denom, value=-lr / bc1)
            if dp > 1:
                mine = torch.zeros(c)
                mine[: hi - lo] = flat_p[lo:hi]
                parts = [torch.empty(c) for _ in range(dp)]
                dist.all_gather(parts, mine, group=mpu.dp_group())
                flat_p.copy_(torch.cat(parts)[: flat_p.numel()])

    def zero_grad(self):
        for p in self.params:
            p.grad = None

    # -- (de)serialization helpers used by checkpoint.py ----------------------------
    @torch.no_grad()
    def full_local_state(self, i: int):
        """Full (all DP slices) moments of local param i, on every DP rank."""
        lo, hi, c = self.bounds[i]
        n = self.params[i].numel()
        out = []
        for buf in (self.m[i], self.v[i]):
            if mpu.dp_size() == 1:
                out.append(buf.clone().view(self.params[i].shape))
                continue
            mine = torch.zeros(c)
            mine[: hi - lo] = buf
            parts = [torch.empty(c) for _ in range(mpu.dp_size())]
            dist.all_gather(parts, mine, group=mpu.dp_group())
            out.append(torch.cat(parts)[:n].view(self.params[i].shape))
        return out

    @torch.no_grad()
    def load_full_local_state(self, i: int, m_full: torch.Tensor, v_full: torch.Tensor):
        lo, hi, _ = self.bounds[i]
        self.m[i].copy_(m_full.reshape(-1)[lo:hi])
        self.v[i].copy_(v_full.reshape(-1)[lo:hi])
