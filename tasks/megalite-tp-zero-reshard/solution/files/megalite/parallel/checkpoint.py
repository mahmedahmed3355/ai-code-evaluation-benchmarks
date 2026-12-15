"""Layout-independent checkpoints.

Everything is stored in canonical (unsharded) coordinates, so a checkpoint
written with (tp, dp) can be loaded with any other valid layout:

  OUT/ckpt/meta.pt            {"next_step", "global_batch", "names"}
  OUT/ckpt/model.pt           canonical state_dict
  OUT/ckpt/opt/{i}.pt         {"m": canonical m, "v": canonical v} for param i

Optimizer moments are gathered and written one parameter at a time so no rank
ever holds the full optimizer state (keeps ZeRO-1's memory bound while saving).
A fresh directory is written next to the old one and swapped in at the end.
"""
import os
import shutil

import torch
import torch.distributed as dist

from . import mpu
from .sharding import shard, unshard


def _tp_unshard(name, local):
    if mpu.tp_size() == 1:
        return local
    parts = [None] * mpu.tp_size()
    dist.all_gather_object(parts, local, group=mpu.tp_group())
    return unshard(name, parts)


@torch.no_grad()
def canonical_model(model):
    """Canonical state_dict; complete on rank 0 (other ranks get it too when tp > 1)."""
    return {n: _tp_unshard(n, p.detach().clone()) for n, p in model.named_parameters()}


@torch.no_grad()
def save(out_dir, model, opt, next_step, global_batch):
    rank = dist.get_rank()
    final_dir = os.path.join(out_dir, "ckpt")
    tmp_dir = os.path.join(out_dir, "ckpt.tmp")
    if rank == 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        os.makedirs(os.path.join(tmp_dir, "opt"))
    dist.barrier()

    model_sd = canonical_model(model)
    if rank == 0:
        torch.save(model_sd, os.path.join(tmp_dir, "model.pt"))
    del model_sd

    names = [n for n, _ in model.named_parameters()]
    for i, name in enumerate(names):
        m_local, v_local = opt.full_local_state(i)          # all DP slices
        m_c, v_c = _tp_unshard(name, m_local), _tp_unshard(name, v_local)
        if rank == 0:
            torch.save({"m": m_c, "v": v_c}, os.path.join(tmp_dir, "opt", f"{i}.pt"))
        del m_local, v_local, m_c, v_c

    if rank == 0:
        torch.save({"next_step": next_step, "global_batch": global_batch, "names": names},
                   os.path.join(tmp_dir, "meta.pt"))
        shutil.rmtree(final_dir, ignore_errors=True)
        os.replace(tmp_dir, final_dir)
    dist.barrier()


@torch.no_grad()
def load(out_dir, model, opt, global_batch, V):
    d = os.path.join(out_dir, "ckpt")
    meta = torch.load(os.path.join(d, "meta.pt"), weights_only=False)
    if meta["global_batch"] != global_batch:
        raise SystemExit(f"cannot resume: checkpoint global batch {meta['global_batch']} != current {global_batch}")
    model.load_canonical(torch.load(os.path.join(d, "model.pt"), weights_only=True))
    names = [n for n, _ in model.named_parameters()]
    if names != meta["names"]:
        raise SystemExit("cannot resume: parameter list differs from checkpoint")
    tp, t = mpu.tp_size(), mpu.tp_rank()
    for i, name in enumerate(names):
        st = torch.load(os.path.join(d, "opt", f"{i}.pt"), weights_only=True)
        opt.load_full_local_state(i, shard(name, st["m"], tp, t, V), shard(name, st["v"], tp, t, V))
    return meta["next_step"]
