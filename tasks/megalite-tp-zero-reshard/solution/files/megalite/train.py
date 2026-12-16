"""2-D parallel (TP x DP, ZeRO-1) trainer. See SPEC.md."""
import argparse
import json
import math
import os

import torch
import torch.distributed as dist

from .data import Batches
from .model import TPGPT, canonical_init
from .parallel import checkpoint, mpu
from .parallel.zero import ZeroAdamW


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--total-steps", type=int, required=True)
    ap.add_argument("--max-steps", type=int, default=None)
    ap.add_argument("--tp", type=int, default=1)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--init-from", default=None)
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


def lr_at(step, cfg, total):
    w = cfg["warmup_steps"]
    if step < w:
        return cfg["lr"] * (step + 1) / w
    p = (step - w) / max(1, total - w)
    return cfg["min_lr"] + 0.5 * (cfg["lr"] - cfg["min_lr"]) * (1 + math.cos(math.pi * p))


def main():
    args = parse_args()
    cfg = load_config(args.config, args.set)
    dist.init_process_group("gloo")
    mpu.init(args.tp)
    rank = dist.get_rank()
    tp, dp, d_rank = mpu.tp_size(), mpu.dp_size(), mpu.dp_rank()
    if rank == 0:
        os.makedirs(args.out, exist_ok=True)
    dist.barrier()
    stop = args.max_steps if args.max_steps is not None else args.total_steps

    model = TPGPT(cfg)
    if args.init_from:
        model.load_canonical(torch.load(args.init_from, weights_only=True))
    else:
        torch.manual_seed(cfg["seed"])
        model.load_canonical(canonical_init(cfg))
    opt = ZeroAdamW(list(model.named_parameters()), cfg)

    mbs, acc = cfg["micro_batch_size"], cfg["grad_accum_steps"]
    G = mbs * acc * dp
    start = checkpoint.load(args.out, model, opt, G, cfg["vocab_size"]) if args.resume else 0

    data = Batches(cfg["data_path"], cfg["seq_len"], G, cfg["seed"])
    log = open(os.path.join(args.out, "metrics.jsonl"), "a") if rank == 0 else None

    next_step = start
    for s in range(start, stop):
        lr = lr_at(s, cfg, args.total_steps)
        gidx = data.global_indices(s)
        loss_sum = torch.zeros(())
        for k in range(acc):
            lo = (k * dp + d_rank) * mbs
            x, y = data.fetch(gidx[lo : lo + mbs])
            loss = model(x, y)
            (loss / acc).backward()
            loss_sum += loss.detach()
        opt.sync_grads()
        gn = opt.grad_norm()
        coef = cfg["grad_clip"] / (gn + 1e-6) if gn > cfg["grad_clip"] else 1.0
        opt.step(lr, s, coef)
        opt.zero_grad()

        if s % cfg["log_interval"] == 0:
            if dp > 1:
                dist.all_reduce(loss_sum, group=mpu.dp_group())
            if rank == 0:
                log.write(json.dumps({"step": s, "loss": loss_sum.item() / (acc * dp), "lr": lr, "grad_norm": gn}) + "\n")
                log.flush()
        next_step = s + 1

    checkpoint.save(args.out, model, opt, next_step, G)
    final = checkpoint.canonical_model(model)
    if rank == 0:
        torch.save(final, os.path.join(args.out, "final.pt"))
    del final
    dist.barrier()
    dist.destroy_process_group()


if __name__ == "__main__":
    main()
