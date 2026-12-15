import os

from torch.utils.cpp_extension import load

_here = os.path.dirname(os.path.abspath(__file__))
_C = load(name="ddpq_ops", sources=[os.path.join(_here, "csrc", "ddpq_ops.cu")], extra_cuda_cflags=["-O3"], verbose=False)


def quantize_ef(g, e, seg_starts, seg_lens):
    """See SPEC.md section 6."""
    return _C.quantize_ef(g, e, list(seg_starts), list(seg_lens))


def dequant_mean(q_all, s_all, seg_starts, seg_lens):
    """See SPEC.md section 6."""
    return _C.dequant_mean(q_all, s_all, list(seg_starts), list(seg_lens))
