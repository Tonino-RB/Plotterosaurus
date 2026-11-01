"""Outgoing webhook notifications on plot events.

Fire-and-forget: delivery runs on a background thread so a slow or
unreachable endpoint never blocks the plot worker, and failures are logged,
never raised back into the caller.

Two shapes, chosen by ``config.WEBHOOK_FORMAT``:

``raw``
    The JSON below, posted unchanged. What this module has always sent, and
    what anything already consuming the webhook expects.

``ntfy``
    The message as a plain-text body with ntfy's metadata in headers. ntfy
    renders that as a phone notification with a title and an icon; handed the
    raw JSON instead it would show the JSON. Posting to the topic URL with
    headers (rather than ntfy's JSON-publish form, which wants the topic as a
    body field) means the same ``webhook_url`` works for both formats.

Deliberately not implemented: an ntfy action button that resumes the plot.
It would have to carry the API key in an ``X-Actions`` header, which hands
the key to ntfy's servers and then to every device subscribed to the topic.
That is a decision to take on purpose, not a default.
"""
import json
import logging
import threading
import time
import urllib.request

from . import config

log = logging.getLogger(__name__)

_TIMEOUT_S = 5.0

# event -> (title, ntfy tag, priority). ntfy maps the tag to an emoji and
# shows it beside the title; priority 4 ("high") is what makes a phone wake
# the screen rather than queue the notification quietly.
_PRESENTATION = {
    "pen_change":     ("Pen change", "pen",          4),
    "job_failed":     ("Plot failed", "rotating_light", 4),
    "job_complete":   ("Plot finished", "white_check_mark", 3),
    "layer_complete": ("Layer done", "heavy_check_mark", 2),
    "test":           ("Plotterosaurus", "wave",     3),
}


def fire(event: str, job: dict | None, **extra) -> None:
    url = config.WEBHOOK_URL
    if not url:
        return
    payload = {
        "event": event,
        "timestamp": time.time(),
        "job_id": job.get("job_id") if job else None,
        "job_name": (job.get("name") or job.get("filename")) if job else None,
        **extra,
    }
    threading.Thread(target=_post, args=(url, payload), daemon=True).start()


def _message(payload: dict) -> str:
    """One line a person can act on from a lock screen.

    Every field is optional: a job may have no name, a stage no pen. The
    message degrades to the parts that are present rather than printing
    "None" at someone at three in the morning.
    """
    event = payload.get("event")
    name = payload.get("job_name") or "Untitled"
    if event == "pen_change":
        pen = payload.get("next_pen")
        stage = payload.get("stage_index")
        count = payload.get("stage_count")
        where = f" (layer {stage + 1} of {count})" if stage is not None and count else ""
        if pen:
            return f"{name}: load {pen}{where}"
        return f"{name}: waiting for a pen change{where}"
    if event == "job_failed":
        why = payload.get("error") or "stopped"
        return f"{name}: {why}"
    if event == "job_complete":
        return f"{name}: finished"
    if event == "layer_complete":
        label = payload.get("stage_label")
        stage = payload.get("stage_index")
        count = payload.get("stage_count")
        where = f" {stage + 1}/{count}" if stage is not None and count else ""
        return f"{name}: layer{where} done" + (f" ({label})" if label else "")
    return f"{name}: {event}"


def _request(url: str, payload: dict) -> urllib.request.Request:
    title, tag, priority = _PRESENTATION.get(
        payload.get("event"), ("Plotterosaurus", "robot", 3))
    if config.WEBHOOK_FORMAT == "ntfy":
        return urllib.request.Request(
            url,
            data=_message(payload).encode("utf-8"),
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "X-Title": title,
                "X-Tags": tag,
                "X-Priority": str(priority),
            },
            method="POST",
        )
    return urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )


def _post(url: str, payload: dict) -> None:
    try:
        urllib.request.urlopen(_request(url, payload), timeout=_TIMEOUT_S).close()
    except Exception:
        log.warning("webhook delivery to %s failed", url, exc_info=True)
