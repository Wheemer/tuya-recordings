"""Local free-space protection without camera requests or cache eviction."""

from pathlib import Path
import shutil
import threading
import time

MIN_FREE_BYTES = 1024 ** 3


class StorageBudget:
    """Latch a low-space cancellation for one transfer, checking at most once/s."""

    def __init__(self, directory: Path):
        self.directory = directory
        self._lock = threading.Lock()
        self._next_check = 0.0
        self.exhausted = False

    def is_set(self):
        with self._lock:
            if not self.exhausted and time.monotonic() >= self._next_check:
                self._next_check = time.monotonic() + 1
                self.exhausted = not self.can_fit()
            return self.exhausted

    def can_fit(self, additional_bytes=0):
        try:
            return shutil.disk_usage(self.directory).free >= MIN_FREE_BYTES + additional_bytes
        except OSError:
            return False
