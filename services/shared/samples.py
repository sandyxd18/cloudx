"""For the services that measure something: rates of counters, and samples on their way to telemetry-api."""
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone

import requests

from shared import catalog
from shared.internal import internal_headers

log = logging.getLogger("samples")

KEEP = 600    # seconds that samples wait while telemetry-api does not answer
BATCH = 500


class Rates:
    """Per second rates of counters that only grow. A counter that starts again (a reboot, a reload) gives 0 once."""

    def __init__(self) -> None:
        self._last: dict = {}

    def rate(self, key, value: float, now: float) -> float | None:
        """None for a counter that is new here: nobody knows since when it counts."""
        before = self._last.get(key)
        self._last[key] = (now, value)
        if before is None or now <= before[0]:
            return None
        return max(0.0, (value - before[1]) / (now - before[0]))

    def forget(self, older_than: float) -> None:
        self._last = {k: v for k, v in self._last.items() if v[0] >= older_than}


class Samples:
    def __init__(self) -> None:
        self._waiting: deque[tuple[float, dict]] = deque()
        self._lock = threading.Lock()
        self._failing = False

    def add(self, resource_type: str, resource_id: str, project_id: str | None, metrics: dict[str, float], host: str | None = None,
            at: float | None = None) -> None:
        """`at` is the time of the measurement in seconds, now by default."""
        if not metrics:
            return
        at = time.time() if at is None else at
        with self._lock:
            self._waiting.append((at, {"resource_type": resource_type, "resource_id": resource_id, "project_id": project_id, "host": host,
                                       "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat(), "metrics": metrics}))

    def flush(self) -> bool:
        """Send what waits. True when nothing is left; what could not be sent is tried again at the next call, for KEEP seconds."""
        while self._waiting:
            with self._lock:
                while self._waiting and self._waiting[0][0] < time.time() - KEEP:
                    self._waiting.popleft()
                batch = [s for _, s in list(self._waiting)[:BATCH]]
            if not batch:
                break
            try:
                r = requests.post(f"{catalog.url('telemetry').rstrip('/')}/telemetry/samples", json=batch, headers=internal_headers(), timeout=20)
                if r.status_code == 422:   # it will not get better by trying again
                    log.error("telemetry-api refuses %d samples: %s", len(batch), r.text[:300])
                else:
                    r.raise_for_status()
            except Exception as exc:
                # once, not at every try: a cloud may run without telemetry-api
                log.log(logging.DEBUG if self._failing else logging.WARNING, "telemetry-api does not take samples, they are kept for %d s: %s", KEEP, exc)
                self._failing = True
                return False
            with self._lock:
                for _ in batch:
                    self._waiting.popleft()
            if self._failing:
                log.info("telemetry-api takes samples again")
                self._failing = False
        return True
