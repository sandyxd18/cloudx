"""What the senders of webhooks have in common (messaging-api for topics, event-api for events, telemetry-api for alarms): one request, and the threads.

The service keeps the deliveries in its database: `pick(room)` takes some that are due, and `deliver(job)` sends one and stores the result. A
sender holds a delivery for LEASE seconds. When it gives no result in that time (the controller went down) another takes it again, so an
endpoint gets everything at least once."""
import hashlib
import hmac
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from shared import outbound

log = logging.getLogger("webhooks")

WAITS = (10, 60, 300, 1800)   # seconds between the attempts, so there are five
TIMEOUT, DEADLINE = 10, 20    # of one request
LEASE = 90                    # longer than a request can take, with a slow DNS
PER_SUBSCRIPTION, PER_PROJECT = 2, 8   # requests at the same time, of all controllers together: a slow endpoint holds up neither the project nor others
SLOTS = 16                    # requests at the same time of one process
POLL = 2                      # seconds: what another process has to send is found this fast


def check_url(url: str, allow_private: bool = False) -> None:
    """ValueError when nothing would be sent there. The sender checks the address again every time; here the user learns about it at once."""
    if not url.startswith(("http://", "https://")):
        raise ValueError("it must start with http:// or https://")
    parts = urlsplit(url)
    if not parts.hostname:
        raise ValueError("it has no host")
    try:
        outbound.addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), allow_private)
    except outbound.Refused as exc:
        raise ValueError(str(exc)) from None


def signature(secret: str, raw: bytes) -> str:
    """The header X-CloudX-Signature."""
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def post(url: str, headers: dict, raw: bytes, allow_private: bool = False) -> tuple[int | None, str | None]:
    """(status, error); without an error it arrived."""
    try:
        with outbound.send("POST", url, headers={"Content-Type": "application/json", **headers}, data=raw, timeout=TIMEOUT, deadline=DEADLINE,
                           allow_private=allow_private) as r:
            if 200 <= r.status_code < 300:
                return r.status_code, None
            return r.status_code, f"HTTP {r.status_code}" + (", and redirects are not followed" if r.status_code in outbound.REDIRECTS else "")
    except outbound.Refused as exc:
        return None, str(exc)[:255]
    except TimeoutError:
        return None, "No answer in time"
    except OSError:
        return None, "Connection failed"
    except Exception:
        log.exception("a webhook could not be sent")
        return None, "The request could not be made"


def start(name: str, pick: Callable[[int], list], deliver: Callable, wake: threading.Event) -> Callable[[], None]:
    """Start sending in threads; the answer is a function that ends it. `wake` says that there may be something to send."""
    stop = threading.Event()
    pool = ThreadPoolExecutor(SLOTS, thread_name_prefix="webhook")
    running: set = set()

    def done(future) -> None:
        running.discard(future)
        wake.set()

    def loop() -> None:
        while not stop.is_set():
            wake.clear()   # before looking: what comes from now on wakes the next round
            try:
                jobs = pick(SLOTS - len(running))
            except Exception:   # a database that is away: try again at the next turn
                log.exception("looking for deliveries failed")
                jobs = []
                stop.wait(POLL)
            for job in jobs:
                future = pool.submit(deliver, job)
                running.add(future)
                future.add_done_callback(done)
            if not jobs:
                wake.wait(POLL)

    def end() -> None:
        stop.set()
        wake.set()
        thread.join()
        pool.shutdown()
    thread = threading.Thread(target=loop, daemon=True, name=name)
    thread.start()
    return end
