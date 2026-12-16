"""Megatron-style tensor-parallel building blocks (no sequence parallelism)."""
import torch
import torch.distributed as dist
import torch.nn as nn
import torch.nn.functional as F

from . import mpu


def vocab_range(V: int, tp: int, t: int):
    c = -(-V // tp)
    start, end = t * c, min(V, (t + 1) * c)
    if start >= end:
        raise ValueError(f"vocab_size {V} too small for tp={tp}: rank {t} would own no rows")
    return start, end


class _CopyToTP(torch.autograd.Function):
    """Identity forward; all-reduce of the gradient over TP in backward."""

    @staticmethod
    def forward(ctx, x):
        return x

    @staticmethod
    def backward(ctx, g):
        if mpu.tp_size() == 1:
            return g
        g = g.contiguous().clone()
        dist.all_reduce(g, group=mpu.tp_group())
        return g


class _ReduceFromTP(torch.autograd.Function):
    """All-reduce over TP in forward; identity in backward."""

    @staticmethod
    def forward(ctx, x):
        if mpu.tp_size() == 1:
            return x
        x = x.contiguous().clone()
        dist.all_reduce(x, group=mpu.tp_group())
        return x

    @staticmethod
    def backward(ctx, g):
        return g


copy_to_tp = _CopyToTP.apply
reduce_from_tp = _ReduceFromTP.apply


class ColumnParallelLinear(nn.Module):
    def __init__(self, in_f, out_local, bias=True):
        super().__init__()
        self.weight = nn.Parameter(torch.empty(out_local, in_f))
        self.bias = nn.Parameter(torch.zeros(out_local)) if bias else None

    def forward(self, x):
        return F.linear(copy_to_tp(x), self.weight, self.bias)


class RowParallelLinear(nn.Module):
    """Input is split along features; bias is replicated and added after the reduce."""

    def __init__(self, in_local, out_f, bias=True):
        super().__init__()
        self.weight = nn.Parameter(torch.empty(out_f, in_local))
        self.bias = nn.Parameter(torch.zeros(out_f)) if bias else None

    def forward(self, x):
        y = reduce_from_tp(F.linear(x, self.weight))
        return y + self.bias if self.bias is not None else y


class VocabParallelEmbedding(nn.Module):
    def __init__(self, V, D):
        super().__init__()
        self.start, self.end = vocab_range(V, mpu.tp_size(), mpu.tp_rank())
        self.weight = nn.Parameter(torch.empty(self.end - self.start, D))

    def forward(self, idx):
        outside = (idx < self.start) | (idx >= self.end)
        local = (idx - self.start).masked_fill(outside, 0)
        out = F.embedding(local, self.weight).masked_fill(outside.unsqueeze(-1), 0.0)
        return reduce_from_tp(out)


class _VocabParallelCE(torch.autograd.Function):
    """Per-token cross entropy from vocab-sharded logits. Never builds full-vocab tensors."""

    @staticmethod
    def forward(ctx, logits, target, start, end):
        group = mpu.tp_group()
        multi = mpu.tp_size() > 1
        lmax = logits.max(dim=-1).values
        if multi:
            dist.all_reduce(lmax, op=dist.ReduceOp.MAX, group=group)
        exp = logits - lmax.unsqueeze(-1)  # new tensor, reused in place below
        inside = (target >= start) & (target < end)
        local_t = (target - start).masked_fill(~inside, 0)
        picked = exp.gather(-1, local_t.unsqueeze(-1)).squeeze(-1).masked_fill(~inside, 0.0)
        exp.exp_()
        sum_exp = exp.sum(dim=-1)
        if multi:
            dist.all_reduce(picked, group=group)
            dist.all_reduce(sum_exp, group=group)
        loss = torch.log(sum_exp) - picked
        exp.div_(sum_exp.unsqueeze(-1))  # now softmax over the local slice
        ctx.save_for_backward(exp, local_t, inside)
        return loss

    @staticmethod
    def backward(ctx, g):
        softmax, local_t, inside = ctx.saved_tensors
        grad = softmax.clone()
        grad.scatter_add_(-1, local_t.unsqueeze(-1), -inside.to(grad.dtype).unsqueeze(-1))
        grad.mul_(g.unsqueeze(-1))
        return grad, None, None, None


def vocab_parallel_cross_entropy(logits_local, target, start, end):
    """Mean token cross entropy. logits_local: (B, T, end-start); target: (B, T)."""
    return _VocabParallelCE.apply(logits_local, target, start, end).mean()
