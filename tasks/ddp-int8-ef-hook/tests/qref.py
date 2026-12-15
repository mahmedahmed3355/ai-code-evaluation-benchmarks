"""Reference implementation of SPEC.md section 5 with eager PyTorch ops.

Every op is a separate elementwise CUDA kernel, so there is no FMA contraction.
Divisions use tensor divisors on purpose: PyTorch turns division by a Python
scalar into multiplication by a reciprocal, which is not IEEE division.
"""
import numpy as np
import torch

B = 256


class Table:
    """Padded (nb, 256) gather index for a segment layout."""

    def __init__(self, starts, lens, n, device):
        rows, valid, blk_of = [], [], np.zeros(n, dtype=np.int64)
        b = 0
        for st, ln in zip(starts, lens):
            for o in range(0, ln, B):
                m = min(B, ln - o)
                idx = np.full(B, st + o, dtype=np.int64)
                idx[:m] = np.arange(st + o, st + o + m)
                v = np.zeros(B, dtype=bool)
                v[:m] = True
                rows.append(idx)
                valid.append(v)
                blk_of[st + o : st + o + m] = b
                b += 1
        self.nb = b
        self.idx = torch.from_numpy(np.stack(rows) if rows else np.zeros((0, B), np.int64)).to(device)
        self.valid = torch.from_numpy(np.stack(valid) if valid else np.zeros((0, B), bool)).to(device)
        self.flat_idx = self.idx[self.valid]
        self.blk_of = torch.from_numpy(blk_of).to(device)


def quantize_ef_ref(g, e, table):
    c = (g[table.idx] + e[table.idx]).masked_fill(~table.valid, 0.0)     # (nb, B)
    a = c.abs().amax(dim=1)
    s = a / torch.full_like(a, 127.0)
    zero = s == 0
    safe = torch.where(zero, torch.ones_like(s), s)
    q = torch.round(c / safe[:, None]).clamp_(-127, 127)
    q = torch.where(zero[:, None], torch.zeros_like(q), q)
    e_new = c - q * s[:, None]
    q_out = torch.zeros(g.numel(), dtype=torch.int8, device=g.device)
    q_out[table.flat_idx] = q[table.valid].to(torch.int8)
    e[table.flat_idx] = e_new[table.valid]
    return q_out, s


def dequant_mean_ref(q_all, s_all, table):
    W, n = q_all.shape
    acc = torch.zeros(n, device=q_all.device)
    for r in range(W):
        acc = acc + q_all[r].float() * s_all[r][table.blk_of]
    return acc / torch.full_like(acc, float(W))
