"""Opt-in SGLang startup hooks (hang diagnostics & runtime kernel patches).

Loaded via ``PYTHONPATH`` by ``scripts/1_A_start_sglang.sh`` without modifying
third-party ``.sglang`` packages:
- ``LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS=1``: enables ptrace attach,
  faulthandler + py-spy --native stack dumps, and soft-watchdog init skip.
- ``LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX=1``: patches SGLang's
  SM100/SM110 hd=256 2-CTA FMHA kernel to cluster-sync before 2-CTA TMEM alloc.
"""

from __future__ import annotations

import ctypes
import faulthandler
import importlib.abc
import importlib.util
import os
import sys
from types import ModuleType
from typing import Any, Callable, Optional

# Preserve standard Debian/Ubuntu sitecustomize behavior when available.
try:
    import apport_python_hook  # type: ignore[import-not-found]
except Exception:
    pass
else:
    try:
        apport_python_hook.install()
    except Exception:
        pass

_DIAG_ENV = "LLM_DEPLOYMENT_SGLANG_HANG_DIAGNOSTICS"
_SKIP_INIT_ENV = "LLM_DEPLOYMENT_SGLANG_SOFT_WATCHDOG_SKIP_INIT"
_HD256_PATCH_ENV = "LLM_DEPLOYMENT_SGLANG_HD256_2CTA_TMEM_SYNC_FIX"
_PR_SET_PTRACER = 0x59616D61
_PR_SET_PTRACER_ANY = ctypes.c_ulong(-1)


def _allow_pyspy_attach() -> bool:
    """Permit same-user ptrace under Linux Yama ptrace_scope=1 without sudo."""
    if sys.platform != "linux":
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_PTRACER, _PR_SET_PTRACER_ANY, 0, 0, 0) == 0
    except Exception:
        return False


def _ensure_venv_bin_on_path() -> None:
    """Ensure the active interpreter's bin dir (containing py-spy) is on PATH."""
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    if not exe_dir:
        return
    current_path = os.environ.get("PATH", "")
    parts = current_path.split(os.pathsep) if current_path else []
    if exe_dir not in parts:
        os.environ["PATH"] = (
            f"{exe_dir}{os.pathsep}{current_path}" if current_path else exe_dir
        )


def _dump_faulthandler_and_env(context: str) -> None:
    """Dump all Python thread stacks in-process before external py-spy runs."""
    try:
        stream = sys.stderr
        header = (
            f"\n=== [LLM-Deployment Hang Diagnostics] {context} "
            f"(pid={os.getpid()}) ===\n"
        )
        stream.write(header)
        if os.environ.get("CUDA_ENABLE_USER_TRIGGERED_COREDUMP") == "1":
            stream.write(
                "[LLM-Deployment Hang Diagnostics] "
                f"CUDA_COREDUMP_FILE={os.environ.get('CUDA_COREDUMP_FILE', '<default>')} "
                f"CUDA_COREDUMP_PIPE={os.environ.get('CUDA_COREDUMP_PIPE', '<default>')}\n"
            )
        stream.flush()
        faulthandler.dump_traceback(file=stream, all_threads=True)
        stream.write("=== [LLM-Deployment Hang Diagnostics] end faulthandler dump ===\n")
        stream.flush()
    except BaseException:
        # Never interfere with SGLang's own crash / SIGQUIT handling.
        pass


def _wrap_pyspy_dump_schedulers(orig_fn: Callable[..., Any]) -> Callable[..., Any]:
    if getattr(orig_fn, "_llm_deployment_diag_patched", False):
        return orig_fn

    def _wrapped_pyspy_dump_schedulers(*args: Any, **kwargs: Any) -> Any:
        scheduler_only = kwargs.get("scheduler_only", args[0] if args else False)
        _allow_pyspy_attach()
        _ensure_venv_bin_on_path()
        _dump_faulthandler_and_env(
            f"pyspy_dump_schedulers(scheduler_only={scheduler_only})"
        )
        return orig_fn(*args, **kwargs)

    setattr(_wrapped_pyspy_dump_schedulers, "_llm_deployment_diag_patched", True)
    setattr(_wrapped_pyspy_dump_schedulers, "_llm_deployment_orig", orig_fn)
    return _wrapped_pyspy_dump_schedulers


def _patch_cudacore_pyspy_utils(module: ModuleType) -> None:
    orig_fn = getattr(module, "pyspy_dump_schedulers", None)
    if callable(orig_fn):
        module.pyspy_dump_schedulers = _wrap_pyspy_dump_schedulers(orig_fn)  # type: ignore[attr-defined]


def _patch_watchdog(module: ModuleType) -> None:
    orig_fn = getattr(module, "pyspy_dump_schedulers", None)
    if callable(orig_fn):
        module.pyspy_dump_schedulers = _wrap_pyspy_dump_schedulers(orig_fn)  # type: ignore[attr-defined]


