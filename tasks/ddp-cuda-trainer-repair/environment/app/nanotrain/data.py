import numpy as np
import torch
from torch.utils.data import DataLoader, Dataset


class TokenDataset(Dataset):
    def __init__(self, path: str, seq_len: int):
        self.tokens = np.memmap(path, dtype=np.uint16, mode="r")
        self.seq_len = seq_len
        self.n = (len(self.tokens) - 1) // seq_len

    def __len__(self):
        return self.n

    def __getitem__(self, i):
        start = i * self.seq_len
        chunk = [int(t) for t in self.tokens[start : start + self.seq_len + 1]]
        x = torch.tensor(chunk[:-1], dtype=torch.long)
        y = torch.tensor(chunk[1:], dtype=torch.long)
        return x, y


def make_loader(dataset: TokenDataset, cfg: dict, rank: int, world_size: int) -> DataLoader:
    g = torch.Generator()
    g.manual_seed(cfg["seed"] + rank)
    return DataLoader(
        dataset,
        batch_size=cfg["micro_batch_size"],
        shuffle=True,
        generator=g,
        drop_last=True,
        num_workers=0,
    )
