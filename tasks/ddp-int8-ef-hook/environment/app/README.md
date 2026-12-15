# ddpq

Gradient compression experiments for DDP. The goal is to cut gradient traffic about 4x
with int8 + error feedback and match the math in `SPEC.md` exactly, so ablations are reproducible.

Status:
- `--compress none` works.
- `--compress int8ef` uses a pure-PyTorch prototype (`ddpq/hook.py`). Training with it diverges from
  what the spec predicts, and it is slow.
- The CUDA extension in `ddpq/ops/` is only a stub.

```
torchrun --standalone --nproc_per_node=2 -m ddpq.train --config configs/base.json \
    --out runs/dev --total-steps 50 --compress int8ef
```
