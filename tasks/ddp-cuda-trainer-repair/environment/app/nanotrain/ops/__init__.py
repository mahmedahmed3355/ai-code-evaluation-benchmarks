import os

import torch
from torch.utils.cpp_extension import load

_here = os.path.dirname(os.path.abspath(__file__))

_C = load(
    name="nanotrain_fused_bias_gelu",
    sources=[os.path.join(_here, "csrc", "fused_bias_gelu.cu")],
    extra_cuda_cflags=["-O3"],
    verbose=False,
)


class _FusedBiasGelu(torch.autograd.Function):
    @staticmethod
    def forward(ctx, x, b):
        ctx.save_for_backward(x, b)
        return _C.forward(x, b)

    @staticmethod
    def backward(ctx, g):
        x, b = ctx.saved_tensors
        gx, gb = _C.backward(g, x, b)
        return gx, gb.to(b.dtype)


def fused_bias_gelu(x: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    """gelu_tanh(x + b), fused."""
    return _FusedBiasGelu.apply(x, b.to(x.dtype))
