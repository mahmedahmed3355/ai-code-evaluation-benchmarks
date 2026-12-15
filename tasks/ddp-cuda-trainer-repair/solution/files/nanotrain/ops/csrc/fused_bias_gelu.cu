// Fused bias-add + GELU (tanh approximation), forward and backward.
//
// Layout: x is viewed as a contiguous (rows, cols) matrix with cols == b.numel().
// Each thread owns VEC consecutive columns and walks kRowsPerBlock rows, so the
// bias is loaded once into registers and every warp access is coalesced. The
// backward pass writes per-row-block partial bias gradients in fp32; they are
// reduced on the host with a deterministic sum (no atomics).
#include <torch/extension.h>
#include <ATen/cuda/CUDAContext.h>
#include <c10/cuda/CUDAGuard.h>
#include <cuda_runtime.h>

#include <algorithm>
#include <cstdint>
#include <initializer_list>
#include <vector>

namespace {

constexpr float kAlpha = 0.7978845608028654f;  // sqrt(2 / pi)
constexpr float kBeta = 0.044715f;
constexpr int kThreads = 256;
constexpr int kRowsPerBlock = 16;
constexpr int64_t kMaxGridY = 65535;
constexpr int64_t kMaxBwdRowBlocks = 512;

__device__ __forceinline__ float gelu_tanh(float v) {
  const float u = kAlpha * (v + kBeta * v * v * v);
  return 0.5f * v * (1.f + tanhf(u));
}

__device__ __forceinline__ float gelu_tanh_grad(float v) {
  const float v2 = v * v;
  const float t = tanhf(kAlpha * (v + kBeta * v2 * v));
  return 0.5f * (1.f + t) + 0.5f * v * (1.f - t * t) * kAlpha * (1.f + 3.f * kBeta * v2);
}

template <typename scalar_t, int VEC>
struct alignas(sizeof(scalar_t) * VEC) Pack {
  scalar_t v[VEC];
};

template <typename scalar_t, int VEC>
__global__ void __launch_bounds__(kThreads)
fused_bias_gelu_fwd_kernel(const scalar_t* __restrict__ x, const scalar_t* __restrict__ b,
                           scalar_t* __restrict__ y, int64_t rows, int64_t cols) {
  using P = Pack<scalar_t, VEC>;
  const int64_t col = ((int64_t)blockIdx.x * blockDim.x + threadIdx.x) * VEC;
  if (col >= cols) return;

  float bias[VEC];
  const P bp = *reinterpret_cast<const P*>(b + col);
#pragma unroll
  for (int j = 0; j < VEC; ++j) bias[j] = static_cast<float>(bp.v[j]);

  for (int64_t row0 = (int64_t)blockIdx.y * kRowsPerBlock; row0 < rows;
       row0 += (int64_t)gridDim.y * kRowsPerBlock) {
    const int64_t row1 = row0 + kRowsPerBlock < rows ? row0 + kRowsPerBlock : rows;
#pragma unroll 4
    for (int64_t r = row0; r < row1; ++r) {
      const int64_t i = r * cols + col;
      const P xp = *reinterpret_cast<const P*>(x + i);
      P yp;
#pragma unroll
      for (int j = 0; j < VEC; ++j) {
        yp.v[j] = static_cast<scalar_t>(gelu_tanh(static_cast<float>(xp.v[j]) + bias[j]));
      }
      *reinterpret_cast<P*>(y + i) = yp;
    }
  }
}

template <typename scalar_t, int VEC>
__global__ void __launch_bounds__(kThreads)
fused_bias_gelu_bwd_kernel(const scalar_t* __restrict__ g, const scalar_t* __restrict__ x,
                           const scalar_t* __restrict__ b, scalar_t* __restrict__ gx,
                           float* __restrict__ gb_partial, int64_t rows, int64_t cols) {
  using P = Pack<scalar_t, VEC>;
  const int64_t col = ((int64_t)blockIdx.x * blockDim.x + threadIdx.x) * VEC;
  if (col >= cols) return;

  float bias[VEC];
  float acc[VEC];
  const P bp = *reinterpret_cast<const P*>(b + col);
#pragma unroll
  for (int j = 0; j < VEC; ++j) {
    bias[j] = static_cast<float>(bp.v[j]);
    acc[j] = 0.f;
  }

  for (int64_t row0 = (int64_t)blockIdx.y * kRowsPerBlock; row0 < rows;
       row0 += (int64_t)gridDim.y * kRowsPerBlock) {
    const int64_t row1 = row0 + kRowsPerBlock < rows ? row0 + kRowsPerBlock : rows;
#pragma unroll 4
    for (int64_t r = row0; r < row1; ++r) {
      const int64_t i = r * cols + col;
      const P gp = *reinterpret_cast<const P*>(g + i);
      const P xp = *reinterpret_cast<const P*>(x + i);
      P op;
#pragma unroll
      for (int j = 0; j < VEC; ++j) {
        const float gi = static_cast<float>(gp.v[j]) *
                         gelu_tanh_grad(static_cast<float>(xp.v[j]) + bias[j]);
        op.v[j] = static_cast<scalar_t>(gi);
        acc[j] += gi;
      }
      *reinterpret_cast<P*>(gx + i) = op;
    }
  }

  float* out = gb_partial + (int64_t)blockIdx.y * cols + col;
#pragma unroll
  for (int j = 0; j < VEC; ++j) out[j] = acc[j];
}

// 128-bit vector accesses when every pointer is 16-byte aligned and cols is a
// multiple of the vector width (then every row start is aligned too).
template <typename scalar_t>
int pick_vec(std::initializer_list<const torch::Tensor*> ts, int64_t cols) {
  constexpr int kVec = 16 / sizeof(scalar_t);
  if (cols % kVec != 0) return 1;
  for (const torch::Tensor* t : ts) {
    if (reinterpret_cast<std::uintptr_t>(t->data_ptr()) % 16 != 0) return 1;
  }
  return kVec;
}

void check_inputs(const torch::Tensor& x, const torch::Tensor& b) {
  TORCH_CHECK(x.is_cuda() && b.is_cuda(), "fused_bias_gelu: tensors must be on CUDA");
  TORCH_CHECK(x.is_contiguous() && b.is_contiguous(), "fused_bias_gelu: tensors must be contiguous");
  TORCH_CHECK(b.dim() == 1, "fused_bias_gelu: bias must be 1-D");
  TORCH_CHECK(x.dim() >= 1 && x.size(-1) == b.size(0), "fused_bias_gelu: last dim of x must equal bias size");
  TORCH_CHECK(x.scalar_type() == b.scalar_type(), "fused_bias_gelu: x and bias dtypes must match");
}

}  // namespace

