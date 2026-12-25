"""Async FIFO render concurrency queue for FFmpeg jobs."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable

logger = logging.getLogger(__name__)

QueueWaitCallback = Callable[[int], Any | Awaitable[Any]]


async def _invoke_wait_callback(callback: QueueWaitCallback | None, position: int) -> None:
    if callback is None:
        return
    try:
        result = callback(position)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:
        logger.debug("Queue wait callback failed (pos=%d): %s", position, exc)


@dataclass
class _QueueEntry:
    job_id: str
    event: asyncio.Event


class RenderQueue:
    """
    Async FIFO render queue backed by a semaphore and lock.

    Guarantees at most ``max_concurrent_renders`` jobs execute simultaneously,
    waking waiting jobs strictly in FIFO order and always releasing slots in
    a ``finally`` block (including on error or cancellation).
    """

    def __init__(self, max_concurrent_renders: int = 1) -> None:
        if max_concurrent_renders < 1:
            raise ValueError("max_concurrent_renders must be >= 1")
        self._max_concurrent = max_concurrent_renders
        self._semaphore = asyncio.Semaphore(max_concurrent_renders)
        self._lock = asyncio.Lock()
        self._active: list[str] = []
        self._waiting: deque[_QueueEntry] = deque()

    @property
    def max_concurrent_renders(self) -> int:
        return self._max_concurrent

    @property
    def active_jobs(self) -> list[str]:
        return list(self._active)

    @property
    def waiting_jobs(self) -> list[str]:
        return [entry.job_id for entry in self._waiting]

    @property
    def queue_size(self) -> int:
        return len(self._waiting)

    def get_status(self) -> dict[str, Any]:
        return {
            "max_concurrent_renders": self._max_concurrent,
            "active_jobs": self.active_jobs,
            "waiting_jobs": self.waiting_jobs,
            "queue_size": self.queue_size,
        }

    @asynccontextmanager
    async def slot(
        self,
        job_id: int | str,
        on_wait: QueueWaitCallback | None = None,
    ) -> AsyncIterator[None]:
        """Acquire a FIFO render slot for ``job_id`` and release it on exit."""
        jid = str(job_id)
        entry: _QueueEntry | None = None
        wait_position: int | None = None

        async with self._lock:
            if len(self._active) < self._max_concurrent and not self._waiting:
                self._active.append(jid)
                await self._semaphore.acquire()
                acquired = True
            else:
                entry = _QueueEntry(job_id=jid, event=asyncio.Event())
                self._waiting.append(entry)
                wait_position = len(self._waiting)
                acquired = False

        if not acquired and entry is not None:
            logger.info(
                "Render job %s queued at position %d (active=%s)",
                jid,
                wait_position,
                self._active,
            )
            await _invoke_wait_callback(on_wait, wait_position or 1)
            try:
                await entry.event.wait()
            except BaseException:
                # If cancelled before being promoted to active, remove from queue.
                # If already promoted to active, hand off the acquired slot cleanly.
                should_release = False
                async with self._lock:
                    try:
                        self._waiting.remove(entry)
                    except ValueError:
                        if jid in self._active:
                            self._active.remove(jid)
                            should_release = True
                if should_release:
                    await self._release_and_promote()
                raise

        try:
            logger.info("Render job %s acquired slot (active=%s)", jid, self._active)
            yield
        finally:
            async with self._lock:
                if jid in self._active:
                    self._active.remove(jid)
            await self._release_and_promote()

    async def _release_and_promote(self) -> None:
        """Release the semaphore slot and immediately promote the next FIFO waiter."""
        next_entry: _QueueEntry | None = None
        async with self._lock:
            if self._waiting and len(self._active) < self._max_concurrent:
                next_entry = self._waiting.popleft()
                self._active.append(next_entry.job_id)
                next_entry.event.set()
            else:
                self._semaphore.release()
        if next_entry is not None:
            logger.info("Promoted queued render job %s to active slot", next_entry.job_id)

    async def run(
        self,
        job_id: int | str,
        coro_factory: Callable[[], Awaitable[Any]],
        on_wait: QueueWaitCallback | None = None,
    ) -> Any:
        """Run ``coro_factory()`` once a FIFO render slot is available."""
        async with self.slot(job_id, on_wait=on_wait):
            return await coro_factory()


default_render_queue = RenderQueue(max_concurrent_renders=1)
