import argparse
import contextlib
import json
import math
import os

import torch
import torch.distributed as dist
import torch.nn.functional as F
from torch.nn.parallel import DistributedDataParallel as DDP

from .data import Data
from .model import Net


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--total-steps", type=int, required=True)
    ap.add_argument("--max-steps", type=int, default=None)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--init-from", default=None)
    ap.add_argument("--compress", choices=["none", "int8ef"], default="none")
    ap.add_argument("--set", action="append", default=[])
    return ap.parse_args()


def load_config(path, overrides):
    cfg = json.load(open(path))
    for kv in overrides:
        k, v = kv.split("=", 1)
        try:
            cfg[k] = json.loads(v)
        except json.JSONDecodeError:
            cfg[k] = v
    return cfg


def lr_at(s, cfg, total):
    w = cfg["warmup_steps"]
    if s < w:
        return cfg["lr"] * (s + 1) / w
    p = (s - w) / max(1, total - w)
    return cfg["min_lr"] + 0.5 * (cfg["lr"] - cfg["min_lr"]) * (1 + math.cos(math.pi * p))


def main():
    args = parse_args()
    cfg = load_config(args.config, args.set)
    torch.backends.cuda.matmul.allow_tf32 = True
    torch.backends.cudnn.allow_tf32 = True

    dist.init_process_group("nccl")
    rank, world = dist.get_rank(), dist.get_world_size()
    local = int(os.environ["LOCAL_RANK"])
    torch.cuda.set_device(local)
    dev = torch.device("cuda", local)
    os.makedirs(args.out, exist_ok=True)
    stop = args.max_steps if args.max_steps is not None else args.total_steps

    torch.manual_seed(cfg["seed"])
    model = Net(cfg).to(dev)
    if args.init_from:
        model.load_state_dict(torch.load(args.init_from, map_location=dev, weights_only=True))
    opt = torch.optim.AdamW(model.parameters(), lr=cfg["lr"], betas=(cfg["beta1"], cfg["beta2"]),
                            eps=1e-8, weight_decay=cfg["weight_decay"], foreach=False)
    start = 0
    ckpt = os.path.join(args.out, "ckpt.pt")
    if args.resume:
        st = torch.load(ckpt, map_location=dev, weights_only=False)
        model.load_state_dict(st["model"])
        opt.load_state_dict(st["opt"])
        start = st["step"]

    ddp = DDP(model, device_ids=[local], bucket_cap_mb=1)
    if args.compress == "int8ef":
        from .hook import Int8Hook

        ddp.register_comm_hook(None, Int8Hook(world))

    mbs, acc = cfg["micro_batch_size"], cfg["grad_accum_steps"]
    data = Data(cfg["data_dir"], mbs * acc * world, cfg["seed"], dev)
    log = open(os.path.join(args.out, "metrics.jsonl"), "a") if rank == 0 else None

    for s in range(start, stop):
        lr = lr_at(s, cfg, args.total_steps)
        for g in opt.param_groups:
            g["lr"] = lr
        gidx = data.global_indices(s)
        tot = torch.zeros((), device=dev)
        for k in range(acc):
            x, y = data.micro(gidx, k, rank, world, mbs)
            ctx = ddp.no_sync() if k < acc - 1 else contextlib.nullcontext()
            with ctx:
                loss = F.cross_entropy(ddp(x), y)
                (loss / acc).backward()
            tot += loss.detach()
        gn = torch.nn.utils.clip_grad_norm_(model.parameters(), cfg["grad_clip"])
        opt.step()
        opt.zero_grad(set_to_none=True)
        if s % cfg["log_interval"] == 0:
            dist.all_reduce(tot)
            if rank == 0:
                log.write(json.dumps({"step": s, "loss": tot.item() / (acc * world), "lr": lr, "grad_norm": gn.item()}) + "\n")
                log.flush()

    if rank == 0:
        torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "step": stop}, ckpt)
        torch.save({k: v.detach().cpu() for k, v in model.state_dict().items()}, os.path.join(args.out, "final.pt"))
    dist.barrier()
    dist.destroy_process_group()


if __name__ == "__main__":
    main()
