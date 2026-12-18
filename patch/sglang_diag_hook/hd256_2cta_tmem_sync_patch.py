"""Opt-in runtime patch for SGLang SM100/SM110 hd=256 2-CTA FMHA TMEM sync race.

Root cause (proven via GPU coredump + SASS disassembly on Jetson Thor SM110):
    ``sglang.kernels.ops.attention.flash_attn.cute.sm100_hd256_2cta_fmha_forward``
    invokes ``tmem.allocate(self.tmem_alloc_cols)`` (``tcgen05.alloc.cta_group::2``)
    BEFORE ``pipeline.pipeline_init_arrive`` / ``pipeline.pipeline_init_wait``.

    On Blackwell (SM100/SM110), ``AT_ENTRY_FRAGMENT_TMEM_CTA2_V2`` initializes each
    CTA's ``__nv_reservedSMEM_tcgen05_partition`` (SMEM ``0xc0..0xdf``, including
    mbarrier ``[0xc8]`` and phase ``[0xd0]``) using only a CTA-local barrier.
    Without a prior cluster sync, CTA 0 can execute ``tcgen05.alloc.cta_group::2``
    and issue remote ``SYNCS.ARRIVE`` + ``STAS`` into CTA 1's ``[0x010000c8]``
    before CTA 1's entry fragment finishes initializing ``[0x010000c8]``. CTA 1 then
    overwrites ``[0x010000c8]`` back to unarrived phase=0 and spins forever in
    ``SYNCS.PHASECHK``, while CTA 0 waits forever at ``UCGABAR_WAIT``.

Fix:
    Move ``tmem.allocate`` / ``tmem.wait_for_alloc`` / ``tmem.retrieve_ptr`` to
    immediately after ``pipeline.pipeline_init_wait`` (matching every other
    Blackwell 2-CTA CuTe kernel in SGLang and FlashInfer) and use release semantics
    (``is_relaxed=False``) on ``pipeline.pipeline_init_arrive``. Also isolate the
    CuTe AOT persistent cache fingerprint so stale unpatched ``.o`` objects are
    never loaded when the patch is active.
"""

from __future__ import annotations

import hashlib
import importlib.abc
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Optional

PATCH_ENV = "LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX"
PATCH_VERSION = "v1"

TARGET_MODULE = (
    "sglang.kernels.ops.attention.flash_attn.cute.sm100_hd256_2cta_fmha_forward"
)
AOT_CACHE_MODULE = "sglang.kernels.jit.cute_aot_cache"
_TARGET_BASENAME = "sm100_hd256_2cta_fmha_forward.py"

_OLD_ALLOC_BLOCK = (
    "        tmem.allocate(self.tmem_alloc_cols)\n"
    "        tmem.wait_for_alloc()\n"
    "        tmem_ptr = tmem.retrieve_ptr(self.qk_acc_dtype)\n"
)

_OLD_ARRIVE_BLOCK = (
    "        # Cluster arrive after barrier init\n"
    "        pipeline.pipeline_init_arrive(\n"
    "            cluster_shape_mn=cluster_layout_vmnk, is_relaxed=True\n"
    "        )\n"
)

_NEW_ARRIVE_BLOCK = (
    "        # Cluster arrive after barrier init (release semantics so\n"
    "        # AT_ENTRY_FRAGMENT_TMEM_CTA2_V2 reserved SMEM [0xc0..0xdf] and all\n"
    "        # user mbarriers are visible before peer 2CTA TMEM allocation).\n"
    "        pipeline.pipeline_init_arrive(\n"
    "            cluster_shape_mn=cluster_layout_vmnk, is_relaxed=False\n"
    "        )\n"
)

_OLD_WAIT_BLOCK = (
    "        # Cluster wait\n"
    "        pipeline.pipeline_init_wait(cluster_shape_mn=cluster_layout_vmnk)\n"
)

_NEW_WAIT_BLOCK = (
    "        # Cluster wait before 2CTA TMEM allocation so peer CTA has finished\n"
    "        # AT_ENTRY_FRAGMENT_TMEM_CTA2_V2 init of [0xc8]/[0xd0].\n"
    "        pipeline.pipeline_init_wait(cluster_shape_mn=cluster_layout_vmnk)\n"
    "        tmem.allocate(self.tmem_alloc_cols)\n"
    "        tmem.wait_for_alloc()\n"
    "        tmem_ptr = tmem.retrieve_ptr(self.qk_acc_dtype)\n"
)


