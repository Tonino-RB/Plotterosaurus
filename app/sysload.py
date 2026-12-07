"""Is the board's CPU saturated right now?

Reads /proc/stat and compares with the previous reading, so the answer is the
busy fraction since the last look. Samples closer together than MIN_SPAN_S
reuse the last answer, so several browsers polling do not shrink the window
into noise.
"""
import threading
import time

OVERLOAD_BUSY = 0.9     # fraction of all cores busy, over the sample window
MIN_SPAN_S = 2.0

_lock = threading.Lock()
_prev: tuple[int, int] | None = None   # (busy jiffies, total jiffies)
_prev_at = 0.0
_last = {"busy": 0.0, "overloaded": False}


def _read() -> tuple[int, int] | None:
    try:
        with open("/proc/stat") as fh:
            fields = [int(x) for x in fh.readline().split()[1:]]
    except (OSError, ValueError):
        return None
    total = sum(fields[:8])                       # user..steal; guest is already in user
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)   # idle + iowait
    return total - idle, total


def sample() -> dict:
    global _prev, _prev_at
    with _lock:
        now = time.monotonic()
        if _prev is not None and now - _prev_at < MIN_SPAN_S:
            return dict(_last)
        cur = _read()
        if cur is None:
            return dict(_last)
        if _prev is not None and cur[1] > _prev[1]:
            busy = (cur[0] - _prev[0]) / (cur[1] - _prev[1])
            _last["busy"] = round(busy, 2)
            _last["overloaded"] = busy >= OVERLOAD_BUSY
        _prev, _prev_at = cur, now
        return dict(_last)