torch::Tensor fused_bias_gelu_forward(torch::Tensor x, torch::Tensor b) {
  check_inputs(x, b);
  const c10::cuda::CUDAGuard guard(x.device());
  auto y = torch::empty_like(x, at::MemoryFormat::Contiguous);
  const int64_t cols = b.size(0);
  if (x.numel() == 0 || cols == 0) return y;
  const int64_t rows = x.numel() / cols;
  auto stream = at::cuda::getCurrentCUDAStream();

  AT_DISPATCH_FLOATING_TYPES_AND2(at::ScalarType::Half, at::ScalarType::BFloat16, x.scalar_type(),
                                  "fused_bias_gelu_forward", [&] {
    const int vec = pick_vec<scalar_t>({&x, &b, &y}, cols);
    const int64_t threads_x = (cols / vec + kThreads - 1) / kThreads;
    const dim3 grid(static_cast<unsigned>(threads_x),
                    static_cast<unsigned>(std::min<int64_t>((rows + kRowsPerBlock - 1) / kRowsPerBlock, kMaxGridY)));
    constexpr int kVec = 16 / sizeof(scalar_t);
    if (vec == kVec) {
      fused_bias_gelu_fwd_kernel<scalar_t, kVec><<<grid, kThreads, 0, stream>>>(
          x.data_ptr<scalar_t>(), b.data_ptr<scalar_t>(), y.data_ptr<scalar_t>(), rows, cols);
    } else {
      fused_bias_gelu_fwd_kernel<scalar_t, 1><<<grid, kThreads, 0, stream>>>(
          x.data_ptr<scalar_t>(), b.data_ptr<scalar_t>(), y.data_ptr<scalar_t>(), rows, cols);
    }
    C10_CUDA_KERNEL_LAUNCH_CHECK();
  });
  return y;
}

std::vector<torch::Tensor> fused_bias_gelu_backward(torch::Tensor g, torch::Tensor x, torch::Tensor b) {
  check_inputs(x, b);
  TORCH_CHECK(g.is_contiguous() && g.sizes() == x.sizes() && g.scalar_type() == x.scalar_type(),
              "fused_bias_gelu: grad must be contiguous with the shape and dtype of x");
  const c10::cuda::CUDAGuard guard(x.device());
  auto gx = torch::empty_like(x, at::MemoryFormat::Contiguous);
  const int64_t cols = b.size(0);
  if (x.numel() == 0 || cols == 0) {
    return {gx, torch::zeros({cols}, x.options().dtype(torch::kFloat32))};
  }
  const int64_t rows = x.numel() / cols;
  const int64_t row_blocks = std::min<int64_t>((rows + kRowsPerBlock - 1) / kRowsPerBlock, kMaxBwdRowBlocks);
  auto partial = torch::empty({row_blocks, cols}, x.options().dtype(torch::kFloat32));
  auto stream = at::cuda::getCurrentCUDAStream();

  AT_DISPATCH_FLOATING_TYPES_AND2(at::ScalarType::Half, at::ScalarType::BFloat16, x.scalar_type(),
                                  "fused_bias_gelu_backward", [&] {
    const int vec = pick_vec<scalar_t>({&g, &x, &b, &gx}, cols);
    const int64_t threads_x = (cols / vec + kThreads - 1) / kThreads;
    const dim3 grid(static_cast<unsigned>(threads_x), static_cast<unsigned>(row_blocks));
    constexpr int kVec = 16 / sizeof(scalar_t);
    if (vec == kVec) {
      fused_bias_gelu_bwd_kernel<scalar_t, kVec><<<grid, kThreads, 0, stream>>>(
          g.data_ptr<scalar_t>(), x.data_ptr<scalar_t>(), b.data_ptr<scalar_t>(),
          gx.data_ptr<scalar_t>(), partial.data_ptr<float>(), rows, cols);
    } else {
      fused_bias_gelu_bwd_kernel<scalar_t, 1><<<grid, kThreads, 0, stream>>>(
          g.data_ptr<scalar_t>(), x.data_ptr<scalar_t>(), b.data_ptr<scalar_t>(),
          gx.data_ptr<scalar_t>(), partial.data_ptr<float>(), rows, cols);
    }
    C10_CUDA_KERNEL_LAUNCH_CHECK();
  });
  return {gx, partial.sum(0)};
}

PYBIND11_MODULE(TORCH_EXTENSION_NAME, m) {
  m.def("forward", &fused_bias_gelu_forward, "fused bias + gelu(tanh) forward");
  m.def("backward", &fused_bias_gelu_backward, "fused bias + gelu(tanh) backward");
}
