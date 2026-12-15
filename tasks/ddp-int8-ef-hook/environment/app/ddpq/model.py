import torch
import torch.nn as nn
import torch.nn.functional as F


class Net(nn.Module):
    def __init__(self, cfg):
        super().__init__()
        self.fc1 = nn.Linear(cfg["d_in"], cfg["h1"])
        self.ln1 = nn.LayerNorm(cfg["h1"])
        self.fc2 = nn.Linear(cfg["h1"], cfg["h2"])
        self.ln2 = nn.LayerNorm(cfg["h2"])
        self.fc3 = nn.Linear(cfg["h2"], cfg["n_classes"])
        self.temperature = nn.Parameter(torch.tensor(1.0))

    def forward(self, x):
        h = F.gelu(self.ln1(self.fc1(x)))
        h = F.gelu(self.ln2(self.fc2(h)))
        return self.fc3(h) * self.temperature
