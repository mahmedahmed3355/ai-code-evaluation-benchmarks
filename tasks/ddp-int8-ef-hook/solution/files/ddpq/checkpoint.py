"""Checkpoint: rank 0 writes model/optimizer/meta; every rank writes its own error buffers."""
import os

import torch
import torch.distributed as dist


def _atomic_save(obj, path):
    tmp = path + ".tmp"
    torch.save(obj, tmp)
    os.replace(tmp, path)


def save(out, model, opt, hook, next_step, world, compress):
    rank = dist.get_rank()
    d = os.path.join(out, "ckpt")
    if rank == 0:
        os.makedirs(d, exist_ok=True)
    dist.barrier()
    if hook is not None:
        _atomic_save(hook.state_dict(), os.path.join(d, f"ef_rank{rank}.pt"))
    dist.barrier()
    if rank == 0:
        _atomic_save({"model": model.state_dict(), "opt": opt.state_dict()}, os.path.join(d, "state.pt"))
        # meta last: its presence marks a complete checkpoint
        _atomic_save({"next_step": next_step, "world": world, "compress": compress}, os.path.join(d, "meta.pt"))
    dist.barrier()


def load(out, model, opt, hook, world, compress, device):
    d = os.path.join(out, "ckpt")
    meta = torch.load(os.path.join(d, "meta.pt"), weights_only=False)
    if meta["world"] != world or meta["compress"] != compress:
        raise SystemExit(f"cannot resume: checkpoint has world={meta['world']} compress={meta['compress']}")
    st = torch.load(os.path.join(d, "state.pt"), map_location=device, weights_only=False)
    model.load_state_dict(st["model"])
    opt.load_state_dict(st["opt"])
    if hook is not None:
        ef = torch.load(os.path.join(d, f"ef_rank{dist.get_rank()}.pt"), weights_only=True)
        hook.load_state_dict(ef, device)
    return meta["next_step"]
