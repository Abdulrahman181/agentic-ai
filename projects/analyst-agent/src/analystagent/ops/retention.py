from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from analystagent.store import RunStore

LOGGER = logging.getLogger("analystagent.retention")
DEFAULT_INTERVAL_S = 6 * 3600.0


class RetentionPruner:
    def __init__(
        self,
        store: RunStore,
        retention_days: int,
        interval_s: float = DEFAULT_INTERVAL_S,
        on_result: Callable[[dict[str, int]], None] | None = None,
    ) -> None:
        if retention_days < 1:
            raise ValueError("retention_days must be at least 1")
        if interval_s <= 0:
            raise ValueError("interval_s must be positive")
        self.store = store
        self.retention_days = retention_days
        self.interval_s = interval_s
        self.on_result = on_result
        self.runs_removed = 0
        self.failures = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> dict[str, int] | None:
        try:
            removed = self.store.prune(self.retention_days)
        except Exception:
            self.failures += 1
            LOGGER.exception("retention prune failed")
            return None
        self.runs_removed += removed["runs"]
        LOGGER.info("retention prune", extra={"retention_days": self.retention_days, **removed})
        if self.on_result is not None:
            self.on_result(removed)
        return removed

    def _loop(self) -> None:
        self.run_once()
        while not self._stop.wait(self.interval_s):
            self.run_once()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="retention-pruner", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)
        self._thread = None
