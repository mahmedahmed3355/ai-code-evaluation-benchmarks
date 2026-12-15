import argparse
import json
import math
import os

import torch
import torch.distributed as dist
import torch.nn.functional as F
from torch.nn.parallel import DistributedDataParallel as DDP

from .checkpoint import load_checkpoint, save_checkpoint
from .data import TokenDataset, make_loader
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
    if step < cfg["warmup_steps"]:
        return cfg["lr"] * step / cfg["warmup_steps"]
    p = (step - cfg["warmup_steps"]) / max(1, total_steps - cfg["warmup_steps"])
    return cfg["min_lr"] + 0.5 * (cfg["lr"] - cfg["min_lr"]) * (1 + math.cos(math.pi * p))


def main():
    args = parse_args()
    cfg = load_config(args.config, args.set)
    max_steps = args.max_steps or args.total_steps

    dist.init_process_group("nccl")
    rank = dist.get_rank()
    world = dist.get_world_size()
    local_rank = int(os.environ["LOCAL_RANK"])
    torch.cuda.set_device(local_rank)
    device = torch.device("cuda", local_rank)
    os.makedirs(args.out, exist_ok=True)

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
        model.load_state_dict(torch.load(args.init_from, map_location=device))
    model = DDP(model, device_ids=[local_rank], find_unused_parameters=True)

    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=cfg["lr"],
        betas=(cfg["beta1"], cfg["beta2"]),
        weight_decay=cfg["weight_decay"],
    )

    start_step = 0
    if args.resume:
        start_step = load_checkpoint(args.out, model, optimizer)

    dataset = TokenDataset(cfg["data_path"], cfg["seq_len"])
    loader = make_loader(dataset, cfg, rank, world)
    it = iter(loader)

    metrics_path = os.path.join(args.out, "metrics.jsonl")
    accum = cfg["grad_accum_steps"]
    V = cfg["vocab_size"]

    model.train()
    step = start_step
    for step in range(start_step, max_steps):
        lr = get_lr(step, cfg, args.total_steps)
        for g in optimizer.param_groups:
            g["lr"] = lr
        optimizer.zero_grad()
        total_loss = 0.0
        for _ in range(accum):
            try:
                x, y = next(it)
            except StopIteration:
                it = iter(loader)
                x, y = next(it)
            x = x.to(device)
            y = y.to(device)
            with torch.autocast("cuda", dtype=torch.float16):
                logits = model(x)
                loss = F.cross_entropy(logits.view(-1, V), y.view(-1))
            loss.backward()
            torch.cuda.synchronize()
            total_loss += loss.item()
            torch.nn.utils.clip_grad_norm_(model.parameters(), cfg["grad_clip"])
        optimizer.step()

        if rank == 0 and step % cfg["log_interval"] == 0:
            with open(metrics_path, "a") as f:
                f.write(json.dumps({"step": step, "loss": total_loss / accum, "lr": lr}) + "\n")

    save_checkpoint(args.out, model, optimizer, step + 1)
    if rank == 0:
        torch.save(model.state_dict(), os.path.join(args.out, "final.pt"))
    dist.destroy_process_group()


if __name__ == "__main__":
    main()
