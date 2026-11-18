"""Static assets are cached for a year, so their URL has to change with the file."""
import os
import re

from app import main


def _script_url(client) -> str:
    return re.search(r'/static/app\.js\?v=[^"]+', client.get("/").text).group()


def test_changing_a_static_file_changes_its_url_at_the_same_app_version(client, tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text('<script src="/static/app.js?v=__ASSET_VERSION__"></script>')
    app_js = tmp_path / "app.js"
    app_js.write_text("old")
    os.utime(app_js, ns=(1, 1))
    os.utime(tmp_path / "index.html", ns=(1, 1))
    monkeypatch.setattr(main, "STATIC_DIR", tmp_path)

    first = _script_url(client)
    assert _script_url(client) == first, "stable while nothing changes"
    os.utime(app_js, ns=(2, 2))
    assert _script_url(client) != first
