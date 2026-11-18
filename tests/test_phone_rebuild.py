"""The phone remote rebuilds a section only when what it shows changed.

renderPhoneRun runs on every state broadcast and every second while plotting;
replacing a button under a finger that is mid-tap loses the tap. Through the
real app.js source via quickjs, like the other static-JS tests.
"""
from pathlib import Path

import pytest

quickjs = pytest.importorskip(
    "quickjs", reason="quickjs not installed — pip install -r requirements-dev.txt")

from .test_static_js import _extract_function  # noqa: E402

HARNESS = """
const document = { documentElement: { lang: "en" } };
let builds = 0;
const el = { dataset: {}, replaceChildren() {} };
const btn = { id: "plot-btn", className: "", textContent: " Plot ", title: "", disabled: false };
function render() { phoneRebuild(el, phoneProxyKey([btn]), () => { builds++; }); }
"""


def _ctx():
    source = (Path(__file__).parent.parent / "static" / "app.js").read_text()
    ctx = quickjs.Context()
    ctx.eval(HARNESS + _extract_function(source, "phoneRebuild") + "\n"
             + _extract_function(source, "phoneProxyKey"))
    return ctx


def test_an_unchanged_section_is_left_alone():
    ctx = _ctx()
    ctx.eval("render(); render(); render();")
    assert ctx.eval("builds") == 1


@pytest.mark.parametrize("change", [
    "btn.disabled = true", 'btn.textContent = "Resume"', 'document.documentElement.lang = "de"'])
def test_what_the_button_shows_changing_rebuilds_it(change):
    ctx = _ctx()
    ctx.eval(f"render(); {change}; render();")
    assert ctx.eval("builds") == 2
