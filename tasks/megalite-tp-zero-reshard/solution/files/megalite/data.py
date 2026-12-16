import numpy as np
import torch


class Batches:
    """Global-batch sampler over a flat uint16 token file."""

    def __init__(self, path, seq_len, global_batch, seed):
        arr = np.fromfile(path, dtype=np.uint16)
        self.tokens = torch.from_numpy(arr.astype(np.int64))
        self.S = seq_len
        self.n = (arr.size - 1) // seq_len
        self.G = global_batch
        self.seed = seed
        self.E = self.n // global_batch
        assert self.E > 0, "not enough samples for one global batch"
        self._epoch, self._perm = None, None
        self._offs = torch.arange(seq_len + 1)

    def global_indices(self, step):
        epoch, b = divmod(step, self.E)
        if epoch != self._epoch:
            self._perm = torch.randperm(self.n, generator=torch.Generator().manual_seed(self.seed + epoch))
            self._epoch = epoch
        return self._perm[b * self.G : (b + 1) * self.G]

    def fetch(self, idx):
        chunk = self.tokens[idx[:, None] * self.S + self._offs]
        return chunk[:, :-1], chunk[:, 1:]
