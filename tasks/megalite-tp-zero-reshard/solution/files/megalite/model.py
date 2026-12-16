"""Tensor-parallel GPT. With tp == 1 it is an ordinary single-process GPT.

Parameter names match the canonical state_dict in SPEC.md section 3.
"""
import math

import torch
import torch.nn as nn
import torch.nn.functional as F

from .parallel import mpu
from .parallel.layers import (
    ColumnParallelLinear,
    RowParallelLinear,
    VocabParallelEmbedding,
    vocab_parallel_cross_entropy,
    vocab_range,
)
from .parallel.sharding import shard


class Attention(nn.Module):
    def __init__(self, cfg, tp):
        super().__init__()
        D, H = cfg["d_model"], cfg["n_head"]
        if H % tp:
            raise ValueError(f"n_head={H} not divisible by tp={tp}")
        self.h_local = H // tp
        self.hd = D // H
        self.qkv = ColumnParallelLinear(D, 3 * self.h_local * self.hd)
        self.proj = RowParallelLinear(self.h_local * self.hd, D)

    def forward(self, x):
        B, T, _ = x.shape
        q, k, v = self.qkv(x).split(self.h_local * self.hd, dim=2)
        q, k, v = (t.reshape(B, T, self.h_local, self.hd).transpose(1, 2) for t in (q, k, v))
        y = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        return self.proj(y.transpose(1, 2).reshape(B, T, self.h_local * self.hd))


class MLP(nn.Module):
    def __init__(self, cfg, tp):
        super().__init__()
        D, Fd = cfg["d_model"], cfg["d_ff"]
        if Fd % tp:
            raise ValueError(f"d_ff={Fd} not divisible by tp={tp}")
        self.fc = ColumnParallelLinear(D, Fd // tp)
        self.proj = RowParallelLinear(Fd // tp, D)

    def forward(self, x):
        return self.proj(F.gelu(self.fc(x), approximate="tanh"))


class Block(nn.Module):
    def __init__(self, cfg, tp):
        super().__init__()
        self.ln1 = nn.LayerNorm(cfg["d_model"])
        self.attn = Attention(cfg, tp)
        self.ln2 = nn.LayerNorm(cfg["d_model"])
        self.mlp = MLP(cfg, tp)

    def forward(self, x):
        x = x + self.attn(self.ln1(x))
        return x + self.mlp(self.ln2(x))


class TPGPT(nn.Module):
    def __init__(self, cfg):
        super().__init__()
        tp = mpu.tp_size()
        self.V = cfg["vocab_size"]
        self.vstart, self.vend = vocab_range(self.V, tp, mpu.tp_rank())
        self.tok_emb = VocabParallelEmbedding(self.V, cfg["d_model"])
        self.pos_emb = nn.Embedding(cfg["seq_len"], cfg["d_model"])
        self.blocks = nn.ModuleList([Block(cfg, tp) for _ in range(cfg["n_layer"])])
        self.ln_f = nn.LayerNorm(cfg["d_model"])
        self.lm_head = ColumnParallelLinear(cfg["d_model"], self.vend - self.vstart, bias=False)

    def forward(self, idx, target):
        T = idx.shape[1]
        h = self.tok_emb(idx) + self.pos_emb(torch.arange(T))
        for b in self.blocks:
            h = b(h)
        logits_local = self.lm_head(self.ln_f(h))
        return vocab_parallel_cross_entropy(logits_local, target, self.vstart, self.vend)

    @torch.no_grad()
    def load_canonical(self, sd):
        tp, t = mpu.tp_size(), mpu.tp_rank()
        own = dict(self.named_parameters())
        missing = set(own) - set(sd)
        extra = set(sd) - set(own)
        if missing or extra:
            raise KeyError(f"canonical state_dict mismatch: missing={sorted(missing)} unexpected={sorted(extra)}")
        for name, p in own.items():
            local = shard(name, sd[name], tp, t, self.V)
            if local.shape != p.shape:
                raise ValueError(f"{name}: shard {tuple(local.shape)} vs param {tuple(p.shape)}")
            p.copy_(local)


def canonical_init(cfg):
    """Deterministic canonical initial weights (call after torch.manual_seed)."""
    V, S, D, Fd, L = cfg["vocab_size"], cfg["seq_len"], cfg["d_model"], cfg["d_ff"], cfg["n_layer"]
    std, pstd = 0.02, 0.02 / math.sqrt(2 * L)
    sd = {"tok_emb.weight": torch.randn(V, D) * std, "pos_emb.weight": torch.randn(S, D) * std}
    for i in range(L):
        b = f"blocks.{i}."
        sd[b + "ln1.weight"], sd[b + "ln1.bias"] = torch.ones(D), torch.zeros(D)
        sd[b + "attn.qkv.weight"], sd[b + "attn.qkv.bias"] = torch.randn(3 * D, D) * std, torch.zeros(3 * D)
        sd[b + "attn.proj.weight"], sd[b + "attn.proj.bias"] = torch.randn(D, D) * pstd, torch.zeros(D)
        sd[b + "ln2.weight"], sd[b + "ln2.bias"] = torch.ones(D), torch.zeros(D)
        sd[b + "mlp.fc.weight"], sd[b + "mlp.fc.bias"] = torch.randn(Fd, D) * std, torch.zeros(Fd)
        sd[b + "mlp.proj.weight"], sd[b + "mlp.proj.bias"] = torch.randn(D, Fd) * pstd, torch.zeros(D)
    sd["ln_f.weight"], sd["ln_f.bias"] = torch.ones(D), torch.zeros(D)
    sd["lm_head.weight"] = torch.randn(V, D) * std
    return sd
