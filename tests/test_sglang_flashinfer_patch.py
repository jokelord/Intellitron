"""Verify SGLang's fast_prefill_plan compatibility with FlashInfer's FA2 planner.

SGLang 0.5.17 required the opt-in patch at
``patch/sglang-flashinfer-fast-prefill-uniform-q-len.patch`` because
``fast_prefill_plan`` omitted ``uniform_q_len``. SGLang 1.0.0+ natively passes
``uniform_q_len`` (and ``fixed_uniform_q_len``) to FlashInfer 0.7.4's planner.
"""

import ast
import importlib.util
import inspect
from pathlib import Path

import pytest
import torch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PATCH = PROJECT_ROOT / "patch/sglang-flashinfer-fast-prefill-uniform-q-len.patch"
RELATIVE_SOURCE = Path("sglang/srt/layers/attention/flashinfer_backend.py")


def _installed_source() -> Path:
    return Path(importlib.util.find_spec("sglang").origin).parent.parent / RELATIVE_SOURCE


def _has_precompiled_fa2_module(uri: str) -> bool:
    candidates = (uri, f"{uri}_kv_stride_equal")
    try:
        from flashinfer.jit import env as fi_env

        if hasattr(fi_env, "get_aot_artifacts"):
            return any(fi_env.get_aot_artifacts(name) for name in candidates)
    except Exception:
        pass
    try:
        from flashinfer_jit_cache import get_jit_cache_dir

        base = Path(get_jit_cache_dir())
        return any((base / name / f"{name}.so").exists() for name in candidates)
    except Exception:
        return False


def test_installed_fast_prefill_plan_natively_supports_uniform_q_len():
    assert PATCH.is_file()
    source = _installed_source().read_text(encoding="utf-8")
    function = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name == "fast_prefill_plan"
    )
    kwonly_names = {arg.arg for arg in function.args.kwonlyargs}
    assert "uniform_q_len" in kwonly_names
    body_source = ast.get_source_segment(source, function) or ""
    assert "uniform_q_len" in body_source
    assert "self._cached_module.plan(*args)" in body_source


def test_installed_fast_plan_matches_real_cuda_fa2_planner():
    if not torch.cuda.is_available():
        pytest.skip("Real CUDA planner preflight requires CUDA")
    from flashinfer import BatchPrefillWithPagedKVCacheWrapper
    from sglang.srt.layers.attention.flashinfer_backend import fast_prefill_plan

    uri = (
        "batch_prefill_with_kv_cache_dtype_q_bf16_dtype_kv_e4m3_dtype_o_bf16_"
        "dtype_idx_i32_head_dim_qk_256_head_dim_vo_256_posenc_0_use_swa_False_"
        "use_logits_cap_False_f16qk_False"
    )
    if not _has_precompiled_fa2_module(uri):
        pytest.skip("Matching AOT module absent; avoid an expensive JIT compile")

    assert "uniform_q_len" in inspect.signature(fast_prefill_plan).parameters
    qo_host = torch.tensor([0, 1], dtype=torch.int32)
    kv_host = torch.tensor([0, 1], dtype=torch.int32)
    kv_lens = torch.tensor([1], dtype=torch.int32)
    qo, kv = qo_host.cuda(), kv_host.cuda()
    indices = torch.tensor([0], dtype=torch.int32, device="cuda")
    last_page = torch.tensor([1], dtype=torch.int32, device="cuda")
    wrapper = BatchPrefillWithPagedKVCacheWrapper(
        torch.empty(16 * 1024 * 1024, dtype=torch.uint8, device="cuda"),
        use_cuda_graph=True,
        backend="fa2",
        qo_indptr_buf=torch.empty_like(qo),
        paged_kv_indptr_buf=torch.empty_like(kv),
        paged_kv_indices_buf=torch.empty_like(indices),
        paged_kv_last_page_len_buf=torch.empty_like(last_page),
    )
    args = (qo, kv, indices, last_page, 24, 4, 256, 1)
    kwargs = dict(q_data_type=torch.bfloat16, kv_data_type=torch.float8_e4m3fn)
    wrapper.plan(*args, **kwargs)
    upstream_plan = tuple(wrapper._plan_info)

    fast_kwargs = dict(
        **kwargs,
        qo_indptr_host=qo_host,
        kv_indptr_host=kv_host,
        kv_lens_host=kv_lens,
        max_q_len=1,
        max_kv_len=1,
    )
    fast_prefill_plan(wrapper, *args, **fast_kwargs)
    torch.cuda.synchronize()
    assert tuple(wrapper._plan_info) == upstream_plan
