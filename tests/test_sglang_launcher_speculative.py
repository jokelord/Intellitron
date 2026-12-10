"""Exercise speculative YAML options through the real launcher without a GPU."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _launch_with_argv_recorder(
    tmp_path: Path, sglang: dict, *, model_path: str = "/fake/model", home: Path | None = None
) -> dict:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("1_A_start_sglang.sh", "_workspace_paths.sh", "_security_preflight.sh", "security_admin.py"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    config = tmp_path / "config"
    config.mkdir()
    (config / "config-overall.yaml").write_text("infer: config/test-config-infer.yaml\n")
    (config / "test-config-infer.yaml").write_text(
        yaml.safe_dump({"model": {"model_path": model_path}, "sglang": {"host":"127.0.0.1", "port":39001, **sglang}})
    )
    activate = tmp_path / ".sglang" / "bin" / "activate"
    activate.parent.mkdir(parents=True)
    activate.write_text(":\n")
    python = activate.parent / "python"
    python.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    python.chmod(0o755)
    fake_package = tmp_path / "sglang"
    fake_package.mkdir()
    (fake_package / "__init__.py").write_text("")
    (fake_package / "launch_server.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['SGLANG_TEST_ARGV']).write_text(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'external_model_package': os.environ.get('SGLANG_EXTERNAL_MODEL_PACKAGE'),\n"
        "    'pythonpath': os.environ.get('PYTHONPATH', '').split(os.pathsep),\n"
        "    'uniform_q_len_compat': os.environ.get('LLM_DEPLOYMENT_FLASHINFER_PREFILL_UNIFORM_Q_LEN_COMPAT'),\n"
        "    'sglang_cache_dir': os.environ.get('SGLANG_CACHE_DIR'),\n"
        "    'third_party_cache_overrides': {\n"
        "        k: os.environ.get(k) for k in (\n"
        "            'FLASHINFER_WORKSPACE_BASE', 'TORCH_EXTENSIONS_DIR',\n"
        "            'TRITON_CACHE_DIR', 'CUDA_CACHE_PATH', 'SGLANG_DG_CACHE_DIR',\n"
        "        )\n"
        "    },\n"
        "}))\n"
    )
    argv_file = tmp_path / "argv.json"
    env = dict(os.environ)
    if home is not None:
        env["HOME"] = str(home)
    env.pop("SGLANG_EXTERNAL_MODEL_PACKAGE", None)
    env.update(
        PATH=f"{Path(sys.executable).parent}:{env.get('PATH', '')}",
        PYTHONPATH=os.pathsep.join((str(tmp_path),str(PROJECT_ROOT))),
        SGLANG_TEST_ARGV=str(argv_file),
        SGLANG_CACHE_DIR=str(tmp_path / "cache/sglang"),
        LLM_DEPLOYMENT_FLASHINFER_PREFILL_UNIFORM_Q_LEN_COMPAT="1",
    )
    for name in (
        "FLASHINFER_WORKSPACE_BASE", "TORCH_EXTENSIONS_DIR",
        "TRITON_CACHE_DIR", "CUDA_CACHE_PATH", "SGLANG_DG_CACHE_DIR",
    ):
        env.pop(name, None)
    result = subprocess.run(
        ["bash", str(scripts / "1_A_start_sglang.sh")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert argv_file.exists(), result.stdout + result.stderr
    return json.loads(argv_file.read_text())


def test_launcher_passes_eagle_replayssm_options_from_yaml(tmp_path: Path):
    argv = _launch_with_argv_recorder(
        tmp_path,
        {
            "speculative_algorithm": "EAGLE",
            "speculative_num_steps": 3,
            "speculative_eagle_topk": 1,
            "speculative_num_draft_tokens": 4,
            "enable_linear_replayssm_spec": True,
        },
    )

    assert argv["argv"] == [
        "--model-path", "/fake/model", "--host", "127.0.0.1", "--port", "39001",
        "--speculative-algorithm", "EAGLE",
        "--speculative-num-steps", "3",
        "--speculative-eagle-topk", "1",
        "--speculative-num-draft-tokens", "4",
        "--enable-linear-replayssm-spec",
    ]


@pytest.mark.parametrize("sglang", [{}, {
    "speculative_num_steps": None,
    "speculative_eagle_topk": None,
    "speculative_num_draft_tokens": None,
    "enable_linear_replayssm_spec": False,
}])
def test_launcher_omits_unconfigured_or_disabled_speculation(tmp_path: Path, sglang: dict):
    payload = _launch_with_argv_recorder(tmp_path, sglang)
    assert payload["argv"] == ["--model-path", "/fake/model", "--host", "127.0.0.1", "--port", "39001"]
    assert payload["external_model_package"] is None


def test_launcher_exposes_configured_external_model_package(tmp_path: Path):
    payload = _launch_with_argv_recorder(
        tmp_path, {"external_model_package": "sglang_extensions"}
    )
    assert payload["external_model_package"] == "sglang_extensions"
    assert payload["pythonpath"][0] == str(tmp_path)


def test_launcher_enables_uniform_q_len_compat_only_when_selected(tmp_path: Path):
    payload = _launch_with_argv_recorder(
        tmp_path, {"flashinfer_prefill_uniform_q_len_compat": True}
    )
    assert payload["uniform_q_len_compat"] == "1"


@pytest.mark.parametrize("sglang", [
    {}, {"flashinfer_prefill_uniform_q_len_compat": None},
    {"flashinfer_prefill_uniform_q_len_compat": False},
])
def test_launcher_clears_inherited_uniform_q_len_compat_for_other_models(tmp_path: Path, sglang: dict):
    assert _launch_with_argv_recorder(tmp_path, sglang)["uniform_q_len_compat"] is None


@pytest.mark.parametrize("home_name", ["another-user", "home with spaces"])
def test_launcher_expands_model_and_draft_paths_for_runtime_user(tmp_path: Path, home_name: str):
    home = tmp_path / home_name
    home.mkdir()
    (home / "chat.jinja").write_text("{{ messages }}")
    payload = _launch_with_argv_recorder(
        tmp_path,
        {"speculative_draft_model_path": "~/models/draft",
         "speculative_algorithm": "EAGLE", "chat_template": "~/chat.jinja"},
        model_path="~/models/main",
        home=home,
    )
    argv = payload["argv"]
    assert argv[argv.index("--model-path") + 1] == str(home / "models/main")
    assert argv[argv.index("--speculative-draft-model-path") + 1] == str(home / "models/draft")
    assert argv[argv.index("--speculative-algorithm") + 1] == "EAGLE"
    assert argv[argv.index("--chat-template") + 1] == str(home / "chat.jinja")


def test_launcher_delegates_third_party_caches_to_sglang_and_uses_v1_cuda_graph_flags(tmp_path: Path):
    payload = _launch_with_argv_recorder(
        tmp_path, {"disable_cuda_graph": True, "cuda_graph_max_bs": 4}
    )
    assert payload["sglang_cache_dir"] == str(tmp_path / "cache/sglang")
    assert all(v is None for v in payload["third_party_cache_overrides"].values())
    assert "--disable-cuda-graph" not in payload["argv"]
    assert "--disable-decode-cuda-graph" in payload["argv"]
    assert "--disable-prefill-cuda-graph" in payload["argv"]
    assert "--cuda-graph-max-bs" not in payload["argv"]
    assert payload["argv"][payload["argv"].index("--cuda-graph-max-bs-decode") + 1] == "4"


def test_launcher_passes_qwen4_ple_qsa_and_linear_attn_flags(tmp_path: Path):
    payload = _launch_with_argv_recorder(
        tmp_path,
        {
            "trust_remote_code": True,
            "tensor_parallel_size": 1,
            "ple_offload_embedding": False,
            "qsa_indexer_dtype": "fp8_e4m3",
            "linear_attn_prefill_backend": "flashinfer",
            "linear_attn_decode_backend": "flashinfer",
            "mamba_ssm_dtype": "bfloat16",
            "reasoning_parser": "auto",
            "tool_call_parser": "auto",
        },
    )
    argv = payload["argv"]
    assert "--no-ple-offload-embedding" in argv
    assert "--ple-offload-embedding" not in argv
    assert argv[argv.index("--qsa-indexer-dtype") + 1] == "fp8_e4m3"
    assert argv[argv.index("--linear-attn-prefill-backend") + 1] == "flashinfer"
    assert argv[argv.index("--linear-attn-decode-backend") + 1] == "flashinfer"
    assert argv[argv.index("--mamba-ssm-dtype") + 1] == "bfloat16"
    assert argv[argv.index("--reasoning-parser") + 1] == "auto"
    assert argv[argv.index("--tool-call-parser") + 1] == "auto"


def test_launcher_supports_ple_offload_true_backend_and_dir_expansion(tmp_path: Path):
    home = tmp_path / "ple-home"
    home.mkdir()
    payload = _launch_with_argv_recorder(
        tmp_path,
        {
            "ple_offload_embedding": True,
            "ple_offload_backend": "file",
            "ple_offload_dir": "~/ple-data",
            "linear_attn_backend": "triton",
            "linear_attn_verify_backend": "flashinfer",
        },
        home=home,
    )
    argv = payload["argv"]
    assert "--ple-offload-embedding" in argv
    assert "--no-ple-offload-embedding" not in argv
    assert argv[argv.index("--ple-offload-backend") + 1] == "file"
    assert argv[argv.index("--ple-offload-dir") + 1] == str(home / "ple-data")
    assert argv[argv.index("--linear-attn-backend") + 1] == "triton"
    assert argv[argv.index("--linear-attn-verify-backend") + 1] == "flashinfer"


def test_qwen4_infer_yaml_argv_parses_cleanly_in_sglang_v1(tmp_path: Path):
    import argparse
    from sglang.srt.server_args import ServerArgs

    qwen4_yaml = yaml.safe_load(
        (PROJECT_ROOT / "config" / "qwen4-radixArk-NVFP4-config-infer.yaml").read_text(
            encoding="utf-8"
        )
    )
    payload = _launch_with_argv_recorder(
        tmp_path,
        qwen4_yaml["sglang"],
        model_path=qwen4_yaml["model"]["model_path"],
    )
    argv = payload["argv"]
    assert "--no-ple-offload-embedding" in argv
    assert argv[argv.index("--linear-attn-prefill-backend") + 1] == "triton"
    assert argv[argv.index("--linear-attn-decode-backend") + 1] == "flashinfer"
    assert argv[argv.index("--mamba-ssm-dtype") + 1] == "bfloat16"
    assert argv[argv.index("--qsa-indexer-dtype") + 1] == "bfloat16"
    assert argv[argv.index("--reasoning-parser") + 1] == "auto"
    assert argv[argv.index("--tool-call-parser") + 1] == "auto"
    assert argv[argv.index("--moe-runner-backend") + 1] == "flashinfer_cutlass"
    assert "--attention-backend" not in argv
    assert "--chat-template" not in argv

    parser = argparse.ArgumentParser()
    ServerArgs.add_cli_args(parser)
    ns = parser.parse_args(argv)
    assert ns.ple_offload_embedding is False
    assert ns.qsa_indexer_dtype == "bfloat16"
    assert ns.linear_attn_prefill_backend == "triton"
    assert ns.linear_attn_decode_backend == "flashinfer"
    assert ns.mamba_ssm_dtype == "bfloat16"
    assert ns.reasoning_parser == "auto"
    assert ns.tool_call_parser == "auto"
    assert ns.moe_runner_backend == "flashinfer_cutlass"
    assert ns.trust_remote_code is True
    assert ns.tp_size == 1
    assert ns.host == "127.0.0.1"
    assert ns.port == 30000
