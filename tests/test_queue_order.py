"""Where a job sits in the queue: completed work sinks, new work lands above it.

The queue's top is the only thing Plot consults (state.next_ready_job), so the
two halves of the rule are one contract — a finished job drops to the bottom,
and a job added afterwards goes in front of that pile rather than under it.

Order is read back filtered to the job ids the test made, so a stray job left
by another module cannot turn these red.
"""

import pytest

from app import state


@pytest.fixture
def queued():
    """Factory for bare job records, removed again at the end of the test."""
    created = []

    def make(filename: str, *, completed: bool = False) -> dict:
        rec = state.add_job({"svg_id": filename, "filename": filename})
        created.append(rec["job_id"])
        if completed:
            complete(rec)
        return rec

    def complete(rec: dict) -> None:
        state.update_job(rec["job_id"], status="plotting")
        state.update_job(rec["job_id"], status="completed")

    def order() -> list[str]:
        return [j["filename"] for j in state.snapshot()["queue"]
                if j["job_id"] in created]

    make.complete = complete
    make.order = order
    yield make

    for job_id in created:
        state.remove_job(job_id)


def test_completed_job_sinks_to_the_bottom(queued):
    a = queued("a.svg")
    queued("b.svg")
    queued("c.svg")
    # What the worker does the moment the job reads as completed.
    queued.complete(a)
    state.move_job_to_end(a["job_id"])
    assert queued.order() == ["b.svg", "c.svg", "a.svg"]


def test_new_job_lands_above_the_completed_pile(queued):
    first_done = queued("done1.svg")
    then_done = queued("done2.svg")
    for rec in (first_done, then_done):
        queued.complete(rec)
        state.move_job_to_end(rec["job_id"])
    queued("fresh.svg")
    assert queued.order() == ["fresh.svg", "done1.svg", "done2.svg"]


def test_new_job_still_goes_last_among_unfinished_work(queued):
    queued("first.svg")
    queued("second.svg")
    queued("done.svg", completed=True)
    queued("third.svg")
    assert queued.order() == ["first.svg", "second.svg", "third.svg", "done.svg"]


def test_a_completed_job_moved_up_does_not_pull_new_work_ahead(queued):
    """Plot takes the topmost ready job, so a new one must not jump the queue
    just because a finished job was dragged to the top."""
    queued("old-ready.svg")
    done = queued("done.svg", completed=True)
    state.move_job(done["job_id"], 0)
    queued("new.svg")
    assert queued.order() == ["done.svg", "old-ready.svg", "new.svg"]
