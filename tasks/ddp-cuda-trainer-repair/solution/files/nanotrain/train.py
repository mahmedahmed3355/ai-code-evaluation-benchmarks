import argparse
import contextlib
import json
import math
import os

import torch
import torch.distributed as dist
import torch.nn.functional as F
from torch.nn.parallel import DistributedDataParallel as DDP

from .checkpoint import load_checkpoint, save_checkpoint
from .data import GlobalBatchSampler, GPUTokenData, rank_micro_indices
from .model import GPT, GPTConfig


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--total-steps", type=int, required=True)
    ap.add_argument("--max-steps", type=int, default=None)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--init-from", default=None)
    ap.add_argument("--set", action="append", default=[])
    return ap.parse_args()


def load_config(path, overrides):
    with open(path) as f:
        cfg = json.load(f)
    for kv in overrides:
        k, v = kv.split("=", 1)
        try:
            cfg[k] = json.loads(v)
        except json.JSONDecodeError:
            cfg[k] = v
    return cfg


def get_lr(step, cfg, total_steps):
    w = cfg["warmup_steps"]
    if step < w:
        return cfg["lr"] * (step + 1) / w
    p = (step - w) / max(1, total_steps - w)
    return cfg["min_lr"] + 0.5 * (cfg["lr"] - cfg["min_lr"]) * (1 + math.cos(math.pi * p))


def build_optimizer(model, cfg):
    decay, no_decay = [], []
    for p in model.parameters():
        if p.requires_grad:
            (decay if p.dim() >= 2 else no_decay).append(p)
    groups = [
        {"params": decay, "weight_decay": cfg["weight_decay"]},
        {"params": no_decay, "weight_decay": 0.0},
    ]
    return torch.optim.AdamW(groups, lr=cfg["lr"], betas=(cfg["beta1"], cfg["beta2"]), eps=1e-8, fused=True)


def main():
    args = parse_args()
    cfg = load_config(args.config, args.set)
    max_steps = args.max_steps if args.max_steps is not None else args.total_steps

    dist.init_process_group("nccl")
    rank = dist.get_rank()
    world = dist.get_world_size()
    local_rank = int(os.environ["LOCAL_RANK"])
    torch.cuda.set_device(local_rank)
    device = torch.device("cuda", local_rank)
    if rank == 0:
        os.makedirs(args.out, exist_ok=True)
    dist.barrier()

    torch.manual_seed(cfg["seed"])
    model = GPT(
        GPTConfig(
            vocab_size=cfg["vocab_size"],
            seq_len=cfg["seq_len"],
            n_layer=cfg["n_layer"],
            n_head=cfg["n_head"],
            d_model=cfg["d_model"],
            dropout=cfg["dropout"],
        )
    ).to(device)
    if args.init_from:
        model.load_state_dict(torch.load(args.init_from, map_location=device, weights_only=True))
    torch.manual_seed(cfg["seed"] + 1 + rank)

    optimizer = build_optimizer(model, cfg)
    start_step = 0
    if args.resume:
        start_step = load_checkpoint(args.out, model, optimizer)

    ddp = DDP(model, device_ids=[local_rank], gradient_as_bucket_view=True)

    mbs = cfg["micro_batch_size"]
    accum = cfg["grad_accum_steps"]
    data = GPUTokenData(cfg["data_path"], cfg["seq_len"], device)
    sampler = GlobalBatchSampler(data.num_samples, mbs * accum * world, cfg["seed"], device)
    V = cfg["vocab_size"]
    metrics_path = os.path.join(args.out, "metrics.jsonl")
    log_interval = cfg["log_interval"]

    ddp.train()
    next_step = start_step
    for step in range(start_step, max_steps):
        lr = get_lr(step, cfg, args.total_steps)
        for g in optimizer.param_groups:
            g["lr"] = lr

        global_idx = sampler.global_indices(step)
        loss_sum = torch.zeros((), device=device)
        for k in range(accum):
            x, y = data.batch(rank_micro_indices(global_idx, k, rank, world, mbs))
            sync_ctx = ddp.no_sync() if k < accum - 1 else contextlib.nullcontext()
            with sync_ctx:
                with torch.autocast("cuda", dtype=torch.bfloat16):
                    logits = ddp(x)
                    loss = F.cross_entropy(logits.view(-1, V), y.view(-1))
                (loss / accum).backward()
            loss_sum += loss.detach()

        torch.nn.utils.clip_grad_norm_(ddp.parameters(), cfg["grad_clip"], foreach=True)
        optimizer.step()
        optimizer.zero_grad(set_to_none=True)

        if step % log_interval == 0:
            dist.all_reduce(loss_sum, op=dist.ReduceOp.SUM)
            if rank == 0:
                loss_val = loss_sum.item() / (accum * world)
                with open(metrics_path, "a") as f:
                    f.write(json.dumps({"step": step, "loss": loss_val, "lr": lr}) + "\n")
        next_step = step + 1

    save_checkpoint(args.out, model, optimizer, next_step)
    if rank == 0:
        final = {k: v.detach().float().cpu() for k, v in model.state_dict().items()}
        torch.save(final, os.path.join(args.out, "final.pt"))
    dist.barrier()
    dist.destroy_process_group()


if __name__ == "__main__":
    main()
