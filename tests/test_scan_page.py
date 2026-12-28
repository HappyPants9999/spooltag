"""The Scan page (Web NFC): what the server gives it and what its script relies on."""
import re

from tests.test_app import BASE
from tests.test_security import EVIL_FETCH, SAME_ORIGIN_FORM, env, lane  # noqa: F401


def test_scan_page_and_script(env):  # noqa: F811
    client, _, _ = env
    html = client.get("/scan").text
    assert f'data-base="{BASE}"' in html and "Start scanning" in html
    src = re.search(r'src="(/static/scan\.js\?v=[0-9a-f]+)"', html)[1]
    r = client.get(src)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript")
    assert "NDEFReader" in r.text
    assert 'href="/scan"' in client.get("/").text


def test_scan_page_needs_no_login(env):  # noqa: F811
    client, _, _ = env
    client.post("/settings/password", data={"new": "correct horse", "confirm": "correct horse"})
    client.cookies.clear()
    assert "Start scanning" in client.get("/scan").text


def test_posted_scans_pair_like_tag_taps(env):  # noqa: F811
    """The script POSTs tag paths and reads <main>, <h1 class> and .big from the answer."""
    client, fake, _ = env
    fetch = {**SAME_ORIGIN_FORM, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
    first = client.post("/s/42", headers=fetch).text
    assert "<main>" in first and "Now scan a tool" in first
    assert '<h1 class="ok">' in client.post("/t/sv08/3", headers=fetch).text and lane(fake, 3) == 42
    assert '<h1 class="bad">' in client.post("/s/99999", headers=fetch).text
    assert client.post("/s/42", headers=EVIL_FETCH).status_code == 403
