"""Tests for SGLang hang diagnostics (Scheme A): config, launcher, and sitecustomize hook."""

from __future__ import annotations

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
DIAG_HOOK_DIR = PROJECT_ROOT / "patch" / "sglang_diag_hook"


def _launch_sglang_with_env_recorder(
    tmp_path: Path,
    sglang: dict,
    *,
    model_path: str = "/fake/model",
    copy_diag_hook: bool = True,
    extra_env: dict[str, str] | None = None,
    expect_rc: int = 0,
) -> tuple[subprocess.CompletedProcess[str], dict | None]:
    scripts = tmp_path / "scripts"
    scripts.mkdir(exist_ok=True)
    for name in (
        "1_A_start_sglang.sh",
        "_workspace_paths.sh",
        "_security_preflight.sh",
        "security_admin.py",
    ):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)

    if copy_diag_hook:
        hook_dst = tmp_path / "patch" / "sglang_diag_hook"
        hook_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(DIAG_HOOK_DIR / "sitecustomize.py", hook_dst / "sitecustomize.py")

    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "config-overall.yaml").write_text("infer: config/test-config-infer.yaml\n")
    (config / "test-config-infer.yaml").write_text(
        yaml.safe_dump(
            {
                "model": {"model_path": model_path},
                "sglang": {"host": "127.0.0.1", "port": 39002, **sglang},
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
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['SGLANG_TEST_OUT']).write_text(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'pythonpath': [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p],\n"
        "    'env': {\n"
        "        k: os.environ.get(k) for k in (\n"
        "            'LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS',\n"
        "            'LLM_DEPLOYMENT_SGLANG_SOFT_WATCHDOG_SKIP_INIT',\n"
        "            'CUDA_ENABLE_USER_TRIGGERED_COREDUMP',\n"
        "            'CUDA_COREDUMP_SHOW_PROGRESS',\n"
        "            'CUDA_COREDUMP_GENERATION_FLAGS',\n"
        "            'CUDA_COREDUMP_FILE',\n"
        "            'CUDA_COREDUMP_PIPE',\n"
        "            'SGLANG_CUDA_COREDUMP_BEFORE_CRASH_WAIT_SECS',\n"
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
    assert result.returncode == expect_rc, result.stdout + result.stderr
    if out_file.exists():
        return result, json.loads(out_file.read_text())
    return result, None


def test_launcher_enables_hang_diagnostics_and_cuda_coredump_from_yaml(tmp_path: Path):
    _, payload = _launch_sglang_with_env_recorder(
        tmp_path,
        {
            "watchdog_timeout": 120,
            "soft_watchdog_timeout": 60,
            "crash_dump_folder": "logs/crash_dumps",
            "hang_diagnostics": {
                "enabled": True,
                "soft_watchdog_skip_init": True,
                "cuda_coredump_enabled": True,
                "cuda_coredump_wait_secs": 15,
                "cuda_coredump_generation_flags": "skip_global_memory,skip_shared_memory",
                "diagnostics_dir": "logs/diag_custom",
            },
        },
    )
    assert payload is not None
    argv = payload["argv"]
    assert argv[argv.index("--watchdog-timeout") + 1] == "120"
    assert argv[argv.index("--soft-watchdog-timeout") + 1] == "60"
    crash_dir = tmp_path / "logs" / "crash_dumps"
    assert argv[argv.index("--crash-dump-folder") + 1] == str(crash_dir)
    assert crash_dir.is_dir()

    expected_hook_dir = str(tmp_path / "patch" / "sglang_diag_hook")
    assert payload["pythonpath"][0] == expected_hook_dir

    diag_dir = tmp_path / "logs" / "diag_custom"
    assert diag_dir.is_dir()
    env = payload["env"]
    assert env["LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS"] == "1"
    assert env["LLM_DEPLOYMENT_SGLANG_SOFT_WATCHDOG_SKIP_INIT"] == "1"
    assert env["CUDA_ENABLE_USER_TRIGGERED_COREDUMP"] == "1"
    assert env["CUDA_COREDUMP_SHOW_PROGRESS"] == "1"
    assert env["CUDA_COREDUMP_GENERATION_FLAGS"] == "skip_global_memory,skip_shared_memory"
    assert env["CUDA_COREDUMP_FILE"] == f"{diag_dir}/core.cuda.%h.%p.%t.nvcudmp"
    assert env["CUDA_COREDUMP_PIPE"] == f"{diag_dir}/corepipe.cuda.%h.%p"
    assert env["SGLANG_CUDA_COREDUMP_BEFORE_CRASH_WAIT_SECS"] == "15"


def test_launcher_clears_inherited_hang_diagnostics_env_when_disabled(tmp_path: Path):
    _, payload = _launch_sglang_with_env_recorder(
        tmp_path,
        {"hang_diagnostics": {"enabled": False}},
        extra_env={
            "LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS": "1",
            "LLM_DEPLOYMENT_SGLANG_SOFT_WATCHDOG_SKIP_INIT": "1",
            "CUDA_ENABLE_USER_TRIGGERED_COREDUMP": "1",
            "CUDA_COREDUMP_SHOW_PROGRESS": "1",
            "CUDA_COREDUMP_GENERATION_FLAGS": "skip_global_memory",
            "CUDA_COREDUMP_FILE": "/tmp/stale.nvcudmp",
            "CUDA_COREDUMP_PIPE": "/tmp/stale.pipe",
            "SGLANG_CUDA_COREDUMP_BEFORE_CRASH_WAIT_SECS": "99",
        },
    )
    assert payload is not None
    assert "--watchdog-timeout" not in payload["argv"]
    assert "--soft-watchdog-timeout" not in payload["argv"]
    assert "--crash-dump-folder" not in payload["argv"]
    assert all(v is None for v in payload["env"].values())
    assert str(tmp_path / "patch" / "sglang_diag_hook") not in payload["pythonpath"]


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"watchdog_timeout": "abc"},
        {"soft_watchdog_timeout": "-10"},
        {"hang_diagnostics": {"enabled": True, "cuda_coredump_wait_secs": "bad"}},
    ],
)
def test_launcher_rejects_invalid_numeric_diagnostic_values(tmp_path: Path, bad_cfg: dict):
    result, payload = _launch_sglang_with_env_recorder(
        tmp_path, bad_cfg, expect_rc=1
    )
    assert payload is None
    assert "❌" in result.stdout + result.stderr


