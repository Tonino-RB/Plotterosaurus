"""One budget for all the heavy background work on this machine.

Three subsystems each parse and vectorize whole drawings — the ink cache
measures bounds, the optimize queue simplifies geometry, the plan queue
simulates the plot to estimate it. Each had its own worker thread, so
uploading three complex designs at once could put three long CPU-bound jobs
on a four-core Pi simultaneously, each with a subprocess of its own.

Memory was never the limit — a worst-case run peaks around 290MB with nearly
two gigabytes free. Sustained load is the limit. One 62-second job took the
board from 67C to 75C on its own; the Pi 4 begins throttling at 80C, and
sustained multi-core draw is also what browns out a marginal power supply,
which looks exactly like the unclean reboots being seen: no OOM record, no
clean shutdown, nothing in the log.

So two rules, and both of them also protect the plot itself:

- **At most one heavy job at a time.** Three parses do not finish three times
  faster on four cores; they finish at a third of the speed each while the
  event loop starves. Serial is not slower here, it is just honest about it.
- **Background work yields to the plotter.** These threads run at a lower
  scheduling priority than the plot worker and the event loop, so a drawing
  being measured can never compete with a pen that is moving. A starved plot
  thread means late serial writes, and late serial writes mean visible
  artefacts on paper.

Priority only settles who gets a core, though, and the plot worker also has to
win the GIL. pyaxidraw runs in-process and pyserial reads a reply a byte at a
time, releasing the GIL around every read, so one EBB command takes it back
around ten times. A niced thread parsing a drawing makes each of those wait a
full switch interval, which is how a 1ms command became 30-300ms beside a 30ms
move and the plot stuttered whenever a drawing was loaded. Hence the short
interval below, and hence the longest parse (svg_utils.measure_layers) running
in a process of its own, where it cannot hold this one's GIL at all.
"""
import contextlib
import logging
import os
import sys
import threading

log = logging.getLogger(__name__)

# How long a thread waiting on the GIL lets the holder run before asking for it.
# CPython's default is 5ms. Costs background parses nothing measurable on the Pi,
# and is what keeps the short lxml steps still in this process from stuttering it.
GIL_SWITCH_INTERVAL_S = 0.0005
sys.setswitchinterval(GIL_SWITCH_INTERVAL_S)

# One. Raising this trades plot smoothness and thermal headroom for background
# throughput, which is the wrong way round on a machine whose job is to hold a
# pen steady for three hours.
_HEAVY_SLOTS = 1
_heavy = threading.BoundedSemaphore(_HEAVY_SLOTS)

# How far below normal the background threads sit. 10 is enough that anything
# runnable preempts them, while still letting them use an otherwise idle core.
NICE = 10


def deprioritize() -> None:
    """Drop the *calling thread* below normal scheduling priority.

    On Linux niceness is per-task and threads are tasks, so this affects only
    the worker that calls it — the plot worker and the event loop keep theirs.
    Best effort: a kernel that refuses is not a reason to fail a measurement.
    """
    try:
        os.nice(NICE)
    except OSError:
        log.debug("workload: could not lower thread priority", exc_info=True)


def run_background(fn, *args, **kwargs):
    """Run ``fn`` on a throwaway thread at background priority, and hand the
    caller back its result (or re-raise what it raised).

    For heavy work that arrives on a thread the caller does not own — a
    FastAPI threadpool thread, say. Such a thread cannot simply call
    ``deprioritize`` on itself: niceness is one-way for an unprivileged
    process, so the nice would outlive the request and the pool would hand
    that permanently-slowed thread to every request after it. A thread created
    for this one call takes its niceness with it when it exits.

    Synchronous on purpose. The caller is blocked either way; the point is
    only that the CPU is spent below the plotter's priority, not beside it.
    """
    result: dict = {}

    def _target() -> None:
        deprioritize()
        try:
            result["value"] = fn(*args, **kwargs)
        except BaseException as exc:      # noqa: BLE001 — re-raised below
            result["error"] = exc

    worker = threading.Thread(target=_target, name="workload-bg", daemon=True)
    worker.start()
    worker.join()
    if "error" in result:
        raise result["error"]
    return result["value"]


@contextlib.contextmanager
def heavy(label: str = ""):
    """Hold the single heavy-work slot for the duration of the block."""
    _heavy.acquire()
    try:
        yield
    finally:
        _heavy.release()


def busy() -> bool:
    """True when the heavy slot is taken. Advisory — for status, not control."""
    if _heavy.acquire(blocking=False):
        _heavy.release()
        return False
    return True
