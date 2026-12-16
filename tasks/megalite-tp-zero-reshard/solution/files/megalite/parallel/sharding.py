"""Mapping between canonical (unsharded) tensors and per-TP-rank local shards.

Local parameter names are identical to canonical names; only shapes differ.
"""
import torch

from .layers import vocab_range


def kind(name: str) -> str:
    if name in ("tok_emb.weight", "lm_head.weight"):
        return "vocab"
    if ".attn.qkv." in name:
        return "qkv"
    if name.endswith("attn.proj.weight") or name.endswith("mlp.proj.weight"):
        return "cols"
    if ".mlp.fc." in name:
        return "rows"
    return "rep"


def shard(name: str, full: torch.Tensor, tp: int, t: int, V: int) -> torch.Tensor:
    k = kind(name)
    if k == "rep" or tp == 1:
        return full.clone()
    if k == "vocab":
        s, e = vocab_range(V, tp, t)
        return full[s:e].clone()
    if k == "rows":
        n = full.shape[0] // tp
        return full[t * n : (t + 1) * n].clone()
    if k == "cols":
        n = full.shape[1] // tp
        return full[:, t * n : (t + 1) * n].clone()
    # qkv: rows are [q | k | v]; take this rank's heads from each section
    D = full.shape[0] // 3
    n = D // tp
    return torch.cat([full[i * D + t * n : i * D + (t + 1) * n] for i in range(3)]).clone()


def unshard(name: str, parts: list) -> torch.Tensor:
    tp = len(parts)
    k = kind(name)
    if k == "rep" or tp == 1:
        return parts[0].clone()
    if k in ("vocab", "rows"):
        return torch.cat(parts, dim=0)
    if k == "cols":
        return torch.cat(parts, dim=1)
    n = parts[0].shape[0] // 3
    return torch.cat([p[i * n : (i + 1) * n] for i in range(3) for p in parts], dim=0)


def is_replicated(name: str) -> bool:
    return kind(name) == "rep"