def test_qwen4_yaml_loads_hang_diagnostics_in_backend_config(tmp_path: Path):
    overall_src = yaml.safe_load(
        (PROJECT_ROOT / "config" / "config-overall.yaml").read_text(encoding="utf-8")
    )
    overall_src["infer"] = "config/qwen4-radixArk-NVFP4-config-infer.yaml"
    overall_file = tmp_path / "config-overall.yaml"
    overall_file.write_text(yaml.safe_dump(overall_src), encoding="utf-8")

    cfg = ConfigLoader(config_path=overall_file).load()
    assert cfg.sglang.watchdog_timeout == 120.0
    assert cfg.sglang.soft_watchdog_timeout == 60.0
    assert cfg.sglang.crash_dump_folder is None
    diag = cfg.sglang.hang_diagnostics
    assert diag.enabled is True
    assert diag.soft_watchdog_skip_init is True
    assert diag.cuda_coredump_enabled is True
    assert diag.cuda_coredump_wait_secs == 15.0
    assert "skip_global_memory" in (diag.cuda_coredump_generation_flags or "")
    assert diag.diagnostics_dir == "logs/sglang_diagnostics"


def test_sitecustomize_noop_when_env_not_enabled():
    env = dict(os.environ)
    env.pop("LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS", None)
    env.pop("LLM_DEPLOYMENT_SGLANG_SOFT_WATCHDOG_SKIP_INIT", None)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(DIAG_HOOK_DIR), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)

    code = (
        "import sys\n"
        "from sglang.srt.utils import cudacore_pyspy_dump_utils, watchdog\n"
        "assert not getattr(cudacore_pyspy_dump_utils.pyspy_dump_schedulers, '_llm_deployment_diag_patched', False)\n"
        "assert not getattr(watchdog.pyspy_dump_schedulers, '_llm_deployment_diag_patched', False)\n"
        "print('NOOP_OK')\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "NOOP_OK" in res.stdout


def test_sitecustomize_patches_watchdog_dumps_faulthandler_and_pyspy_in_spawned_child(
    tmp_path: Path,
):
    env = dict(os.environ)
    env["LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS"] = "1"
    env["LLM_DEPLOYMENT_SGLANG_SOFT_WATCHDOG_SKIP_INIT"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(DIAG_HOOK_DIR), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)

    script = tmp_path / "spawn_diag_probe.py"
    script.write_text(
        "import logging, multiprocessing as mp\n"
        "\n"
        "def child_worker():\n"
        "    logging.basicConfig(level=logging.INFO)\n"
        "    from sglang.srt.utils import watchdog, cudacore_pyspy_dump_utils\n"
        "    from sglang.srt.managers.scheduler_components import invariant_checker\n"
        "    assert getattr(cudacore_pyspy_dump_utils.pyspy_dump_schedulers, '_llm_deployment_diag_patched', False)\n"
        "    assert getattr(watchdog.pyspy_dump_schedulers, '_llm_deployment_diag_patched', False)\n"
        "    assert getattr(invariant_checker.create_scheduler_watchdog, '_llm_deployment_diag_patched', False)\n"
        "    class _FakeThread:\n"
        "        def __init__(self, *a, **kw): pass\n"
        "        def start(self): pass\n"
        "    orig_thread = watchdog.threading.Thread\n"
        "    watchdog.threading.Thread = _FakeThread\n"
        "    try:\n"
        "        class _FakeSched:\n"
        "            is_initializing = True\n"
        "            cur_batch_for_debug = object()\n"
        "            forward_ct = 0\n"
        "            watchdog_heartbeats = 0\n"
        "            def dump_requests_before_crash(self): pass\n"
        "        sched = _FakeSched()\n"
        "        soft_wd = invariant_checker.create_scheduler_watchdog(sched, watchdog_timeout=60, soft=True)\n"
        "        hard_wd = invariant_checker.create_scheduler_watchdog(sched, watchdog_timeout=120, soft=False)\n"
        "        assert soft_wd.is_active() is False\n"
        "        assert hard_wd.is_active() is True\n"
        "        sched.is_initializing = False\n"
        "        assert soft_wd.is_active() is True\n"
        "        sched.cur_batch_for_debug = None\n"
        "        assert soft_wd.is_active() is False\n"
        "    finally:\n"
        "        watchdog.threading.Thread = orig_thread\n"
        "    watchdog.pyspy_dump_schedulers()\n"
        "    print('CHILD_DIAG_OK', flush=True)\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    ctx = mp.get_context('spawn')\n"
        "    p = ctx.Process(target=child_worker)\n"
        "    p.start()\n"
        "    p.join(timeout=30)\n"
        "    assert p.exitcode == 0, f'child exitcode={p.exitcode}'\n",
        encoding="utf-8",
    )

    res = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    combined = res.stdout + res.stderr
    assert res.returncode == 0, combined
    assert "CHILD_DIAG_OK" in res.stdout
    assert "[LLM-Deployment Hang Diagnostics]" in combined
    assert "Current thread" in combined
    assert "Pyspy dump for PID" in combined
    assert "Permission Denied" not in combined
