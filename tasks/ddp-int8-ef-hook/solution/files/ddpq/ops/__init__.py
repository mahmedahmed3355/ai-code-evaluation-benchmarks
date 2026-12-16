import os

import numpy as np
import torch
from torch.utils.cpp_extension import load

_here = os.path.dirname(os.path.abspath(__file__))
# Default nvcc flags keep IEEE division (-prec-div=true) and denormals; the
# kernels use explicit _rn intrinsics so FMA contraction cannot change results.
_C = load(name="ddpq_ops_v2", sources=[os.path.join(_here, "csrc", "ddpq_ops.cu")],
          extra_cuda_cflags=["-O3"], verbose=False)

BLOCK = 256
_tables = {}


def _block_table(seg_starts, seg_lens, n, device):
    starts = tuple(int(v) for v in seg_starts)
    lens = tuple(int(v) for v in seg_lens)
    key = (starts, lens, n, str(device))
    hit = _tables.get(key)
    if hit is not None:
        return hit
    if len(starts) != len(lens):
        raise ValueError("seg_starts and seg_lens differ in length")
    bs, bl = [], []
    for st, ln in zip(starts, lens):
        if ln < 0 or st < 0 or st + ln > n:
            raise ValueError(f"segment [{st}, {st + ln}) outside [0, {n})")
        if ln == 0:
            continue
        offs = np.arange(0, ln, BLOCK, dtype=np.int64)
        bs.append(st + offs)
        bl.append(np.minimum(BLOCK, ln - offs).astype(np.int32))
    bstart = torch.from_numpy(np.concatenate(bs) if bs else np.zeros(0, np.int64)).to(device)
    blen = torch.from_numpy(np.concatenate(bl) if bl else np.zeros(0, np.int32)).to(device)
    _tables[key] = (bstart, blen)
    return bstart, blen


def quantize_ef(g, e, seg_starts, seg_lens):
    """SPEC.md section 6. Updates e in place; returns (q int8 (n,), scales fp32 (nb,))."""
    bstart, blen = _block_table(seg_starts, seg_lens, g.numel(), g.device)
    return tuple(_C.quantize_ef(g, e, bstart, blen))


def dequant_mean(q_all, s_all, seg_starts, seg_lens):
    """SPEC.md section 6. Returns fp32 (n,)."""
    bstart, blen = _block_table(seg_starts, seg_lens, q_all.shape[1], q_all.device)
    return _C.dequant_mean(q_all, s_all, bstart, blen)
