"""Step-indexed data pipeline (SPEC.md section 3).

The token stream is small, so each rank keeps it on its GPU and builds batches
with a single gather. Batch contents depend only on (step, micro-step, rank),
which is what makes resume exact without saving any loader state.
"""
import numpy as np
import torch


class GlobalBatchSampler:
    def __init__(self, num_samples: int, global_batch: int, seed: int, device: torch.device):
        self.num_samples = num_samples
        self.global_batch = global_batch
        self.seed = seed
        self.device = device
        self.steps_per_epoch = num_samples // global_batch
        if self.steps_per_epoch == 0:
            raise ValueError(f"dataset has {num_samples} samples, fewer than one global batch ({global_batch})")
        self._epoch = None
        self._perm = None

    def global_indices(self, step: int) -> torch.Tensor:
        epoch, b = divmod(step, self.steps_per_epoch)
        if epoch != self._epoch:
            g = torch.Generator().manual_seed(self.seed + epoch)
            self._perm = torch.randperm(self.num_samples, generator=g).to(self.device)
            self._epoch = epoch
        return self._perm[b * self.global_batch : (b + 1) * self.global_batch]


class GPUTokenData:
    def __init__(self, path: str, seq_len: int, device: torch.device):
        arr = np.fromfile(path, dtype=np.uint16)
        self.seq_len = seq_len
        self.num_samples = (arr.size - 1) // seq_len
        self.tokens = torch.from_numpy(arr.astype(np.int64)).to(device)
        self.offsets = torch.arange(seq_len + 1, device=device)

    def batch(self, idx: torch.Tensor):
        chunk = self.tokens[idx[:, None] * self.seq_len + self.offsets]
        return chunk[:, :-1].contiguous(), chunk[:, 1:].contiguous()


def rank_micro_indices(global_idx: torch.Tensor, k: int, rank: int, world: int, mbs: int) -> torch.Tensor:
    start = (k * world + rank) * mbs
    return global_idx[start : start + mbs]
