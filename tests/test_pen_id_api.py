"""layer_selections' pen_id + the widened job-control override keys, through
the real HTTP API (PATCH /jobs/{id}) rather than just the JS harness — proves
the server actually stores and returns whatever the layer panel's pen
dropdown sends, since layer_selections is an untyped list[dict] (see
app/main.py's JobUpdate) and needed no schema change for this feature.
"""
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "multi-layer.svg"


def test_pen_id_and_every_override_key_round_trip_through_a_patch(client, job_from_svg):
    job = job_from_svg(FIXTURE, layers=[
        {"index": 0, "label": "outline", "selected": True},
        {"index": 1, "label": "fill", "selected": True},
    ])
    layer_selections = [
        {"index": 0, "label": "outline", "selected": True, "pen_id": "p1",
         "pen_name": "Micron 05", "speed_pendown": 12, "speed_penup": 60,
         "acceleration": 40, "acceleration_penup": 45, "cornering": 20,
         "pen_pos_up": 55, "pen_pos_down": 25, "pen_rate_lower": 30,
         "pen_rate_raise": 65, "pen_delay_down": 10, "pen_delay_up": -10},
        {"index": 1, "label": "fill", "selected": True},
    ]
    res = client.patch(f"/jobs/{job['job_id']}", json={"layer_selections": layer_selections})
    assert res.status_code == 200
    stored = res.json()["layer_selections"]
    assert stored[0]["pen_id"] == "p1"
    assert stored[0]["pen_name"] == "Micron 05"
    for key in ("speed_pendown", "speed_penup", "acceleration", "acceleration_penup",
                "cornering", "pen_pos_up", "pen_pos_down", "pen_rate_lower",
                "pen_rate_raise", "pen_delay_down", "pen_delay_up"):
        assert stored[0][key] == layer_selections[0][key], key
    assert "pen_id" not in stored[1]
