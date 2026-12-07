"""Unified Rich terminal progress bars and throttled non-TTY logging."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
import sys
import threading
import time
from typing import Any

from rich.console import Console
from rich.file_proxy import FileProxy
from rich.markup import escape
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn


_LOG_INTERVAL_SECONDS = 30
_RENDER_INTERVAL_SECONDS = 0.05
_UNSET = object()
_HOOK_LOCK = threading.RLock()
_DEFAULT_LOGGER = logging.getLogger(__name__)

_STAGE_LABELS: dict[str, tuple[str, str]] = {
    'Loading weights': ('加载权重', '权重'),
    'Loading checkpoint shards': ('加载分片', '分片'),
    'Writing model shards': ('写入分片', '分片'),
    'Converting tekken.json to tokenizer.json': ('转换词表', '项'),
}


def _terminal_device(stream: Any) -> str | None:
    try:
        return os.ttyname(stream.fileno())
    except (AttributeError, OSError, ValueError):
        return None


def _terminal_log_handlers(stream: Any, owner_logger: logging.Logger | None):
    device = _terminal_device(stream)
    root = logging.getLogger()
    loggers = [root]
    if owner_logger is not None:
        loggers.append(owner_logger)
    loggers.extend(root.manager.loggerDict.copy().values())
    handlers = {
        handler
        for logger_item in loggers
        if isinstance(logger_item, logging.Logger)
        for handler in logger_item.handlers
    }
    for handler in handlers:
        if not isinstance(handler, logging.StreamHandler) or isinstance(handler, logging.FileHandler):
            continue
        descriptor = getattr(type(handler), 'stream', None)
        if isinstance(descriptor, property) and descriptor.fset is None:
            continue
        target = handler.stream
        if target is stream or (device is not None and _terminal_device(target) == device):
            yield handler, target


def detect_tty_stream(sys_module: Any = None) -> Any:
    module = sys if sys_module is None else sys_module
    return next(
        (
            stream
            for stream in (getattr(module, 'stdout', None), getattr(module, 'stderr', None))
            if stream and stream.isatty()
        ),
        None,
    )


def _format_bytes(value: float) -> str:
    units = ('B', 'KB', 'MB', 'GB', 'TB')
    size = float(max(value, 0.0))
    for suffix in units[:-1]:
        if size < 1024.0:
            return f'{int(size)}B' if suffix == 'B' else f'{size:.1f}{suffix}'
        size /= 1024.0
    return f'{size:.1f}{units[-1]}'


def format_count(
    completed: float,
    total: float | None,
    *,
    unit: str = '',
    unit_scale: bool = False,
    indeterminate: bool = False,
) -> str:
    if indeterminate:
        return '–'
    if unit_scale and unit == 'B':
        if total is not None:
            return f'{_format_bytes(completed)}/{_format_bytes(total)}'
        return _format_bytes(completed)
    if total is not None:
        return f'{int(completed)}/{int(total)}'
    return f'{int(completed)}'


def format_rate(rate: float, unit: str, *, unit_scale: bool = False) -> str:
    if rate <= 0:
        return f'– {unit}/s' if unit else '–/s'
    if unit_scale and unit == 'B':
        return f'{_format_bytes(rate)}/s'
    return f'{rate:.1f} {unit}/s' if unit else f'{rate:.1f}/s'


def format_eta(completed: float, total: float | None, rate: float) -> str:
    if rate > 0 and total is not None:
        return f'{max(total - completed, 0) / rate:.0f}s'
    return '–'


def _format_context(sublabel: str) -> str:
    return f' [cyan]{escape(sublabel)}[/]' if sublabel else ''


def _build_progress(stream: Any, owner_logger: logging.Logger | None) -> tuple[Progress, list[tuple[logging.StreamHandler, Any, FileProxy]]]:
    console = Console(file=stream, highlight=False)
    live = Progress(
        TextColumn('[bold cyan]{task.fields[scope]}[/]{task.fields[context]}'),
        TextColumn('[bold]{task.fields[stage]}[/]'),
        BarColumn(bar_width=None, complete_style='cyan', finished_style='green'),
        TextColumn('{task.fields[count]}'),
        TextColumn('[dim]{task.fields[rate]}[/]'),
        TimeElapsedColumn(),
        TextColumn('[dim]ETA {task.fields[eta]}[/]'),
        console=console,
        transient=True,
        refresh_per_second=4,
        redirect_stdout=False,
        redirect_stderr=False,
    )
    log_streams: list[tuple[logging.StreamHandler, Any, FileProxy]] = []
    # Keep existing terminal log handlers above the live row.
    for handler, target in _terminal_log_handlers(stream, owner_logger):
        proxy = FileProxy(console, target)
        handler.setStream(proxy)
        log_streams.append((handler, target, proxy))
    return live, log_streams


def _restore_log_handlers(log_streams: list[tuple[logging.StreamHandler, Any, FileProxy]]) -> None:
    for handler, target, proxy in reversed(log_streams):
        if handler.stream is proxy:
            try:
                handler.setStream(target)
            except (OSError, ValueError):
                # A closed terminal may reject the flush performed by setStream.
                pass
    log_streams.clear()


class TerminalProgressBar:
    """Single-owner unified Rich progress bar with log-handler proxying."""

    def __init__(self, logger: logging.Logger, *, scope: str, stream: Any = _UNSET) -> None:
        self._logger = logger
        self._scope = scope
        self._stream = detect_tty_stream() if stream is _UNSET else stream
        self._live: Progress | None = None
        self._log_streams: list[tuple[logging.StreamHandler, Any, FileProxy]] = []
        self._task = None

    @property
    def has_tty(self) -> bool:
        return self._stream is not None

    def start_task(
        self,
        *,
        context: str = '',
        stage: str = '',
        total: float | None = None,
        completed: float = 0,
        count: str = '–',
        rate: str = '–',
        eta: str = '–',
        replace_current: bool = True,
    ) -> bool:
        if self._stream is None:
            return False
        try:
            if self._live is None:
                self._live, self._log_streams = _build_progress(self._stream, self._logger)
            if replace_current and self._task is not None:
                self._live.remove_task(self._task)
                self._task = None
            self._task = self._live.add_task(
                '',
                total=total,
                completed=completed,
                scope=escape(self._scope),
                context=_format_context(context),
                stage=escape(stage),
                count=escape(str(count)),
                rate=escape(str(rate)),
                eta=escape(str(eta)),
            )
            self._live.start()
            return True
        except Exception as exc:
            self.close()
            self._stream = None
            self._logger.debug('Terminal progress unavailable (%s)', type(exc).__name__)
            return False

    def update_task(
        self,
        *,
        context: str | None = None,
        stage: str | None = None,
        total: Any = _UNSET,
        completed: float | None = None,
        count: str,
        rate: str,
        eta: str,
        refresh: bool = True,
    ) -> bool:
        if self._stream is None or self._live is None or self._task is None:
            return False
        try:
            fields: dict[str, Any] = {
                'count': escape(str(count)),
                'rate': escape(str(rate)),
                'eta': escape(str(eta)),
            }
            if context is not None:
                fields['context'] = _format_context(context)
            if stage is not None:
                fields['stage'] = escape(stage)
            if total is not _UNSET:
                fields['total'] = total
            if completed is not None:
                fields['completed'] = completed
            self._live.update(self._task, refresh=refresh, **fields)
            return True
        except Exception as exc:
            self.close()
            self._stream = None
            self._logger.debug('Terminal progress update failed (%s)', type(exc).__name__)
            return False

    def close(self) -> None:
        live, self._live = self._live, None
        self._task = None
        try:
            if live is not None:
                live.stop()
        except Exception as exc:
            self._logger.debug('Terminal progress close failed (%s)', type(exc).__name__)
        finally:
            _restore_log_handlers(self._log_streams)


class _SharedTerminalProgress:
    """Thread-safe shared Rich Progress coordinator for concurrent tqdm tasks."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._live: Progress | None = None
        self._log_streams: list[tuple[logging.StreamHandler, Any, FileProxy]] = []
        self._active_tasks: set[Any] = set()
        self._stream: Any = None

    def add_task(
        self,
        owner_logger: logging.Logger,
        *,
        scope: str,
        context: str,
        stage: str,
        total: float | None,
        completed: float,
        count: str,
        rate: str,
        eta: str,
        stream_override: Any = _UNSET,
    ) -> Any:
        with self._lock:
            stream = self._stream
            if self._live is None:
                stream = detect_tty_stream() if stream_override is _UNSET else stream_override
                if stream is None:
                    return None
                try:
                    self._live, self._log_streams = _build_progress(stream, owner_logger)
                    self._live.start()
                    self._stream = stream
                except Exception as exc:
                    self._teardown_locked(owner_logger, exc)
                    return None
            try:
                task_id = self._live.add_task(
                    '',
                    total=total,
                    completed=completed,
                    scope=escape(scope),
                    context=_format_context(context),
                    stage=escape(stage),
                    count=escape(str(count)),
                    rate=escape(str(rate)),
                    eta=escape(str(eta)),
                )
                self._active_tasks.add(task_id)
                return task_id
            except Exception as exc:
                self._teardown_locked(owner_logger, exc)
                return None

    def update_task(
        self,
        owner_logger: logging.Logger,
        task_id: Any,
        *,
        stage: str,
        total: float | None,
        completed: float,
        count: str,
        rate: str,
        eta: str,
        refresh: bool = True,
    ) -> bool:
        with self._lock:
            if self._live is None or task_id not in self._active_tasks:
                return False
            try:
                self._live.update(
                    task_id,
                    total=total,
                    completed=completed,
                    stage=escape(stage),
                    count=escape(str(count)),
                    rate=escape(str(rate)),
                    eta=escape(str(eta)),
                    refresh=refresh,
                )
                return True
            except Exception as exc:
                self._teardown_locked(owner_logger, exc)
                return False

    def remove_task(self, owner_logger: logging.Logger, task_id: Any) -> None:
        with self._lock:
            if task_id is None:
                return
            self._active_tasks.discard(task_id)
            live = self._live
            if live is not None:
                try:
                    live.remove_task(task_id)
                except Exception:
                    pass
            if not self._active_tasks:
                self._stop_locked(owner_logger)

    def _teardown_locked(self, owner_logger: logging.Logger, exc: Exception) -> None:
        owner_logger.debug('Terminal progress unavailable (%s)', type(exc).__name__)
        self._active_tasks.clear()
        self._stop_locked(owner_logger)

    def _stop_locked(self, owner_logger: logging.Logger) -> None:
        live, self._live = self._live, None
        self._stream = None
        try:
            if live is not None:
                live.stop()
        except Exception as exc:
            owner_logger.debug('Terminal progress close failed (%s)', type(exc).__name__)
        finally:
            _restore_log_handlers(self._log_streams)


