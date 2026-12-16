import os

import torch
from torch.utils.cpp_extension import load

_here = os.path.dirname(os.path.abspath(__file__))

# No --use_fast_math: it swaps tanhf for a low-precision approximation.
_C = load(
    name="nanotrain_fused_bias_gelu_v2",
    sources=[os.path.join(_here, "csrc", "fused_bias_gelu.cu")],
    extra_cuda_cflags=["-O3", "-lineinfo"],
    verbose=False,
)


class _FusedBiasGelu(torch.autograd.Function):
    @staticmethod
    def forward(ctx, x, b):
        if b.dim() != 1 or x.shape[-1] != b.shape[0]:
            raise ValueError(f"fused_bias_gelu: x{tuple(x.shape)} incompatible with b{tuple(b.shape)}")
        xc = x.contiguous()
        bc = b.to(dtype=x.dtype).contiguous()
        y = _C.forward(xc, bc)
        ctx.save_for_backward(xc, bc)
        ctx.b_dtype = b.dtype
        return y

    @staticmethod
    def backward(ctx, g):
        xc, bc = ctx.saved_tensors
        gx, gb = _C.backward(g.contiguous(), xc, bc)
        gx = gx if ctx.needs_input_grad[0] else None
        gb = gb.to(ctx.b_dtype) if ctx.needs_input_grad[1] else None
        return gx, gb


def fused_bias_gelu(x: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    """gelu_tanh(x + b) with fp32 internal math. See SPEC.md section 8."""
    return _FusedBiasGelu.apply(x, b)
