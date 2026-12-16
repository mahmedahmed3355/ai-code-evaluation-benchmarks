import os

import numpy as np
import torch


class Data:
    def __init__(self, data_dir, global_batch, seed, device):
        self.x = torch.from_numpy(np.load(os.path.join(data_dir, "X.npy"))).to(device)
        self.y = torch.from_numpy(np.load(os.path.join(data_dir, "y.npy"))).to(device)
        self.N = self.x.shape[0]
        self.G, self.seed = global_batch, seed
        self.E = self.N // global_batch
        assert self.E > 0
        self._epoch, self._perm = None, None

    def global_indices(self, step):
        epoch, b = divmod(step, self.E)
        if epoch != self._epoch:
            g = torch.Generator().manual_seed(self.seed + epoch)
            self._perm = torch.randperm(self.N, generator=g).to(self.x.device)
            self._epoch = epoch
        return self._perm[b * self.G : (b + 1) * self.G]

    def micro(self, gidx, k, rank, world, mbs):
        idx = gidx[(k * world + rank) * mbs : (k * world + rank + 1) * mbs]
        return self.x[idx], self.y[idx]
