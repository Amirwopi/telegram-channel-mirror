"""Bounded in-memory log ring buffer with real-time async fanout for SSE streaming."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from typing import Deque, Dict, List, Optional, Set


@dataclass(frozen=True)
class LogEntry:
    seq: int
    timestamp: float
    level: str
    logger: str
    message: str

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


class LogHub(logging.Handler):
    """Thread-safe logging handler that keeps recent logs and broadcasts to async subscribers."""

    def __init__(self, max_entries: int = 1000, max_subscribers: int = 32) -> None:
        super().__init__()
        self._max_entries = max_entries
        self._max_subscribers = max_subscribers
        self._entries: Deque[LogEntry] = deque(maxlen=max_entries)
        self._seq = 0
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._subscribers: Set[asyncio.Queue[LogEntry]] = set()

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Bind the running asyncio loop used to notify SSE subscribers safely."""
        with self._lock:
            self._loop = loop

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record) if self.formatter else record.getMessage()
            with self._lock:
                self._seq += 1
                entry = LogEntry(
                    seq=self._seq,
                    timestamp=record.created or time.time(),
                    level=record.levelname,
                    logger=record.name,
                    message=msg,
                )
                self._entries.append(entry)
                loop = self._loop
                subscribers = tuple(self._subscribers)

            if loop and not loop.is_closed() and subscribers:
                loop.call_soon_threadsafe(self._fanout, subscribers, entry)
        except Exception:
            self.handleError(record)

    @staticmethod
    def _fanout(subscribers: tuple[asyncio.Queue[LogEntry], ...], entry: LogEntry) -> None:
        for queue in subscribers:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(entry)
            except asyncio.QueueFull:
                pass

    def recent(
        self,
        limit: int = 200,
        level: Optional[str] = None,
        since_seq: int = 0,
    ) -> List[Dict[str, object]]:
        """Return recent log entries optionally filtered by minimum level or sequence."""
        level_upper = level.upper() if level else None
        with self._lock:
            items = [e for e in self._entries if e.seq > since_seq]
        if level_upper and level_upper != "ALL":
            items = [e for e in items if e.level == level_upper]
        if limit > 0:
            items = items[-limit:]
        return [e.to_dict() for e in items]

    def subscribe(self) -> asyncio.Queue[LogEntry]:
        """Register a bounded subscriber queue for real-time SSE streaming."""
        queue: asyncio.Queue[LogEntry] = asyncio.Queue(maxsize=250)
        with self._lock:
            if len(self._subscribers) >= self._max_subscribers:
                # Evict oldest-style arbitrary inactive slot isn't needed; raise cleanly
                raise RuntimeError("Too many concurrent log stream subscribers")
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[LogEntry]) -> None:
        """Remove subscriber queue cleanly on disconnect."""
        with self._lock:
            self._subscribers.discard(queue)

    def clear(self) -> None:
        """Clear in-memory log ring buffer."""
        with self._lock:
            self._entries.clear()


def setup_logging(level: str = "INFO") -> LogHub:
    """Configure root/app logging and return the shared LogHub handler."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    hub = LogHub(max_entries=1000)
    hub.setFormatter(logging.Formatter("%(message)s"))

    root = logging.getLogger()
    root.setLevel(numeric_level)

    # Avoid duplicate handlers if re-initialized in tests
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        stream = logging.StreamHandler()
        stream.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
        )
        root.addHandler(stream)

    for existing in list(root.handlers):
        if isinstance(existing, LogHub):
            root.removeHandler(existing)
    root.addHandler(hub)

    # Keep noisy third-party loggers reasonable
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    return hub