_SHARED_PROGRESS = _SharedTerminalProgress()


class UnifiedTqdm:
    """tqdm-compatible wrapper that renders with the unified Rich progress style."""

    _lock = threading.RLock()

    def __init__(
        self,
        iterable: Any = None,
        desc: str | None = None,
        total: int | float | None = None,
        leave: bool = True,
        file: Any = None,
        ncols: int | None = None,
        mininterval: float = 0.1,
        maxinterval: float = 10.0,
        miniters: int | None = None,
        ascii: Any = None,
        disable: bool | None = False,
        unit: str = 'it',
        unit_scale: bool | int | float = False,
        dynamic_ncols: bool = False,
        smoothing: float = 0.3,
        bar_format: str | None = None,
        initial: int | float = 0,
        position: int | None = None,
        postfix: Any = None,
        unit_divisor: int = 1000,
        write_bytes: bool | None = None,
        lock_args: Any = None,
        nrows: int | None = None,
        colour: str | None = None,
        delay: float = 0,
        gui: bool = False,
        *,
        scope: str = '后端任务',
        context: str = '',
        logger: logging.Logger | None = None,
        unit_override: str | None = None,
        stream: Any = _UNSET,
        **_extra: Any,
    ) -> None:
        del leave, file, ncols, mininterval, maxinterval, miniters, ascii, dynamic_ncols
        del smoothing, bar_format, position, unit_divisor, write_bytes, lock_args, nrows, colour, delay, gui
        if total is None and iterable is not None:
            try:
                total = len(iterable)
            except (TypeError, AttributeError):
                total = None
        self._iterable = iterable
        self.desc = desc or ''
        self.total = total
        self.n = initial
        self._initial = initial
        self.disable = bool(disable)
        self.unit = unit or 'it'
        self.unit_scale = bool(unit_scale)
        self._postfix = '' if postfix is None else str(postfix)
        self._scope = scope
        self._context = context
        self._logger = logger or _DEFAULT_LOGGER
        self._unit_override = unit_override
        self._stream = stream
        self._started_at = time.monotonic()
        self._last_render_at = 0.0
        self._last_log_at = 0.0
        self._logged_start = False
        self._logged_done = False
        self._closed = False
        self._task_id: Any = None
        if not self.disable:
            self._start()

    @classmethod
    def get_lock(cls) -> threading.RLock:
        return cls._lock

    @classmethod
    def set_lock(cls, lock: Any) -> None:
        cls._lock = lock

    @classmethod
    def write(cls, s: str, file: Any = None, end: str = '\n', nolock: bool = False) -> None:
        del nolock
        target = file if file is not None else sys.stdout
        target.write(f'{s}{end}')
        target.flush()

    def _stage_and_unit(self) -> tuple[str, str]:
        raw_desc = (self.desc or '').strip()
        if raw_desc in _STAGE_LABELS:
            stage, mapped_unit = _STAGE_LABELS[raw_desc]
        else:
            stage = raw_desc or '处理中'
            mapped_unit = '项' if self.unit == 'it' else str(self.unit)
        if self._unit_override is not None:
            mapped_unit = self._unit_override
        if self._postfix:
            stage = f'{stage} ({self._postfix})'
        return stage, mapped_unit

    def _metrics(self) -> tuple[str, str, str, str]:
        stage, unit_label = self._stage_and_unit()
        now = time.monotonic()
        elapsed = max(now - self._started_at, 0.001)
        progressed = max(self.n - self._initial, 0)
        rate = progressed / elapsed if progressed > 0 else 0.0
        count = format_count(
            self.n,
            self.total,
            unit=self.unit,
            unit_scale=self.unit_scale,
            indeterminate=self.total is None and self.n == 0,
        )
        rate_text = format_rate(rate, unit_label, unit_scale=self.unit_scale)
        eta = format_eta(self.n, self.total, rate)
        return stage, count, rate_text, eta

    def _start(self) -> None:
        stage, count, rate_text, eta = self._metrics()
        self._task_id = _SHARED_PROGRESS.add_task(
            self._logger,
            scope=self._scope,
            context=self._context,
            stage=stage,
            total=self.total,
            completed=self.n,
            count=count,
            rate=rate_text,
            eta=eta,
            stream_override=self._stream,
        )
        now = time.monotonic()
        if self._task_id is not None:
            self._last_render_at = now
            return
        self._emit_log(stage, count, rate_text, eta, now)
        self._logged_start = True

    def _emit_log(self, stage: str, count: str, rate_text: str, eta: str, now: float) -> None:
        prefix = f'{self._scope} · {self._context}' if self._context else self._scope
        self._logger.info('%s · %s %s · %s · 预计 %s', prefix, stage, count, rate_text, eta)
        self._last_log_at = now

    def _sync(self, *, force: bool = False) -> None:
        if self.disable or self._closed:
            return
        now = time.monotonic()
        is_complete = self.total is not None and self.n >= self.total
        if self._task_id is not None:
            if not force and not is_complete and (now - self._last_render_at) < _RENDER_INTERVAL_SECONDS:
                return
            stage, count, rate_text, eta = self._metrics()
            updated = _SHARED_PROGRESS.update_task(
                self._logger,
                self._task_id,
                stage=stage,
                total=self.total,
                completed=self.n,
                count=count,
                rate=rate_text,
                eta=eta,
                refresh=True,
            )
            if updated:
                self._last_render_at = now
                return
            self._task_id = None
        if not self._logged_start or (is_complete and not self._logged_done) or (now - self._last_log_at) >= _LOG_INTERVAL_SECONDS:
            stage, count, rate_text, eta = self._metrics()
            self._emit_log(stage, count, rate_text, eta, now)
            self._logged_start = True
            if is_complete:
                self._logged_done = True

    def __iter__(self):
        if self._iterable is None:
            return
        try:
            for item in self._iterable:
                yield item
                self.update(1)
        finally:
            self.close()

    def __enter__(self) -> UnifiedTqdm:
        return self

    def __exit__(self, _exc_type: Any, _exc_value: Any, _traceback: Any) -> None:
        self.close()

    def update(self, n: int | float = 1) -> None:
        if self.disable or self._closed:
            return
        self.n += n
        self._sync()

    def refresh(self, nolock: bool = False, lock_args: Any = None) -> None:
        del nolock, lock_args
        self._sync(force=True)

    def display(self, msg: str | None = None, pos: int | None = None) -> None:
        del msg, pos
        self._sync(force=True)

    def clear(self, nolock: bool = False) -> None:
        del nolock

    def reset(self, total: int | float | None = None) -> None:
        if total is not None:
            self.total = total
        self.n = 0
        self._initial = 0
        self._started_at = time.monotonic()
        self._sync(force=True)

    def set_description(self, desc: str | None = None, refresh: bool = True) -> None:
        self.desc = desc or ''
        if refresh:
            self._sync(force=True)

    def set_description_str(self, desc: str | None = None, refresh: bool = True) -> None:
        self.set_description(desc, refresh=refresh)

    def set_postfix(self, ordered_dict: dict[str, Any] | None = None, refresh: bool = True, **kwargs: Any) -> None:
        items: dict[str, Any] = {}
        if ordered_dict:
            items.update(ordered_dict)
        items.update(kwargs)
        self._postfix = ', '.join(f'{key}={value}' for key, value in items.items())
        if refresh:
            self._sync(force=True)

    def set_postfix_str(self, s: str = '', refresh: bool = True) -> None:
        self._postfix = s or ''
        if refresh:
            self._sync(force=True)

    def close(self) -> None:
        if self._closed:
            return
        if not self.disable:
            self._sync(force=True)
        self._closed = True
        task_id, self._task_id = self._task_id, None
        if task_id is not None:
            _SHARED_PROGRESS.remove_task(self._logger, task_id)


