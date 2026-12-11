import pathlib
import re

from test_api import client

STATIC = pathlib.Path("jensen/static")


def test_pages_served(tmp_path):
    cl, app = client(tmp_path)
    app.state.runner.step()
    for url in ("/", "/orders/1"):
        r = cl.get(url); assert r.status_code == 200
        h = r.text
        assert '<html lang="en"' in h and "<main" in h and "<h1" in h and "<title>" in h
        assert "<header" in h and 'href="#main"' in h          # landmarks and a skip link
        assert "<dialog" in h and 'aria-live="polite"' in h
    assert 'id="graph-info"' in cl.get("/").text
    for f in ("app.js", "app.css", "world.js", "earth.jpg"):
        assert cl.get(f"/static/{f}").status_code == 200


def test_css_keeps_focus_visible():
    css = (STATIC / "app.css").read_text()
    assert "outline: none" not in css and "outline:none" not in css
    assert ":focus-visible" in css


def test_every_form_control_has_a_label():
    for page in ("index.html", "order.html"):
        h = (STATIC / page).read_text()
        labelled = set(re.findall(r'<label[^>]*for="([^"]+)"', h))
        for tag in re.findall(r"<(?:input|select|textarea)\b[^>]*>", h):
            if 'type="radio"' in tag:
                continue      # radios sit inside their own <label>
            ident = re.search(r'id="([^"]+)"', tag)
            assert ident and ident.group(1) in labelled, tag


def test_world_outline_is_generated():
    js = (STATIC / "world.js").read_text()
    assert js.startswith("window.WORLD_PATH") and len(js) > 20000
