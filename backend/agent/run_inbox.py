"""Ordered per-endpoint readiness queue shared by Agent Mailbox and async tools.

Coordinates waiting, claiming, acknowledgement, and bounded abort polling
without running model, Hub, network, or join operations while holding the lock.
"""
from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from typing import Callable


WAIT_POLL_SECONDS: float = 0.1


@dataclass(frozen=True)
class ReadyItem:
    """Single ordered delivery item tracked by a RunInbox."""

    seq: int
    kind: str
    payload: object
    ordinary: bool = False


class RunInbox:
    """Thread-safe ordered inbox supporting claim/ack delivery and shared waits."""

    def __init__(
        self,
        lock: threading.RLock | None = None,
        *,
        has_active_work_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._lock: threading.RLock = lock if lock is not None else threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._queued: deque[ReadyItem] = deque()
        self._claimed: dict[int, ReadyItem] = {}
        self._seq_counter: int = 0
        self._active_work_count: int = 0
        self._has_active_work_fn = has_active_work_fn
        self._closed: bool = False

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def condition(self) -> threading.Condition:
        return self._condition

    def publish(self, kind: str, payload: object, *, ordinary: bool = False) -> int:
        """Allocate a monotonic receive sequence, enqueue an item, and wake waiters."""
        with self._condition:
            self._seq_counter += 1
            seq = self._seq_counter
            self._queued.append(
                ReadyItem(seq=seq, kind=kind, payload=payload, ordinary=ordinary)
            )
            self._condition.notify_all()
            return seq

    def publish_with_seq(
        self,
        kind: str,
        payload_factory: Callable[[int], object],
        *,
        ordinary: bool = False,
    ) -> tuple[int, object]:
        """Atomically allocate seq, construct payload(seq), enqueue, and wake waiters."""
        with self._condition:
            seq = self._seq_counter + 1
            payload = payload_factory(seq)
            self._seq_counter = seq
            self._queued.append(
                ReadyItem(seq=seq, kind=kind, payload=payload, ordinary=ordinary)
            )
            self._condition.notify_all()
            return seq, payload

    def take_ready(self) -> tuple[ReadyItem, ...]:
        """Claim all queued items and return all unacknowledged items in seq order."""
        with self._lock:
            while self._queued:
                item = self._queued.popleft()
                self._claimed[item.seq] = item
            if not self._claimed:
                return ()
            return tuple(self._claimed[seq] for seq in sorted(self._claimed))

    def ack(self, seq: int) -> None:
        """Acknowledge a claimed item by sequence number and notify waiters."""
        with self._condition:
            self._claimed.pop(seq, None)
            self._condition.notify_all()

    def has_pending(self, *, kind: str | None = None) -> bool:
        """Return True if any queued or claimed item matches optional kind."""
        with self._lock:
            if kind is None:
                return bool(self._queued or self._claimed)
            return any(item.kind == kind for item in self._claimed.values()) or any(
                item.kind == kind for item in self._queued
            )

    def pending_count(
        self,
        *,
        kind: str | None = None,
        ordinary_only: bool = False,
    ) -> int:
        """Count queued and claimed items matching the optional filters."""
        with self._lock:
            count = 0
            for item in self._claimed.values():
                if (kind is None or item.kind == kind) and (
                    not ordinary_only or item.ordinary
                ):
                    count += 1
            for item in self._queued:
                if (kind is None or item.kind == kind) and (
                    not ordinary_only or item.ordinary
                ):
                    count += 1
            return count

    def drain_unacked_ordinary(self) -> list[ReadyItem]:
        """Remove and return all ordinary items from claimed and queued storage in seq order."""
        with self._condition:
            drained: list[ReadyItem] = []
            for seq in sorted(list(self._claimed)):
                item = self._claimed[seq]
                if item.ordinary:
                    drained.append(self._claimed.pop(seq))
            remaining_queued: deque[ReadyItem] = deque()
            while self._queued:
                item = self._queued.popleft()
                if item.ordinary:
                    drained.append(item)
                else:
                    remaining_queued.append(item)
            self._queued = remaining_queued
            drained.sort(key=lambda item: item.seq)
            self._condition.notify_all()
            return drained

    def take_by_kind(self, kind: str) -> list[ReadyItem]:
        """Remove and return claimed and queued items of the given kind in seq order."""
        with self._condition:
            matched: list[ReadyItem] = []
            for seq in sorted(list(self._claimed)):
                item = self._claimed[seq]
                if item.kind == kind:
                    matched.append(self._claimed.pop(seq))
            remaining: deque[ReadyItem] = deque()
            while self._queued:
                item = self._queued.popleft()
                if item.kind == kind:
                    matched.append(item)
                else:
                    remaining.append(item)
            self._queued = remaining
            matched.sort(key=lambda item: item.seq)
            if matched:
                self._condition.notify_all()
            return matched

    def begin_work(self) -> None:
        """Increment local active background work counter."""
        with self._condition:
            self._active_work_count += 1

    def end_work(self) -> None:
        """Decrement local active background work counter (clamped at 0) and wake waiters."""
        with self._condition:
            if self._active_work_count > 0:
                self._active_work_count -= 1
            self._condition.notify_all()

    def has_active_work(self) -> bool:
        """Return True if local active work or external active-work predicate is active."""
        with self._lock:
            if self._active_work_count > 0:
                return True
            if self._has_active_work_fn is not None:
                return bool(self._has_active_work_fn())
            return False

    def wake(self) -> None:
        """Wake all threads currently waiting on this inbox."""
        with self._condition:
            self._condition.notify_all()

    def close(self) -> None:
        """Mark the inbox closed and wake all waiters."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def wait(
        self,
        check_abort: Callable[[], bool] | None = None,
        poll_interval: float = WAIT_POLL_SECONDS,
    ) -> None:
        """Wait until an item is ready, active work ends, inbox closes, or abort triggers."""
        interval = max(0.001, float(poll_interval))
        while True:
            if check_abort is not None and check_abort():
                return
            with self._condition:
                if (
                    self._closed
                    or self._queued
                    or self._claimed
                    or not self.has_active_work()
                ):
                    return
                self._condition.wait(timeout=interval)
