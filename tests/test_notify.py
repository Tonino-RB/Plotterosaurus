"""Webhook events, and the shape they arrive in.

Two events exist so a phone can be told the two things worth walking to the
machine for: a pen change is waiting, and a plot died. `layer_complete`
already fired at every stage boundary but could not say either — it also
fires when the next layer uses the same pen and nothing pauses, and when the
job has just ended. A notification that sometimes means "come and swap a pen"
and sometimes means nothing is worse than no notification.

config.json is not sandboxed by conftest (unlike state.json and uploads/), so
every test here monkeypatches the config attributes it needs rather than
writing settings.
"""
import json
from unittest.mock import patch

import pytest

from app import config, notify, plot_worker


@pytest.fixture
def sent(monkeypatch):
    """Captures (url, Request) per delivery, synchronously.

    notify.fire hands off to a daemon thread, which a test cannot reliably
    join; patching _post keeps the assertion on the calling thread.
    """
    calls = []
    monkeypatch.setattr(notify, "_post", lambda url, payload: calls.append((url, payload)))
    monkeypatch.setattr(config, "WEBHOOK_URL", "https://ntfy.sh/plotter")
    return calls


JOB = {"job_id": "j1", "name": "hatch-study-04.svg"}


def test_no_url_means_no_delivery(monkeypatch):
    monkeypatch.setattr(config, "WEBHOOK_URL", None)
    with patch.object(notify, "_post") as post:
        notify.fire("pen_change", JOB)
    post.assert_not_called()


def test_the_payload_carries_the_event_and_the_job(sent):
    notify.fire("pen_change", JOB, next_pen="Uni Posca 0.5", stage_index=1, stage_count=3)
    (url, payload), = sent
    assert url == "https://ntfy.sh/plotter"
    assert payload["event"] == "pen_change"
    assert payload["job_id"] == "j1"
    assert payload["job_name"] == "hatch-study-04.svg"
    assert payload["next_pen"] == "Uni Posca 0.5"


# --- the message a person reads off a lock screen -------------------------

@pytest.mark.parametrize("payload,expected", [
    ({"event": "pen_change", "job_name": "a.svg", "next_pen": "Uni Posca 0.5",
      "stage_index": 1, "stage_count": 3}, "a.svg: load Uni Posca 0.5 (layer 2 of 3)"),
    # No pen resolved: still say what is being asked for.
    ({"event": "pen_change", "job_name": "a.svg", "next_pen": None,
      "stage_index": 1, "stage_count": 3}, "a.svg: waiting for a pen change (layer 2 of 3)"),
    ({"event": "job_failed", "job_name": "a.svg", "error": "Pen-up timeout"},
     "a.svg: Pen-up timeout"),
    ({"event": "job_complete", "job_name": "a.svg"}, "a.svg: finished"),
])
def test_message_reads_as_a_sentence(payload, expected):
    assert notify._message(payload) == expected


def test_message_never_prints_none_at_you():
    """Every field is optional; a nameless job must not read as "None"."""
    for event in ("pen_change", "job_failed", "job_complete", "layer_complete"):
        msg = notify._message({"event": event})
        assert "None" not in msg, event
        assert msg.startswith("Untitled")


# --- the two wire formats -------------------------------------------------

def test_raw_format_posts_the_json_unchanged(monkeypatch):
    """Anything already parsing this webhook must keep working."""
    monkeypatch.setattr(config, "WEBHOOK_FORMAT", "raw")
    req = notify._request("https://example.com/hook",
                          {"event": "job_complete", "job_name": "a.svg"})
    assert req.headers["Content-type"] == "application/json"
    assert json.loads(req.data)["event"] == "job_complete"


def test_ntfy_format_posts_a_readable_body_with_headers(monkeypatch):
    monkeypatch.setattr(config, "WEBHOOK_FORMAT", "ntfy")
    req = notify._request("https://ntfy.sh/plotter",
                          {"event": "pen_change", "job_name": "a.svg",
                           "next_pen": "Uni Posca 0.5"})
    assert req.data.decode("utf-8") == "a.svg: load Uni Posca 0.5"
    assert req.headers["X-title"] == "Pen change"
    # High priority is what makes a phone light up rather than queue it.
    assert req.headers["X-priority"] == "4"


def test_ntfy_headers_stay_ascii_even_for_a_non_latin_job_name(monkeypatch):
    """urllib encodes headers as latin-1, so a Japanese filename in X-Title
    would raise at send time. The name belongs in the utf-8 body."""
    monkeypatch.setattr(config, "WEBHOOK_FORMAT", "ntfy")
    req = notify._request("https://ntfy.sh/plotter",
                          {"event": "job_failed", "job_name": "波の習作.svg",
                           "error": "Pen-up timeout"})
    for value in req.headers.values():
        value.encode("latin-1")  # raises if a header carries the name
    assert "波の習作.svg" in req.data.decode("utf-8")


# --- fired from the right place -------------------------------------------

def test_a_failure_notifies(monkeypatch):
    """_fail told nobody before this — the notification you most want at 3am."""
    monkeypatch.setattr(config, "WEBHOOK_ON_JOB_FAILED", True)
    from app import state
    job = state.add_job({"svg_id": "s", "filename": "j.svg",
                         "layer_selections": [{"index": 0, "label": "a", "selected": True}],
                         "paper_width_mm": 210.0, "paper_height_mm": 297.0})
    try:
        with patch.object(plot_worker.notify, "fire") as fire:
            plot_worker._fail(job["job_id"], "Pen-up timeout", "pen_up_timeout")
        fire.assert_called_once()
        assert fire.call_args.args[0] == "job_failed"
        assert fire.call_args.kwargs["error"] == "Pen-up timeout"
        assert fire.call_args.kwargs["error_code"] == "pen_up_timeout"
    finally:
        state.remove_job(job["job_id"])


def test_a_failure_stays_quiet_when_the_toggle_is_off(monkeypatch):
    monkeypatch.setattr(config, "WEBHOOK_ON_JOB_FAILED", False)
    from app import state
    job = state.add_job({"svg_id": "s", "filename": "j.svg",
                         "layer_selections": [{"index": 0, "label": "a", "selected": True}],
                         "paper_width_mm": 210.0, "paper_height_mm": 297.0})
    try:
        with patch.object(plot_worker.notify, "fire") as fire:
            plot_worker._fail(job["job_id"], "Pen-up timeout", "pen_up_timeout")
        fire.assert_not_called()
    finally:
        state.remove_job(job["job_id"])


# --- naming the pen -------------------------------------------------------

def test_pen_label_prefers_the_name_the_user_gave_it():
    job = {"layer_selections": [{"index": 0, "pen_name": "Uni Posca 0.5"}]}
    assert plot_worker._stage_pen_label(job, {"layer_indices": [0]}) == "Uni Posca 0.5"


def test_pen_label_falls_back_to_the_resolved_colour_and_width():
    job = {"layer_selections": [{"index": 0}]}
    stage = {"layer_indices": [0], "pen": ("#b5603f", 0.5)}
    assert plot_worker._stage_pen_label(job, stage) == "0.5 mm #b5603f"


def test_pen_label_is_none_when_a_stages_layers_disagree():
    """A multi-layer stage has one pen only if every layer names the same one."""
    job = {"layer_selections": [{"index": 0, "pen_name": "A"},
                                {"index": 1, "pen_name": "B"}]}
    assert plot_worker._stage_pen_label(job, {"layer_indices": [0, 1]}) is None


def test_pen_label_handles_a_missing_stage():
    assert plot_worker._stage_pen_label({}, None) is None
