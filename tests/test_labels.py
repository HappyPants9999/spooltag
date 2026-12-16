"""Printable 50 x 30 mm labels (/label/...) and the Print label buttons on /tags."""
from tests.test_intake import env  # noqa: F401  (fixture: app with a simulated Spoolman, storage "Dry box 1")


def test_tags_page_has_print_label_buttons(env):  # noqa: F811
    client, _ = env
    page = client.get("/tags").text
    for path in ("/label/t/sv08/0", "/label/l/dry-box-1", "/label/s/7", "/label/s/42"):
        assert f'href="{path}" target="_blank"' in page
    assert page.count(">Print label<") == page.count("<button class=\"copy\"")


def test_spool_label(env):  # noqa: F811
    client, fake = env
    fake.spools[7]["filament"].update({"name": "PLA Basic Jade White", "material": "PLA", "color_hex": "F4F2E6",
                                       "extra": {"td": "2.4"}})
    r = client.get("/label/s/7")
    assert r.status_code == 200
    t = r.text
    assert "@page{size:50mm 30mm;margin:0}" in t and 'data-autoprint="1"' in t
    assert ">#7</div>" in t.replace('<span class="sw" style="background:#F4F2E6"></span>', "")
    assert "Polymaker" in t and ">PLA Basic Jade White<" in t and "TD 2.4" in t
    assert "https://spooltag.home.example/s/7" in t and "<svg" in t
    assert "<script>" not in t                                   # only the external app.js


def test_spool_label_escapes_and_missing(env):  # noqa: F811
    client, fake = env
    fake.spools[7]["filament"]["vendor"]["name"] = "<img src=x onerror=alert(1)>"
    fake.spools[7]["filament"]["color_hex"] = '"><script>'
    t = client.get("/label/s/7").text
    assert "<img src=x" not in t and "&lt;img" in t and '"><script>' not in t
    assert client.get("/label/s/99999").status_code == 404
    assert client.get("/label/s/0").status_code == 422


def test_tool_and_storage_labels(env):  # noqa: F811
    client, _ = env
    t = client.get("/label/t/sv08/3").text
    assert ">T3</div>" in t and "https://spooltag.home.example/t/sv08/3" in t
    assert client.get("/label/t/sv08/99").status_code == 404
    assert client.get("/label/t/nope/0").status_code == 404
    t = client.get("/label/l/dry-box-1").text
    assert "Dry box 1" in t and "Storage" in t and "https://spooltag.home.example/l/dry-box-1" in t
    assert client.get("/label/l/nope").status_code == 404


def test_added_page_has_print_label(env):  # noqa: F811
    client, _ = env
    assert 'href="/label/s/7"' in client.get("/intake/added", params={"ids": "7"}).text


def test_material_not_repeated(env):  # noqa: F811
    client, fake = env
    fake.spools[7]["filament"].update({"name": "PETG Dark Purple", "material": "PETG"})
    t = client.get("/label/s/7").text
    assert ">PETG Dark Purple<" in t and "PETG PETG" not in t
    assert "Polymaker PETG Dark Purple" in client.get("/tags").text


def test_scripts_are_versioned(env):  # noqa: F811
    import re
    client, _ = env
    for page in ("/tags", "/label/l/dry-box-1", "/intake"):
        assert re.search(r'<script src="/static/app\.js\?v=[0-9a-f]{10}" defer>', client.get(page).text), page
    assert re.search(r'src="/static/intake\.js\?v=[0-9a-f]{10}"', client.get("/intake").text)
    assert client.get("/static/app.js?v=whatever").status_code == 200
