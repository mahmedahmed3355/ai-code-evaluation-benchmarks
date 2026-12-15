"""Single-process trainer. Distributed (TP / DP / ZeRO-1) support is still TODO."""
import argparse
import json
import math
import os

import torch
import torch.distributed as dist
import torch.nn.functional as F

from .data import Batches
from .model import GPT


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
        return cfg["lr"] * step / w
    p = (step - w) / max(1, total - w)
    return cfg["min_lr"] + 0.5 * (cfg["lr"] - cfg["min_lr"]) * (1 + math.cos(math.pi * p))


def main():
    args = parse_args()
    cfg = load_config(args.config, args.set)
    dist.init_process_group("gloo")
    if dist.get_world_size() != 1 or args.tp != 1:
        raise NotImplementedError("distributed training is not implemented yet")
    os.makedirs(args.out, exist_ok=True)
    stop = args.max_steps if args.max_steps is not None else args.total_steps

    torch.manual_seed(cfg["seed"])
    model = GPT(cfg)
    if args.init_from:
        model.load_state_dict(torch.load(args.init_from, weights_only=True))
    opt = torch.optim.AdamW(model.parameters(), lr=cfg["lr"], betas=(cfg["beta1"], cfg["beta2"]),
                            eps=1e-8, weight_decay=cfg["weight_decay"], foreach=False)

    start = 0
    ckpt = os.path.join(args.out, "ckpt.pt")
    if args.resume:
        st = torch.load(ckpt, weights_only=False)
        model.load_state_dict(st["model"])
        opt.load_state_dict(st["opt"])
        start = st["step"]

    mbs, acc = cfg["micro_batch_size"], cfg["grad_accum_steps"]
    data = Batches(cfg["data_path"], cfg["seq_len"], mbs * acc, cfg["seed"])
    V = cfg["vocab_size"]
    log = open(os.path.join(args.out, "metrics.jsonl"), "a")

    for s in range(start, stop):
        lr = lr_at(s, cfg, args.total_steps)
        for g in opt.param_groups:
            g["lr"] = lr
        gidx = data.global_indices(s)
        tot = 0.0
        for k in range(acc):
            x, y = data.fetch(gidx[k * mbs : (k + 1) * mbs])
            loss = F.cross_entropy(model(x).reshape(-1, V), y.reshape(-1))
            (loss / acc).backward()
            tot += loss.item()
        torch.nn.utils.clip_grad_norm_(model.parameters(), cfg["grad_clip"])
        gn = torch.sqrt(sum(p.grad.pow(2).sum() for p in model.parameters())).item()
        opt.step()
        opt.zero_grad(set_to_none=True)
        if s % cfg["log_interval"] == 0:
            log.write(json.dumps({"step": s, "loss": tot / acc, "lr": lr, "grad_norm": gn}) + "\n")
            log.flush()

    torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "step": stop}, ckpt)
    torch.save(model.state_dict(), os.path.join(args.out, "final.pt"))
    dist.destroy_process_group()


if __name__ == "__main__":
    main()
