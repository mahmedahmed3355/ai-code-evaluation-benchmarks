# megalite

Research sandbox for 2-D parallel training (Megatron-style tensor parallel inside
DP groups, ZeRO-1 optimizer sharding). CPU + gloo, so it runs anywhere.

Status: only the single-process path exists (`megalite/train.py`). It was
written quickly, before `SPEC.md` was finalized.

```
torchrun --standalone --nproc_per_node=1 -m megalite.train \
    --config configs/tiny.json --out runs/dev --total-steps 50
```

Target usage:

```
torchrun --standalone --nproc_per_node=4 -m megalite.train \
    --config configs/tiny.json --out runs/tp2dp2 --total-steps 50 --tp 2
```
