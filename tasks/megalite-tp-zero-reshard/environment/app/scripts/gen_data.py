"""Generate a deterministic synthetic token stream with learnable structure.

Tokens follow a sparse first-order Markov chain, so a model can push the loss
well below log(vocab). Many independent chains are generated in parallel and
concatenated, which keeps generation fast.
"""
import argparse

import numpy as np


def generate(n_tokens: int, vocab: int, seed: int, branching: int = 6, n_chains: int = 4096) -> np.ndarray:
    rng = np.random.default_rng(seed)
    succ = rng.integers(0, vocab, size=(vocab, branching))
    probs = rng.dirichlet(np.full(branching, 0.5), size=vocab)
    cdf = np.cumsum(probs, axis=1)
    length = -(-n_tokens // n_chains)
    out = np.empty((n_chains, length), dtype=np.uint16)
    cur = rng.integers(0, vocab, size=n_chains)
    for t in range(length):
        out[:, t] = cur
        u = rng.random(n_chains)[:, None]
        choice = np.minimum((u > cdf[cur]).sum(axis=1), branching - 1)
        cur = succ[cur, choice]
        cur = np.where(rng.random(n_chains) < 0.02, rng.integers(0, vocab, size=n_chains), cur)
    return out.reshape(-1)[:n_tokens]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--tokens", type=int, default=8_000_000)
    ap.add_argument("--vocab", type=int, default=8192)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    generate(a.tokens, a.vocab, a.seed).tofile(a.out)


if __name__ == "__main__":
    main()