def _log_stderr(msg: str) -> None:
    try:
        sys.stderr.write(f"[LLM-Deployment Patch] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def transform_hd256_source(source: str) -> Optional[str]:
    """Return patched source text, or None if the vulnerable pattern is absent."""
    if (
        source.count(_OLD_ALLOC_BLOCK) != 1
        or source.count(_OLD_ARRIVE_BLOCK) != 1
        or source.count(_OLD_WAIT_BLOCK) != 1
    ):
        return None
    alloc_pos = source.index(_OLD_ALLOC_BLOCK)
    arrive_pos = source.index(_OLD_ARRIVE_BLOCK)
    wait_pos = source.index(_OLD_WAIT_BLOCK)
    if not (alloc_pos < arrive_pos < wait_pos):
        return None
    patched = source.replace(_OLD_ALLOC_BLOCK, "", 1)
    patched = patched.replace(_OLD_ARRIVE_BLOCK, _NEW_ARRIVE_BLOCK, 1)
    patched = patched.replace(_OLD_WAIT_BLOCK, _NEW_WAIT_BLOCK, 1)
    return patched


def _resolve_patch_cache_dir() -> Path:
    base_env = os.environ.get("SGLANG_CACHE_DIR", "").strip()
    candidates = []
    if base_env:
        candidates.append(
            Path(os.path.expanduser(base_env)) / "llm_deployment_patches"
        )
    else:
        candidates.append(
            Path.home() / ".cache" / "sglang" / "llm_deployment_patches"
        )
    candidates.append(Path(tempfile.gettempdir()) / "llm_deployment_patches")

    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def _materialize_patched_file(patched_source: str) -> tuple[Path, str]:
    """Write patched source atomically to a real .py file for CuTe DSL inspect/linecache."""
    content_bytes = patched_source.encode("utf-8")
    patch_hash = hashlib.sha256(content_bytes).hexdigest()[:16]
    cache_dir = _resolve_patch_cache_dir()
    target_path = cache_dir / f"sm100_hd256_2cta_fmha_forward_{patch_hash}.py"
    try:
        if target_path.is_file() and target_path.read_bytes() == content_bytes:
            return target_path, patch_hash
    except OSError:
        pass

    tmp_path = cache_dir / f".{target_path.name}.{os.getpid()}.tmp"
    try:
        tmp_path.write_bytes(content_bytes)
        os.replace(tmp_path, target_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return target_path, patch_hash


def _find_hd256_file_in_source_paths(source_paths: tuple[str, ...]) -> Optional[Path]:
    for raw_path in source_paths:
        try:
            resolved = Path(raw_path).resolve()
        except OSError:
            continue
        if resolved.is_file() and resolved.name == _TARGET_BASENAME:
            return resolved
        if resolved.is_dir():
            candidate = resolved / _TARGET_BASENAME
            if candidate.is_file():
                return candidate
    return None


def _patch_cute_aot_cache(module: ModuleType) -> None:
    """Include the hd256 2CTA TMEM sync patch stamp in CuTe AOT cache fingerprints."""
    orig_fn = getattr(module, "_compute_source_fingerprint", None)
    if not callable(orig_fn) or getattr(
        orig_fn, "_llm_deployment_hd256_patch_applied", False
    ):
        return

    def _wrapped_compute_source_fingerprint(
        source_paths: tuple[str, ...], enable_tvm_ffi: bool, target_arch: str
    ) -> str:
        base_digest = orig_fn(source_paths, enable_tvm_ffi, target_arch)
        if os.environ.get(PATCH_ENV) != "1":
            return base_digest
        hd256_path = _find_hd256_file_in_source_paths(source_paths)
        if hd256_path is None:
            return base_digest
        try:
            patched = transform_hd256_source(hd256_path.read_text(encoding="utf-8"))
        except OSError:
            return base_digest
        if patched is None:
            return base_digest
        patch_hash = hashlib.sha256(patched.encode("utf-8")).hexdigest()[:16]
        return hashlib.sha256(
            f"{base_digest}|hd256_2cta_tmem_sync_fix:{PATCH_VERSION}|{patch_hash}".encode(
                "utf-8"
            )
        ).hexdigest()

    setattr(_wrapped_compute_source_fingerprint, "_llm_deployment_hd256_patch_applied", True)
    setattr(_wrapped_compute_source_fingerprint, "_llm_deployment_orig", orig_fn)
    if hasattr(orig_fn, "cache_clear"):
        setattr(_wrapped_compute_source_fingerprint, "cache_clear", orig_fn.cache_clear)
    if hasattr(orig_fn, "cache_info"):
        setattr(_wrapped_compute_source_fingerprint, "cache_info", orig_fn.cache_info)
    module._compute_source_fingerprint = _wrapped_compute_source_fingerprint  # type: ignore[attr-defined]


class _PostImportLoaderWrapper(importlib.abc.Loader):
    def __init__(self, orig_loader: Any, hook: Callable[[ModuleType], None]) -> None:
        self._loader = orig_loader
        self._hook = hook

    def create_module(self, spec: Any) -> Optional[ModuleType]:
        create = getattr(self._loader, "create_module", None)
        if callable(create):
            return create(spec)
        return None

    def exec_module(self, module: ModuleType) -> None:
        self._loader.exec_module(module)
        self._hook(module)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._loader, name)


class _Hd256TmemSyncPatchFinder(importlib.abc.MetaPathFinder):
    def __init__(self) -> None:
        self._in_progress: set[str] = set()

    def _find_original_spec(
        self, fullname: str, path: Any, target: Optional[ModuleType]
    ) -> Any:
        for finder in list(sys.meta_path):
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None:
                return spec
        return None

    def find_spec(
        self,
        fullname: str,
        path: Any,
        target: Optional[ModuleType] = None,
    ) -> Any:
        if os.environ.get(PATCH_ENV) != "1":
            return None
        if fullname not in (TARGET_MODULE, AOT_CACHE_MODULE):
            return None
        if fullname in self._in_progress:
            return None

        self._in_progress.add(fullname)
        try:
            orig_spec = self._find_original_spec(fullname, path, target)
            if orig_spec is None or orig_spec.loader is None:
                return orig_spec

            if fullname == AOT_CACHE_MODULE:
                if not isinstance(orig_spec.loader, _PostImportLoaderWrapper):
                    orig_spec.loader = _PostImportLoaderWrapper(
                        orig_spec.loader, _patch_cute_aot_cache
                    )
                return orig_spec

            # TARGET_MODULE: materialize patched source as a real .py file so CuTe DSL
            # inspect.getsource/linecache reads the patched kernel cleanly.
            origin = getattr(orig_spec, "origin", None)
            if not origin or not os.path.isfile(origin):
                return orig_spec
            try:
                orig_source = Path(origin).read_text(encoding="utf-8")
            except OSError as exc:
                _log_stderr(f"Failed reading {origin} for hd256 patch: {exc}")
                return orig_spec

            patched_source = transform_hd256_source(orig_source)
            if patched_source is None:
                _log_stderr(
                    "hd256 2CTA TMEM sync pattern not found (already fixed upstream?); "
                    "using original module."
                )
                return orig_spec

            try:
                patched_path, patch_hash = _materialize_patched_file(patched_source)
                patched_spec = importlib.util.spec_from_file_location(
                    fullname, str(patched_path)
                )
            except Exception as exc:
                _log_stderr(f"Failed materializing hd256 patch: {exc}")
                return orig_spec

            if patched_spec is None:
                return orig_spec

            _log_stderr(
                f"Applied hd256 2CTA TMEM cluster-sync fix "
                f"(pid={os.getpid()}, version={PATCH_VERSION}, hash={patch_hash}, "
                f"source={patched_path})"
            )
            return patched_spec
        finally:
            self._in_progress.discard(fullname)


def install_hd256_tmem_sync_patch() -> bool:
    """Install import hook for the hd256 2CTA TMEM cluster-sync fix when opt-in env is set."""
    if os.environ.get(PATCH_ENV) != "1":
        return False

    aot_mod = sys.modules.get(AOT_CACHE_MODULE)
    if aot_mod is not None:
        try:
            _patch_cute_aot_cache(aot_mod)
        except Exception:
            pass

    if not any(isinstance(f, _Hd256TmemSyncPatchFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _Hd256TmemSyncPatchFinder())
    return True
