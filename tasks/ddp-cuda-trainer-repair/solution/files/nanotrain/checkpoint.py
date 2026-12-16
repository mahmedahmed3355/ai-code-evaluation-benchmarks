"""Checkpointing with exact resume (SPEC.md section 7).

Rank 0 writes a single file holding the bare model, the optimizer, the step
and every rank's CPU + CUDA RNG state. The write goes to a temp file and is
renamed, so a crash never leaves a torn checkpoint behind.
"""
import os

import torch
import torch.distributed as dist

CKPT_NAME = "ckpt.pt"


def _rng_state():
    return {"cpu": torch.get_rng_state(), "cuda": torch.cuda.get_rng_state()}


def save_checkpoint(out_dir, model, optimizer, next_step):
    world = dist.get_world_size()
    rank = dist.get_rank()
    states = [None] * world
    dist.all_gather_object(states, _rng_state())
    if rank == 0:
        payload = {
            "model": {k: v.detach().cpu() for k, v in model.state_dict().items()},
            "optimizer": optimizer.state_dict(),
            "next_step": next_step,
            "world_size": world,
            "rng": states,
        }
        path = os.path.join(out_dir, CKPT_NAME)
        tmp = path + ".tmp"
        torch.save(payload, tmp)
        os.replace(tmp, path)
    dist.barrier()


def load_checkpoint(out_dir, model, optimizer):
    """Load into the bare (unwrapped) model; return the next step to run."""
    path = os.path.join(out_dir, CKPT_NAME)
    payload = torch.load(path, map_location="cpu", weights_only=False)
    world = dist.get_world_size()
    if payload["world_size"] != world:
        raise RuntimeError(f"checkpoint was written with world_size={payload['world_size']}, now {world}")
    model.load_state_dict(payload["model"])
    optimizer.load_state_dict(payload["optimizer"])
    rng = payload["rng"][dist.get_rank()]
    torch.set_rng_state(rng["cpu"])
    torch.cuda.set_rng_state(rng["cuda"])
    return payload["next_step"]
