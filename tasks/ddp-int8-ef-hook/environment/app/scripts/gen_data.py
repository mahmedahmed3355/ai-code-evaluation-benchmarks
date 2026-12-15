"""Synthetic classification data labelled by a random teacher MLP."""
import argparse
import os

import numpy as np


def generate(n, d_in, n_classes, seed):
    rng = np.random.default_rng(seed)
    x = rng.standard_normal((n, d_in), dtype=np.float32)
    w1 = rng.standard_normal((d_in, 64)).astype(np.float32) / np.sqrt(d_in)
    w2 = rng.standard_normal((64, n_classes)).astype(np.float32) / 8.0
    logits = np.tanh(x @ w1) @ w2 + 0.3 * rng.standard_normal((n, n_classes)).astype(np.float32)
    return x, logits.argmax(1).astype(np.int64)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--n", type=int, default=16384)
    ap.add_argument("--d-in", type=int, default=1000)
    ap.add_argument("--classes", type=int, default=10)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    x, y = generate(a.n, a.d_in, a.classes, a.seed)
    np.save(os.path.join(a.out, "X.npy"), x)
    np.save(os.path.join(a.out, "y.npy"), y)
