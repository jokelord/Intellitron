"""Terminal progress scoped to one background local-memory sync."""
import sys
import time

from backend.utils.terminal_progress import (
    _LOG_INTERVAL_SECONDS,
    _terminal_device,
    _terminal_log_handlers,
    TerminalProgressBar,
    detect_tty_stream,
    format_count,
    format_eta,
    format_rate,
)

__all__ = ['IndexProgress', '_terminal_device', '_terminal_log_handlers']

_STAGES = {'splitting': '切分文本', 'encoding': '向量编码', 'writing': '写入索引'}


class IndexProgress:
    def __init__(self, logger, file_count):
        self._logger = logger
        self._file_count = file_count
        self._bar = TerminalProgressBar(logger, scope='本地记忆', stream=detect_tty_stream(sys))
        self._encoding_started = 0.0
        self._last_log = 0.0

    def update(self, file_number, step):
        now = time.monotonic()
        stage = _STAGES[step.stage]
        indeterminate = step.stage == 'splitting'
        count = format_count(step.completed, step.total, indeterminate=indeterminate)
        if step.stage == 'encoding' and step.completed == 0:
            self._encoding_started = now
        rate = step.completed / max(now - self._encoding_started, .001) if step.completed else 0.0
        eta = format_eta(step.completed, None if indeterminate else step.total, rate)
        rate_text = format_rate(rate, '块')
        if self._bar.has_tty:
            if step.stage == 'splitting':
                ok = self._bar.start_task(
                    context=f'{file_number}/{self._file_count}',
                    stage=stage,
                    total=None,
                    completed=0,
                    count=count,
                    rate=rate_text,
                    eta=eta,
                )
            else:
                ok = self._bar.update_task(
                    stage=stage,
                    total=step.total,
                    completed=step.completed,
                    count=count,
                    rate=rate_text,
                    eta=eta,
                    refresh=True,
                )
            if ok:
                return
        if step.completed == 0 or step.stage == 'writing' or now - self._last_log >= _LOG_INTERVAL_SECONDS:
            self._logger.info('本地记忆 · 文件 %d/%d · %s %s · %s · 预计 %s',
                              file_number, self._file_count, stage, count, rate_text, eta)
            self._last_log = now

    def close(self):
        self._bar.close()
