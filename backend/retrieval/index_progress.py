"""Terminal progress scoped to one background local-memory sync."""
import logging
import os
import sys
import time

from rich.console import Console
from rich.file_proxy import FileProxy
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn


_STAGES = {'splitting': '切分文本', 'encoding': '向量编码', 'writing': '写入索引'}
_LOG_INTERVAL_SECONDS = 30


def _terminal_device(stream):
    try:
        return os.ttyname(stream.fileno())
    except (AttributeError, OSError, ValueError):
        return None


def _terminal_log_handlers(stream, startup_logger):
    device = _terminal_device(stream)
    root = logging.getLogger()
    loggers = [root, startup_logger, *root.manager.loggerDict.copy().values()]
    handlers = {handler for logger in loggers if isinstance(logger, logging.Logger)
                for handler in logger.handlers}
    for handler in handlers:
        if not isinstance(handler, logging.StreamHandler) or isinstance(handler, logging.FileHandler):
            continue
        descriptor = getattr(type(handler), 'stream', None)
        if isinstance(descriptor, property) and descriptor.fset is None:
            continue
        target = handler.stream
        if target is stream or (device is not None and _terminal_device(target) == device):
            yield handler, target


class IndexProgress:
    def __init__(self, logger, file_count):
        self._logger = logger
        self._file_count = file_count
        self._live = None
        self._log_streams = []
        self._task = None
        self._encoding_started = 0.0
        self._last_log = 0.0
        self._stream = next((stream for stream in (sys.stdout, sys.stderr) if stream and stream.isatty()), None)

    def update(self, file_number, step):
        now = time.monotonic()
        stage = _STAGES[step.stage]
        count = f'{step.completed}/{step.total}' if step.stage != 'splitting' else '–'
        if step.stage == 'encoding' and step.completed == 0:
            self._encoding_started = now
        rate = step.completed / max(now - self._encoding_started, .001) if step.completed else 0
        eta = f'{(step.total - step.completed) / rate:.0f}s' if rate else '–'
        rate_text = f'{rate:.1f} 块/s' if rate else '– 块/s'
        if self._stream is not None:
            try:
                self._update_terminal(file_number, step, dict(stage=stage, count=count, rate=rate_text, eta=eta))
            except Exception as exc:
                self.close()
                self._stream = None
                self._logger.debug('Local memory terminal progress unavailable (%s)', type(exc).__name__)
            else:
                return
        if step.completed == 0 or step.stage == 'writing' or now - self._last_log >= _LOG_INTERVAL_SECONDS:
            self._logger.info('本地记忆 · 文件 %d/%d · %s %s · %s · 预计 %s',
                              file_number, self._file_count, stage, count, rate_text, eta)
            self._last_log = now

    def _update_terminal(self, file_number, step, fields):
        if self._live is None:
            console = Console(file=self._stream, highlight=False)
            self._live = Progress(
                TextColumn('[bold cyan]本地记忆[/] [cyan]{task.fields[file]}[/]'),
                TextColumn('[bold]{task.fields[stage]}[/]'),
                BarColumn(bar_width=None, complete_style='cyan', finished_style='green'),
                TextColumn('{task.fields[count]}'),
                TextColumn('[dim]{task.fields[rate]}[/]'),
                TimeElapsedColumn(),
                TextColumn('[dim]ETA {task.fields[eta]}[/]'),
                console=console,
                transient=True, refresh_per_second=4, redirect_stdout=False, redirect_stderr=False,
            )
            # Keep existing terminal log handlers above the live row.
            for handler, target in _terminal_log_handlers(self._stream, self._logger):
                proxy = FileProxy(console, target)
                handler.setStream(proxy)
                self._log_streams.append((handler, target, proxy))
        if step.stage == 'splitting':
            if self._task is not None:
                self._live.remove_task(self._task)
            self._task = self._live.add_task('', total=None, file=f'{file_number}/{self._file_count}', **fields)
            self._live.start()
        else:
            self._live.update(self._task, total=step.total, completed=step.completed,
                              refresh=True, **fields)

    def close(self):
        live, self._live = self._live, None
        try:
            if live is not None:
                live.stop()
        except Exception as exc:
            self._logger.debug('Local memory terminal progress close failed (%s)', type(exc).__name__)
        finally:
            for handler, target, proxy in reversed(self._log_streams):
                if handler.stream is proxy:
                    try:
                        handler.setStream(target)
                    except (OSError, ValueError):
                        # A closed terminal may reject the flush performed by setStream.
                        pass
            self._log_streams.clear()