def _patch_invariant_checker(module: ModuleType) -> None:
    if os.environ.get(_SKIP_INIT_ENV) != "1":
        return
    orig_create = getattr(module, "create_scheduler_watchdog", None)
    if not callable(orig_create) or getattr(
        orig_create, "_llm_deployment_diag_patched", False
    ):
        return

    def _wrapped_create_scheduler_watchdog(
        scheduler: Any, watchdog_timeout: float, soft: bool = False
    ) -> Any:
        wd = orig_create(scheduler, watchdog_timeout=watchdog_timeout, soft=soft)
        if soft and hasattr(wd, "is_active") and callable(wd.is_active):
            orig_is_active = wd.is_active
            wd.is_active = lambda: (
                not getattr(scheduler, "is_initializing", False)
            ) and orig_is_active()
        return wd

    setattr(_wrapped_create_scheduler_watchdog, "_llm_deployment_diag_patched", True)
    setattr(_wrapped_create_scheduler_watchdog, "_llm_deployment_orig", orig_create)
    module.create_scheduler_watchdog = _wrapped_create_scheduler_watchdog  # type: ignore[attr-defined]


_MODULE_HOOKS: dict[str, Callable[[ModuleType], None]] = {
    "sglang.srt.utils.cudacore_pyspy_dump_utils": _patch_cudacore_pyspy_utils,
    "sglang.srt.utils.watchdog": _patch_watchdog,
    "sglang.srt.managers.scheduler_components.invariant_checker": _patch_invariant_checker,
}


class _PostImportLoaderWrapper(importlib.abc.Loader):
    def __init__(
        self, orig_loader: Any, hook: Callable[[ModuleType], None]
    ) -> None:
        self._loader = orig_loader
        self._hook = hook

    def create_module(self, spec: Any) -> Optional[ModuleType]:
        create = getattr(self._loader, "create_module", None)
        if callable(create):
            return create(spec)
        return None

    def exec_module(self, module: ModuleType) -> None:
        self._loader.exec_module(module)
        try:
            self._hook(module)
        except Exception as exc:
            try:
                sys.stderr.write(
                    f"[LLM-Deployment Hang Diagnostics] hook failed for "
                    f"{getattr(module, '__name__', '<unknown>')}: {exc}\n"
                )
                sys.stderr.flush()
            except Exception:
                pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self._loader, name)


class _PostImportHookFinder(importlib.abc.MetaPathFinder):
    def __init__(self, hooks: dict[str, Callable[[ModuleType], None]]) -> None:
        self._hooks = hooks
        self._in_progress: set[str] = set()

    def find_spec(
        self,
        fullname: str,
        path: Any,
        target: Optional[ModuleType] = None,
    ) -> Any:
        hook = self._hooks.get(fullname)
        if hook is None or fullname in self._in_progress:
            return None
        self._in_progress.add(fullname)
        try:
            spec = None
            for finder in list(sys.meta_path):
                if finder is self or not hasattr(finder, "find_spec"):
                    continue
                spec = finder.find_spec(fullname, path, target)
                if spec is not None:
                    break
            if spec is None or spec.loader is None:
                return spec
            if not isinstance(spec.loader, _PostImportLoaderWrapper):
                spec.loader = _PostImportLoaderWrapper(spec.loader, hook)
            return spec
        finally:
            self._in_progress.discard(fullname)


def install_hang_diagnostics() -> bool:
    """Install ptrace unlock + lazy SGLang watchdog hooks when opt-in env is set."""
    if os.environ.get(_DIAG_ENV) != "1":
        return False

    _allow_pyspy_attach()
    _ensure_venv_bin_on_path()

    # Patch any target modules that were already imported.
    for mod_name, hook in _MODULE_HOOKS.items():
        mod = sys.modules.get(mod_name)
        if mod is not None:
            try:
                hook(mod)
            except Exception:
                pass

    # Avoid installing duplicate finders.
    if not any(isinstance(f, _PostImportHookFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _PostImportHookFinder(_MODULE_HOOKS))
    return True


def install_hd256_tmem_sync_patch() -> bool:
    """Install the hd=256 2-CTA TMEM cluster-sync patch when opt-in env is set."""
    if os.environ.get(_HD256_PATCH_ENV) != "1":
        return False
    patch_file = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "hd256_2cta_tmem_sync_patch.py",
    )
    if not os.path.isfile(patch_file):
        return False
    mod_name = "hd256_2cta_tmem_sync_patch"
    mod = sys.modules.get(mod_name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(mod_name, patch_file)
        if spec is None or spec.loader is None:
            return False
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
    return bool(mod.install_hd256_tmem_sync_patch())


try:
    install_hang_diagnostics()
except Exception:
    pass

try:
    install_hd256_tmem_sync_patch()
except Exception:
    pass
