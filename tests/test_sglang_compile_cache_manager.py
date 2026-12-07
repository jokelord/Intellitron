from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CACHE_SCRIPT = PROJECT_ROOT / "scripts" / "manage_sglang_compile_cache.sh"
LAUNCH_SCRIPT = PROJECT_ROOT / "scripts" / "1_A_start_sglang.sh"


def _run_cache_script(
    home: Path,
    snapshot_root: Path,
    *args: str,
    sglang_cache_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in (
        "FLASHINFER_WORKSPACE_BASE",
        "TRITON_CACHE_DIR",
        "TORCHINDUCTOR_CACHE_DIR",
        "CUDA_CACHE_PATH",
        "SGLANG_DG_CACHE_DIR",
        "TILELANG_CACHE_DIR",
        "HUMMING_CACHE_DIR",
        "SGLANG_CUTE_AOT_CACHE_DIR",
        "TORCH_EXTENSIONS_DIR",
    ):
        env.pop(key, None)
    env.update(
        {
            "HOME": str(home),
            "SGLANG_CACHE_DIR": str(sglang_cache_dir or (home / ".cache/sglang")),
            "SGLANG_CACHE_SNAPSHOT_DIR": str(snapshot_root),
            "FLASHINFER_VERSION": "9.9.0",
        }
    )
    return subprocess.run(
        [str(CACHE_SCRIPT), *args],
        cwd=PROJECT_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def test_cache_snapshot_clear_and_restore_round_trip(tmp_path: Path) -> None:
    home = tmp_path / "home"
    sglang_cache = home / ".cache/sglang"
    snapshot_root = tmp_path / "snapshots"
    jit_file = sglang_cache / ".cache/flashinfer/9.9.0/110a/cached_ops/fp4/kernel.o"
    autotune_file = (
        sglang_cache
        / "flashinfer/autotune/9.9.0/sm110/hash/rank_tp0_pp0_dp0.json"
    )
    triton_file = sglang_cache / "triton/abc/kernel.cubin"
    for path, content in (
        (jit_file, b"compiled-object"),
        (autotune_file, b'{"tactic": 7}\n'),
        (triton_file, b"triton-cubin"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    snapshot = _run_cache_script(home, snapshot_root, "snapshot", "known-good")
    assert "快照完成" in snapshot.stdout
    assert (snapshot_root / "known-good/COMPLETE").is_file()
    assert (snapshot_root / "known-good/SHA256SUMS").is_file()
    # Unified root is archived once without duplicate sub-cache archives.
    paths_tsv = (snapshot_root / "known-good/paths.tsv").read_text(encoding="utf-8")
    assert len(paths_tsv.strip().splitlines()) == 1

    cleared = _run_cache_script(
        home,
        snapshot_root,
        "clear",
        "--scope",
        "flashinfer-current",
        "--yes",
    )
    assert "缓存已移入隔离区" in cleared.stdout
    assert not jit_file.exists()
    assert not autotune_file.exists()
    assert triton_file.read_bytes() == b"triton-cubin"

    restored = _run_cache_script(home, snapshot_root, "restore", "known-good", "--yes")
    assert "快照已恢复" in restored.stdout
    assert jit_file.read_bytes() == b"compiled-object"
    assert autotune_file.read_text(encoding="utf-8") == '{"tactic": 7}\n'
    assert triton_file.read_bytes() == b"triton-cubin"

    cleared_all = _run_cache_script(home, snapshot_root, "clear", "--scope", "all", "--yes")
    assert "缓存已移入隔离区" in cleared_all.stdout
    assert not sglang_cache.exists()

    restored_all = _run_cache_script(home, snapshot_root, "restore", "known-good", "--yes")
    assert "快照已恢复" in restored_all.stdout
    assert jit_file.read_bytes() == b"compiled-object"
    assert triton_file.read_bytes() == b"triton-cubin"


def test_status_reports_legacy_pre_v1_cache_dirs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    snapshot_root = tmp_path / "snapshots"
    legacy_flashinfer = home / ".cache/flashinfer/0.6.17"
    legacy_flashinfer.mkdir(parents=True)
    (legacy_flashinfer / "old.o").write_bytes(b"old")

    status = _run_cache_script(home, snapshot_root, "status")
    assert "legacy_flashinfer" in status.stdout
    assert str(home / ".cache/flashinfer") in status.stdout


def test_nvfp4_launcher_uses_official_sglang_cache_dir_and_v1_flags() -> None:
    overall = yaml.safe_load(
        (PROJECT_ROOT / "config/config-overall.yaml").read_text(encoding="utf-8")
    )
    assert "NVFP4" in Path(overall["infer"]).name
    config_path = PROJECT_ROOT / overall["infer"]
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert isinstance(config["sglang"]["compile_max_jobs"], int)
    assert config["sglang"]["compile_max_jobs"] >= 1
    assert isinstance(config["sglang"]["triton_num_compile_threads"], int)
    assert config["sglang"]["triton_num_compile_threads"] >= 1

    launch_text = LAUNCH_SCRIPT.read_text(encoding="utf-8")
    assert 'export SGLANG_CACHE_DIR=' in launch_text
    # Do not override SGLang 1.0+ official third_party_cache_defaults() redirection.
    assert 'export FLASHINFER_WORKSPACE_BASE=' not in launch_text
    assert 'export TRITON_CACHE_DIR=' not in launch_text
    assert 'export CUDA_CACHE_PATH=' not in launch_text
    assert 'export SGLANG_DG_CACHE_DIR=' not in launch_text
    assert 'export TORCH_EXTENSIONS_DIR=' not in launch_text
    assert 'export MAX_JOBS="$COMPILE_MAX_JOBS"' in launch_text
    assert 'export TRITON_NUM_COMPILE_THREADS="$TRITON_COMPILE_THREADS"' in launch_text
    assert '--disable-decode-cuda-graph --disable-prefill-cuda-graph' in launch_text
    assert 'ARGS+=(--disable-cuda-graph)' not in launch_text
