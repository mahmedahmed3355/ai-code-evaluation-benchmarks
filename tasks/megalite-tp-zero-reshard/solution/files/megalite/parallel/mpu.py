"""Process-group bookkeeping for the (dp, tp) grid. rank = dp_rank * tp + tp_rank."""
import torch.distributed as dist

_state = {}


def init(tp: int):
    world, rank = dist.get_world_size(), dist.get_rank()
    if tp < 1 or world % tp != 0:
        raise ValueError(f"--tp {tp} does not divide world size {world}")
    dp = world // tp
    tp_group = dp_group = None
    # every rank must create every group, in the same order
    for d in range(dp):
        ranks = [d * tp + t for t in range(tp)]
        g = dist.new_group(ranks)
        if rank in ranks:
            tp_group = g
    for t in range(tp):
        ranks = [d * tp + t for d in range(dp)]
        g = dist.new_group(ranks)
        if rank in ranks:
            dp_group = g
    _state.update(tp=tp, dp=dp, tp_rank=rank % tp, dp_rank=rank // tp, tp_group=tp_group, dp_group=dp_group)


def tp_size():
    return _state["tp"]


def dp_size():
    return _state["dp"]


def tp_rank():
    return _state["tp_rank"]


def dp_rank():
    return _state["dp_rank"]


def tp_group():
    return _state["tp_group"]


def dp_group():
    return _state["dp_group"]
