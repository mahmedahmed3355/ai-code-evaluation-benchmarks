// Fused bias-add + GELU (tanh approximation).
#include <torch/extension.h>
#include <ATen/cuda/CUDAContext.h>
#include <cuda_runtime.h>

#include <vector>

namespace {

constexpr float kAlpha = 0.7978845608028654f;  // sqrt(2 / pi)
constexpr float kBeta = 0.044715f;

template <typename scalar_t>
__global__ void fused_bias_gelu_fwd_kernel(const scalar_t* x, const scalar_t* b, scalar_t* y,
                                           int n, int cols) {
  for (int i = blockIdx.x * blockDim.x + threadIdx.x; i < n; i += blockDim.x * gridDim.x) {
    float v = static_cast<float>(x[i]) + static_cast<float>(b[i % cols]);
    float inner = kAlpha * (v + kBeta * v * v * v);
    y[i] = static_cast<scalar_t>(0.5f * v * (1.f + tanhf(inner)));
  }
}

template <typename scalar_t>
__global__ void fused_bias_gelu_bwd_kernel(const scalar_t* g, const scalar_t* x, const scalar_t* b,
                                           scalar_t* gx, float* gb, int n, int cols) {
  for (int i = blockIdx.x * blockDim.x + threadIdx.x; i < n; i += blockDim.x * gridDim.x) {
    float v = static_cast<float>(x[i]) + static_cast<float>(b[i % cols]);
    float cdf = 0.5f * (1.f + erff(v * 0.7071067811865476f));
    float pdf = 0.3989422804014327f * expf(-0.5f * v * v);
    float gi = static_cast<float>(g[i]) * (cdf + v * pdf);
    gx[i] = static_cast<scalar_t>(gi);
    atomicAdd(&gb[i % cols], gi);
  }
}

}  // namespace

torch::Tensor fused_bias_gelu_forward(torch::Tensor x, torch::Tensor b) {
  auto y = torch::empty_like(x);
  int n = x.numel();
  int cols = b.size(0);
  AT_DISPATCH_FLOATING_TYPES_AND2(at::ScalarType::Half, at::ScalarType::BFloat16, x.scalar_type(),
                                  "fused_bias_gelu_forward", [&] {
    fused_bias_gelu_fwd_kernel<scalar_t><<<1, 32, 0, at::cuda::getCurrentCUDAStream()>>>(
        x.data_ptr<scalar_t>(), b.data_ptr<scalar_t>(), y.data_ptr<scalar_t>(), n, cols);
  });
  return y;
}

std::vector<torch::Tensor> fused_bias_gelu_backward(torch::Tensor g, torch::Tensor x, torch::Tensor b) {
  auto gx = torch::empty_like(x);
  int n = x.numel();
  int cols = b.size(0);
  auto gb = torch::zeros({cols}, x.options().dtype(torch::kFloat32));
  AT_DISPATCH_FLOATING_TYPES_AND2(at::ScalarType::Half, at::ScalarType::BFloat16, x.scalar_type(),
                                  "fused_bias_gelu_backward", [&] {
    fused_bias_gelu_bwd_kernel<scalar_t><<<1, 32, 0, at::cuda::getCurrentCUDAStream()>>>(
        g.data_ptr<scalar_t>(), x.data_ptr<scalar_t>(), b.data_ptr<scalar_t>(),
        gx.data_ptr<scalar_t>(), gb.data_ptr<float>(), n, cols);
  });
  return {gx, gb};
}

PYBIND11_MODULE(TORCH_EXTENSION_NAME, m) {
  m.def("forward", &fused_bias_gelu_forward, "fused bias + gelu(tanh) forward");
  m.def("backward", &fused_bias_gelu_backward, "fused bias + gelu(tanh) backward");
}
