"""Plot pressed with the carriage parked at the bed's far corner.

A park (⇲, or a job's park_on_complete) leaves the manual offset pointing at
the far corner, and an AxiDraw starts a plot wherever the carriage stands. So
Plot does not start from there without asking: it answers carriage_parked with
the paper origin it could go back to, and the same request with
return_to_paper_origin walks the carriage there first, then starts.
"""
import pytest

from app import config, plot_worker, state

BED = (300.0, 400.0)
PARK = (BED[0] - plot_worker.PARK_MARGIN_MM, BED[1] - plot_worker.PARK_MARGIN_MM)


@pytest.fixture
def plot(monkeypatch):
    """A ready job, a 300 x 400 bed with its paper origin at (6, 6), and the
    hardware stubbed. Yields the log of what happened, in order."""
    events = []
    machine = {**config.active_machine(), "paper_origin_x_mm": 6.0, "paper_origin_y_mm": 6.0}
    monkeypatch.setattr(config, "active_machine", lambda: machine)
    monkeypatch.setattr(plot_worker, "machine_bounds_mm", lambda: BED)
    monkeypatch.setattr(plot_worker, "start_plot", lambda: events.append("start"))
    monkeypatch.setattr(plot_worker, "jog_to_paper_origin",
                        lambda: events.append("back to paper origin"))
    job = state.add_job({"svg_id": "p", "filename": "p.svg"})
    state.set_manual_origin_offset(0.0, 0.0)
    yield events
    state.set_manual_origin_offset(0.0, 0.0)
    state.remove_job(job["job_id"])


def test_plot_from_the_paper_origin_just_starts(client, plot):
    state.set_manual_origin_offset(6.0, 6.0)
    assert client.post("/queue/start").status_code == 200
    assert plot == ["start"]


def test_plot_from_the_park_corner_asks_first(client, plot):
    state.set_manual_origin_offset(*PARK)
    res = client.post("/queue/start")
    assert res.status_code == 409
    assert res.json()["detail"] == {"code": "carriage_parked", "params": {"x": "6", "y": "6"}}
    assert plot == []


def test_coming_back_to_the_paper_origin_walks_there_then_plots(client, plot):
    state.set_manual_origin_offset(*PARK)
    res = client.post("/queue/start", json={"return_to_paper_origin": True})
    assert res.status_code == 200
    assert plot == ["back to paper origin", "start"]


@pytest.mark.parametrize("off, parked", [(0.0, True), (0.5, True), (5.0, False)])
def test_a_fine_tune_step_off_the_corner_still_counts_as_parked(plot, off, parked):
    state.set_manual_origin_offset(PARK[0] - off, PARK[1])
    assert plot_worker.carriage_parked() is parked


def test_nothing_to_plot_means_nothing_to_ask(client, plot, monkeypatch):
    monkeypatch.setattr(state, "next_ready_job", lambda: None)
    monkeypatch.setattr(state, "next_paused_job", lambda: None)
    state.set_manual_origin_offset(*PARK)
    assert client.post("/queue/start").status_code == 200
    assert plot == ["start"]


# The browser side: app.js's startPlot, through quickjs ------------------------

quickjs = pytest.importorskip(
    "quickjs", reason="quickjs not installed — pip install -r requirements-dev.txt")

HARNESS = """
const calls = [];
let reply = null;
function fetch(path, opts) {
  calls.push({ path, body: (opts && opts.body) || null });
  const r = reply(calls.length);
  return Promise.resolve({ ok: r.status < 300, text: () => Promise.resolve(JSON.stringify(r.body)) });
}
const els = {};
function $(id) { return els[id] || (els[id] = { hidden: true, textContent: "", focus() {} }); }
function t(key, p) { return key + JSON.stringify(p || {}); }
function apiErrText(d) { return "err:" + JSON.stringify(d); }
const parkedModal = $("parked-modal");
let result = null, error = null;
"""


def _browser():
    from .test_static_js import _extract_function
    source = (plot_worker.Path(__file__).parent.parent / "static" / "app.js").read_text()
    ctx = quickjs.Context()
    # _extract_function starts at "function", so the async keyword goes back on.
    ctx.eval(HARNESS + "async " + _extract_function(source, "startPlot") + "\n"
             + _extract_function(source, "askParked"))
    return ctx


def _start(ctx, reply_js, arg="false"):
    ctx.eval(f"reply = {reply_js}; startPlot({arg}).then((r) => {{ result = r; }}, (e) => {{ error = e.message; }});")
    while ctx.execute_pending_job():
        pass


def test_a_parked_carriage_opens_the_question_with_the_paper_origin():
    ctx = _browser()
    _start(ctx, '() => ({ status: 409, body: { detail: { code: "carriage_parked", params: { x: "6", y: "6" } } } })')
    assert ctx.eval("result") is False
    assert ctx.eval("parkedModal.hidden") is False
    assert ctx.eval('$("parked-confirm").textContent') == 'parked.confirm{"x":"6","y":"6"}'


def test_the_answer_sends_return_to_paper_origin():
    ctx = _browser()
    _start(ctx, '() => ({ status: 200, body: { ok: true } })', "true")
    assert ctx.eval("result") is True
    assert ctx.eval("JSON.parse(calls[0].body)") is not None
    assert ctx.eval("JSON.parse(calls[0].body).return_to_paper_origin") is True


def test_any_other_refusal_is_an_error_not_the_question():
    ctx = _browser()
    _start(ctx, '() => ({ status: 409, body: { detail: { code: "worker_error" } } })')
    assert ctx.eval("error").startswith("err:")
    assert ctx.eval("parkedModal.hidden") is True
