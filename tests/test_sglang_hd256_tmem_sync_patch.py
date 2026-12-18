"""Tests for the opt-in SGLang hd=256 2-CTA TMEM cluster-sync runtime patch."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from backend.config import ConfigLoader

PROJECT_ROOT = Path(__file__).resolve().parents[1]
HOOK_DIR = PROJECT_ROOT / "patch" / "sglang_diag_hook"
PATCH_MOD_PATH = HOOK_DIR / "hd256_2cta_tmem_sync_patch.py"


def _load_patch_module():
    spec = importlib.util.spec_from_file_location(
        "test_hd256_2cta_tmem_sync_patch", str(PATCH_MOD_PATH)
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _launch_sglang_with_env_recorder(
    tmp_path: Path,
    sglang: dict,
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    scripts = tmp_path / "scripts"
    scripts.mkdir(exist_ok=True)
    for name in (
        "1_A_start_sglang.sh",
        "_workspace_paths.sh",
        "_security_preflight.sh",
        "security_admin.py",
    ):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)

    hook_dst = tmp_path / "patch" / "sglang_diag_hook"
    hook_dst.mkdir(parents=True, exist_ok=True)
    for name in ("sitecustomize.py", "hd256_2cta_tmem_sync_patch.py"):
        shutil.copy2(HOOK_DIR / name, hook_dst / name)

    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "config-overall.yaml").write_text("infer: config/test-config-infer.yaml\n")
    (config / "test-config-infer.yaml").write_text(
        yaml.safe_dump(
            {
                "model": {"model_path": "/fake/model"},
                "sglang": {"host": "127.0.0.1", "port": 39003, **sglang},
            }
        )
    )

    activate = tmp_path / ".sglang" / "bin" / "activate"
    activate.parent.mkdir(parents=True, exist_ok=True)
    activate.write_text(":\n")
    python = activate.parent / "python"
    python.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    python.chmod(0o755)

    fake_package = tmp_path / "sglang"
    fake_package.mkdir(exist_ok=True)
    (fake_package / "__init__.py").write_text("")
    (fake_package / "launch_server.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "Path(os.environ['SGLANG_TEST_OUT']).write_text(json.dumps({\n"
        "    'pythonpath': [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p],\n"
        "    'env': {\n"
        "        k: os.environ.get(k) for k in (\n"
        "            'LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX',\n"
        "            'LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS',\n"
        "        )\n"
        "    },\n"
        "}))\n"
    )

    out_file = tmp_path / "out.json"
    env = dict(os.environ)
    env.update(
        PATH=f"{Path(sys.executable).parent}:{env.get('PATH', '')}",
        PYTHONPATH=os.pathsep.join((str(tmp_path), str(PROJECT_ROOT))),
        SGLANG_TEST_OUT=str(out_file),
        SGLANG_CACHE_DIR=str(tmp_path / "cache/sglang"),
    )
    if extra_env:
        env.update(extra_env)

    result = subprocess.run(
        ["bash", str(scripts / "1_A_start_sglang.sh")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result, json.loads(out_file.read_text())


def test_transform_hd256_source_moves_tmem_alloc_after_cluster_wait():
    mod = _load_patch_module()
    spec = importlib.util.find_spec(mod.TARGET_MODULE)
    if spec is None or not spec.origin:
        pytest.skip("SGLang hd256 2CTA kernel not installed in this environment")

    orig_src = Path(spec.origin).read_text(encoding="utf-8")
    patched_src = mod.transform_hd256_source(orig_src)
    assert patched_src is not None

    # Must remain valid Python syntax.
    ast.parse(patched_src)

    # TmemAllocator.__init__ (mbarrier init) stays before pipeline_init_arrive;
    # tmem.allocate / wait_for_alloc / retrieve_ptr move strictly after pipeline_init_wait.
    init_pos = patched_src.index("tmem = utils.TmemAllocator(")
    arrive_pos = patched_src.index("pipeline.pipeline_init_arrive(")
    wait_pos = patched_src.index("pipeline.pipeline_init_wait(")
    alloc_pos = patched_src.index("tmem.allocate(self.tmem_alloc_cols)")
    retrieve_pos = patched_src.index("tmem_ptr = tmem.retrieve_ptr(self.qk_acc_dtype)")
    assert init_pos < arrive_pos < wait_pos < alloc_pos < retrieve_pos
    assert "cluster_shape_mn=cluster_layout_vmnk, is_relaxed=False" in patched_src

    # Idempotent: already-patched source returns None (safe no-op).
    assert mod.transform_hd256_source(patched_src) is None


def test_qwen4_yaml_enables_hd256_tmem_sync_fix_in_backend_config(tmp_path: Path):
    overall_src = yaml.safe_load(
        (PROJECT_ROOT / "config" / "config-overall.yaml").read_text(encoding="utf-8")
    )
    overall_src["infer"] = "config/qwen4-radixArk-NVFP4-config-infer.yaml"
    overall_file = tmp_path / "config-overall.yaml"
    overall_file.write_text(yaml.safe_dump(overall_src), encoding="utf-8")

    cfg = ConfigLoader(config_path=overall_file).load()
    assert cfg.sglang.hd256_2cta_tmem_sync_fix is True


def test_launcher_enables_hd256_fix_independently_of_hang_diagnostics(tmp_path: Path):
    result, payload = _launch_sglang_with_env_recorder(
        tmp_path,
        {
            "hd256_2cta_tmem_sync_fix": True,
            "hang_diagnostics": {"enabled": False},
        },
        extra_env={"LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS": "1"},
    )
    assert payload["env"]["LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX"] == "1"
    assert payload["env"]["LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS"] is None
    assert payload["pythonpath"][0] == str(tmp_path / "patch" / "sglang_diag_hook")
    assert "hd256 2CTA: TMEM cluster-sync fix enabled" in result.stdout


def test_launcher_clears_inherited_hd256_fix_when_disabled(tmp_path: Path):
    _, payload = _launch_sglang_with_env_recorder(
        tmp_path,
        {},
        extra_env={"LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX": "1"},
    )
    assert payload["env"]["LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX"] is None
    assert str(tmp_path / "patch" / "sglang_diag_hook") not in payload["pythonpath"]


def test_sitecustomize_noop_when_hd256_fix_env_unset(tmp_path: Path):
    spec = importlib.util.find_spec(
        "sglang.kernels.ops.attention.flash_attn.cute.sm100_hd256_2cta_fmha_forward"
    )
    if spec is None or not spec.origin:
        pytest.skip("SGLang hd256 2CTA kernel not installed in this environment")

    env = dict(os.environ)
    env.pop("LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX", None)
    env.pop("LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS", None)
    env["PYTHONPATH"] = str(HOOK_DIR)
    env["SGLANG_CACHE_DIR"] = str(tmp_path / "cache")

    code = (
        "import json, sglang.kernels.ops.attention.flash_attn.cute.sm100_hd256_2cta_fmha_forward as m\n"
        "print(json.dumps({'file': m.__file__}))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert Path(data["file"]).resolve() == Path(spec.origin).resolve()


def test_sitecustomize_patches_module_isolates_aot_cache_and_verifies_gpu_sass(
    tmp_path: Path,
):
    """End-to-end subprocess check: real sitecustomize load, AOT fingerprint isolation,
    CUDA numerical match vs PyTorch SDPA, and SASS proof that UCGABAR_WAIT precedes
    UTCATOMSWS.2CTA and STAS.
    """
    import torch

    if not torch.cuda.is_available():
        pytest.skip("CUDA not available")
    major, _ = torch.cuda.get_device_capability(0)
    if major not in (10, 11):
        pytest.skip(f"Blackwell SM100/SM110 required, got SM{major}x")

    cache_dir = tmp_path / "sglang_cache"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(HOOK_DIR)
    env["SGLANG_CACHE_DIR"] = str(cache_dir)
    env["LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX"] = "1"
    env.pop("LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS", None)

    probe_script = tmp_path / "gpu_probe.py"
    probe_script.write_text(
        "import inspect, json, os, shutil, subprocess, tempfile\n"
        "from pathlib import Path\n"
        "import torch\n"
        "import torch.nn.functional as F\n"
        "import sglang.kernels.jit.cute_aot_cache as aot\n"
        "import sglang.kernels.ops.attention.flash_attn.cute.sm100_hd256_2cta_fmha_forward as hd256\n"
        "from sglang.kernels.ops.attention.flash_attn.cute.interface import flash_attn_varlen_func\n"
        "\n"
        "src = inspect.getsource(hd256.BlackwellFusedMultiHeadAttentionForward.kernel)\n"
        "wait_idx = src.index('pipeline.pipeline_init_wait(')\n"
        "alloc_idx = src.index('tmem.allocate(self.tmem_alloc_cols)')\n"
        "assert wait_idx < alloc_idx, 'tmem.allocate must follow pipeline_init_wait'\n"
        "\n"
        "fa_dir = str(Path(aot.__file__).resolve().parents[1] / 'ops/attention/flash_attn/cute')\n"
        "fp_patched = aot._compute_source_fingerprint((fa_dir,), True, 'sm_110')\n"
        "os.environ['LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX'] = '0'\n"
        "fp_unpatched = aot._compute_source_fingerprint((fa_dir,), True, 'sm_110')\n"
        "os.environ['LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX'] = '1'\n"
        "assert fp_patched != fp_unpatched, 'AOT cache fingerprint must differ when patch is active'\n"
        "\n"
        "torch.manual_seed(7)\n"
        "q = torch.randn((1, 16, 256), dtype=torch.bfloat16, device='cuda')\n"
        "k = torch.randn((512, 2, 256), dtype=torch.bfloat16, device='cuda')\n"
        "v = torch.randn((512, 2, 256), dtype=torch.bfloat16, device='cuda')\n"
        "cu_q = torch.tensor([0, 1], dtype=torch.int32, device='cuda')\n"
        "cu_k = torch.tensor([0, 512], dtype=torch.int32, device='cuda')\n"
        "out = flash_attn_varlen_func(\n"
        "    q=q, k=k, v=v, cu_seqlens_q=cu_q, cu_seqlens_k=cu_k,\n"
        "    max_seqlen_q=1, max_seqlen_k=512, causal=False,\n"
        ")\n"
        "if isinstance(out, tuple):\n"
        "    out = out[0]\n"
        "torch.cuda.synchronize()\n"
        "\n"
        "q_ref = q.unsqueeze(0).transpose(1, 2)\n"
        "k_ref = k.unsqueeze(0).transpose(1, 2).repeat_interleave(8, dim=1)\n"
        "v_ref = v.unsqueeze(0).transpose(1, 2).repeat_interleave(8, dim=1)\n"
        "ref = F.scaled_dot_product_attention(q_ref, k_ref, v_ref, is_causal=False).transpose(1, 2).squeeze(0)\n"
        "max_diff = (out.float() - ref.float()).abs().max().item()\n"
        "assert max_diff < 2e-2, f'Unexpected SDPA diff: {max_diff}'\n"
        "\n"
        "objs = sorted((Path(os.environ['SGLANG_CACHE_DIR']) / 'cute_aot').rglob('*.o'))\n"
        "assert objs, 'Expected compiled patched .o in isolated SGLANG_CACHE_DIR'\n"
        "cuobjdump = shutil.which('cuobjdump') or '/usr/local/cuda/bin/cuobjdump'\n"
        "sass_orders = []\n"
        "if os.path.isfile(cuobjdump):\n"
        "    for obj in objs:\n"
        "        raw = obj.read_bytes()\n"
        "        idx = raw.find(b'\\x7fELF', 4)\n"
        "        assert idx != -1\n"
        "        with tempfile.NamedTemporaryFile(suffix='.cubin') as cf:\n"
        "            cf.write(raw[idx:])\n"
        "            cf.flush()\n"
        "            sass = subprocess.check_output([cuobjdump, '-sass', cf.name], text=True)\n"
        "        lines = sass.splitlines()\n"
        "        pos = {}\n"
        "        for i, line in enumerate(lines):\n"
        "            for key in ('CGAERRBAR', 'UCGABAR_ARV', 'UCGABAR_WAIT', 'UTCATOMSWS.2CTA', 'STAS '):\n"
        "                if key in line and key not in pos:\n"
        "                    pos[key] = i\n"
        "        assert set(pos) == {'CGAERRBAR', 'UCGABAR_ARV', 'UCGABAR_WAIT', 'UTCATOMSWS.2CTA', 'STAS '}, pos\n"
        "        assert pos['CGAERRBAR'] < pos['UCGABAR_ARV'] < pos['UCGABAR_WAIT'] < pos['UTCATOMSWS.2CTA'] < pos['STAS '], pos\n"
        "        sass_orders.append(pos)\n"
        "\n"
        "print(json.dumps({\n"
        "    'module_file': hd256.__file__,\n"
        "    'fp_patched': fp_patched,\n"
        "    'fp_unpatched': fp_unpatched,\n"
        "    'max_diff': max_diff,\n"
        "    'obj_count': len(objs),\n"
        "    'sass_orders': sass_orders,\n"
        "}))\n"
    )

    res = subprocess.run(
        [sys.executable, str(probe_script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, res.stdout + "\n" + res.stderr
    assert "Applied hd256 2CTA TMEM cluster-sync fix" in res.stderr
    payload = json.loads(res.stdout.strip().splitlines()[-1])
    assert str(cache_dir / "llm_deployment_patches") in payload["module_file"]
    assert payload["fp_patched"] != payload["fp_unpatched"]
    assert payload["obj_count"] >= 1
    assert payload["sass_orders"], "Expected cuobjdump SASS verification on Thor"