def make_unified_tqdm_class(
    *,
    scope: str,
    context: str = '',
    logger: logging.Logger | None = None,
    unit: str | None = None,
    stream: Any = _UNSET,
) -> type[UnifiedTqdm]:
    """Return a tqdm-compatible subclass bound to a unified scope and logger."""

    class _BoundUnifiedTqdm(UnifiedTqdm):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault('scope', scope)
            kwargs.setdefault('context', context)
            if logger is not None:
                kwargs.setdefault('logger', logger)
            if unit is not None:
                kwargs.setdefault('unit_override', unit)
            if stream is not _UNSET:
                kwargs.setdefault('stream', stream)
            super().__init__(*args, **kwargs)

    return _BoundUnifiedTqdm


@contextmanager
def transformers_progress_hook(
    *,
    scope: str,
    context: str = '',
    logger: logging.Logger | None = None,
    unit: str | None = None,
    stream: Any = _UNSET,
):
    """Route transformers.utils.logging.tqdm through the unified Rich progress bar."""
    try:
        from transformers.utils import logging as transformers_logging
    except Exception:
        yield
        return

    set_tqdm_hook = getattr(transformers_logging, 'set_tqdm_hook', None)
    empty_tqdm = getattr(transformers_logging, 'EmptyTqdm', None)
    if not callable(set_tqdm_hook):
        yield
        return

    bars: list[UnifiedTqdm] = []
    bars_lock = threading.Lock()

    def _hook(factory: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        if (empty_tqdm is not None and factory is empty_tqdm) or kwargs.get('disable'):
            return factory(*args, **kwargs)
        bar = UnifiedTqdm(
            *args,
            scope=scope,
            context=context,
            logger=logger,
            unit_override=unit,
            stream=stream,
            **kwargs,
        )
        with bars_lock:
            bars.append(bar)
        return bar

    with _HOOK_LOCK:
        previous_hook = set_tqdm_hook(_hook)
        try:
            yield
        finally:
            with bars_lock:
                tracked = list(bars)
                bars.clear()
            for bar in tracked:
                bar.close()
            set_tqdm_hook(previous_hook)
