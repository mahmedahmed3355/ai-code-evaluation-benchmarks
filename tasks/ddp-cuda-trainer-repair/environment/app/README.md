# nanotrain

Small GPT pre-training code used for research ablations. Runs with `torchrun`
on one or more GPUs.

```
torchrun --standalone --nproc_per_node=2 -m nanotrain.train \
    --config configs/small.json --out runs/dev --total-steps 200
```

`SPEC.md` describes what a run is supposed to compute.

## Known issues (from the team tracker)

- 2-GPU runs give different loss curves from 1-GPU runs with the same global batch.
- Runs resumed from a checkpoint don't continue the curve of the original run.
- Training is much slower than our other PyTorch codebases on the same hardware.
- `--init-from` sometimes fails to load weights exported by the eval team.
