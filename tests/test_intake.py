"""Intake page: adding spools to Spoolman and saving TD-1 readings, against a simulated Spoolman."""
import json
import re

import httpx
import pytest
from tests.test_app import FakeBackends, TestClient, backend_host, create_app, settings

SAME_ORIGIN = {"sec-fetch-site": "same-origin"}


class FakeSpoolman(FakeBackends):
    """FakeBackends plus the Spoolman endpoints the intake page uses."""

    def __init__(self):
        super().__init__()
        self.vendors = {1: {"id": 1, "name": "Bambu Lab"}, 2: {"id": 2, "name": "Overture"}}
        self.filaments = {
            10: {"id": 10, "name": "PLA Basic Jade White", "material": "PLA", "density": 1.26, "diameter": 1.75,
                 "weight": 1000, "spool_weight": 250, "color_hex": "F4F2E6", "vendor": self.vendors[1],
                 "extra": {"td": "2.4", "orca_filament_id": '"GFA00"'}},
        }
        self.spools[42]["filament"]["id"] = 11
        self.spools[7]["filament"]["id"] = 10
        self.fields = [{"key": "td", "entity_type": "filament", "name": "TD", "field_type": "float"}]
        self.calls: list[tuple[str, str, dict]] = []
        self.external = [
            {"id": "bambulab_pla_jadewhite_1000_175_n", "manufacturer": "Bambu Lab", "name": "PLA Basic Jade White",
             "material": "PLA", "density": 1.26, "weight": 1000, "spool_weight": 250, "diameter": 1.75,
             "color_hex": "F4F2E6", "extruder_temp": 220, "bed_temp": 55},
            {"id": "voxelpla_pla_red_1000_175", "manufacturer": "VOXELPLA", "name": "Red", "material": "PLA",
             "density": 1.24, "weight": 1000, "diameter": 1.75, "color_hex": "CC0000"},
        ]
        self.search_supported = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        if backend_host(request) != "spoolman":
            return super().handler(request)
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        if method != "GET":
            self.calls.append((method, path, body))
        if path == "/api/v1/vendor":
            if method == "POST":
                vid = max(self.vendors) + 1
                self.vendors[vid] = {"id": vid, **body}
                return httpx.Response(200, json=self.vendors[vid])
            return httpx.Response(200, json=list(self.vendors.values()))
        if path == "/api/v1/filament":
            if method == "POST":
                if "density" not in body or "diameter" not in body:
                    return httpx.Response(422, json={"detail": [{"msg": "Field required"}]})
                if set(body.get("extra", {})) - {f["key"] for f in self.fields}:
                    return httpx.Response(400, json={"message": "Unknown extra field td."})
                fid = max(self.filaments) + 1
                vendor = self.vendors.get(body.pop("vendor_id", None))
                self.filaments[fid] = {"id": fid, "vendor": vendor, "extra": {}, **body}
                return httpx.Response(200, json=self.filaments[fid])
            return httpx.Response(200, json=list(self.filaments.values()))
        m = re.fullmatch(r"/api/v1/filament/(\d+)", path)
        if m:
            f = self.filaments.get(int(m.group(1)))
            if f is None:
                return httpx.Response(404, json={"message": "No filament with ID"})
            if method == "PATCH":
                extra = body.pop("extra", None)
                f.update(body)
                if extra:
                    f["extra"] = {**f["extra"], **extra}   # Spoolman replaces only the named keys
            return httpx.Response(200, json=f)
        if path == "/api/v1/spool" and method == "POST":
            sid = max(self.spools) + 1
            fil = self.filaments[body["filament_id"]]
            self.spools[sid] = {"id": sid, "filament": fil, "location": body.get("location"),
                                "remaining_weight": body.get("remaining_weight"), "extra": {}}
            return httpx.Response(200, json=self.spools[sid])
        if path == "/api/v1/field/filament":
            return httpx.Response(200, json=self.fields)
        if path == "/api/v1/field/filament/td" and method == "POST":
            self.fields.append({"key": "td", "entity_type": "filament", **body})
            return httpx.Response(200, json=self.fields)
        if path == "/api/v1/external/material":
            return httpx.Response(200, json=[{"material": "PLA", "density": 1.24, "extruder_temp": 210,
                                              "bed_temp": 60}])
        if path == "/api/v1/external/filament/search":
            if not self.search_supported:
                return httpx.Response(404, json={"detail": "Not Found"})
            words = request.url.params["query"].lower().split()
            hits = [f for f in self.external
                    if all(w in f"{f['manufacturer']} {f['name']} {f['material']}".lower() for w in words)]
            return httpx.Response(200, json=hits[:int(request.url.params["limit"])])
        if path == "/api/v1/external/filament":
            return httpx.Response(200, json=self.external)
        return super().handler(request)


@pytest.fixture
def env(tmp_path):
    fake = FakeSpoolman()
    app = create_app(settings(tmp_path, base_url="https://spooltag.home.example"),
                     transport=httpx.MockTransport(fake.handler))
    with TestClient(app, base_url="https://spooltag.home.example") as client:
        client.post("/settings/locations", data={"name": "Dry box 1"})
        yield client, fake


def post(client, path, body):
    return client.post(path, json=body, headers=SAME_ORIGIN)


def test_page_and_script_served(env):
    client, _ = env
    page = client.get("/intake")
    assert page.status_code == 200
    assert '<script src="/static/intake.js" defer></script>' in page.text
    assert "Connect TD-1" in page.text and 'href="/intake"' in page.text
    js = client.get("/static/intake.js")
    assert js.headers["content-type"].startswith("text/javascript")
    assert "navigator.serial" in js.text and "innerHTML" not in js.text


def test_intake_needs_admin_when_password_set(env):
    client, _ = env
    client.post("/settings/password", data={"action": "set", "new": "correct horse", "confirm": "correct horse"})
    client.post("/logout")
    r = client.get("/intake", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    r = client.get("/intake/api/catalog", follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/intake/api/spools", json={"filament_id": 10}, headers=SAME_ORIGIN, follow_redirects=False)
    assert r.status_code == 303


def test_catalog(env):
    client, _ = env
    cat = client.get("/intake/api/catalog").json()
    assert cat["td_field"] is True
    assert [v["name"] for v in cat["vendors"]] == ["Bambu Lab", "Overture"]
    jade = next(f for f in cat["filaments"] if f["id"] == 10)
    assert jade["td"] == 2.4 and jade["vendor_id"] == 1 and jade["spools"] == 1
    assert {s["id"] for s in cat["spools"]} == {7, 42}
    assert cat["locations"] == ["Dry box 1"]
    pla = next(m for m in cat["materials"] if m["material"] == "PLA")
    assert pla["density"] == 1.24 and pla["extruder_temp"] == 210          # from SpoolmanDB
    assert any(m["material"] == "PETG" for m in cat["materials"])          # built-in fallback


def test_create_td_field(env):
    client, fake = env
    fake.fields = []
    assert client.get("/intake/api/catalog").json()["td_field"] is False
    assert post(client, "/intake/api/td-field", {}).json() == {"ok": True}
    assert fake.calls[-1] == ("POST", "/api/v1/field/filament/td",
                              {"name": "TD", "field_type": "float", "unit": "mm", "order": 900})
    post(client, "/intake/api/td-field", {})                                  # already there: no second POST
    assert sum(1 for c in fake.calls if c[1] == "/api/v1/field/filament/td") == 1


def test_add_spool_new_vendor_and_filament(env):
    client, fake = env
    r = post(client, "/intake/api/spools", {
        "vendor_name": "VOXELPLA", "td": 1.66,
        "filament": {"name": "Red", "material": "PLA", "color_hex": "#cc0000", "density": 1.24, "weight": 1000,
                     "external_id": "voxelpla_pla_red_1000_175"},
        "location": "Dry box 1", "count": 2})
    assert r.status_code == 200, r.text
    out = r.json()
    assert len(out["spool_ids"]) == 2 and out["next"] == "/intake/added?ids=" + ",".join(map(str, out["spool_ids"]))
    vendor = next(v for v in fake.vendors.values() if v["name"] == "VOXELPLA")
    fil = fake.filaments[out["filament_id"]]
    assert fil["vendor"] == vendor and fil["color_hex"] == "CC0000" and fil["extra"] == {"td": "1.66"}
    assert fil["external_id"] == "voxelpla_pla_red_1000_175" and fil["diameter"] == 1.75
    for sid in out["spool_ids"]:
        assert fake.spools[sid]["remaining_weight"] == 1000 and fake.spools[sid]["location"] == "Dry box 1"
    page = client.get(out["next"]).text
    assert "2 spools added" in page and f"https://spooltag.home.example/s/{out['spool_ids'][0]}" in page
    assert f'/intake?filament={out["filament_id"]}' in page


def test_add_spool_reuses_vendor_by_name(env):
    client, fake = env
    post(client, "/intake/api/spools", {"vendor_name": "bambu lab", "filament": {
        "name": "PETG HF Black", "material": "PETG", "density": 1.27}})
    assert len(fake.vendors) == 2
    assert fake.filaments[11]["vendor"]["id"] == 1


def test_add_roll_of_existing_filament_updates_td(env):
    client, fake = env
    r = post(client, "/intake/api/spools", {"filament_id": 10, "td": 2.6, "update_td": True,
                                            "remaining_weight": 640})
    assert r.status_code == 200
    assert fake.filaments[10]["extra"] == {"td": "2.6", "orca_filament_id": '"GFA00"'}   # other extras kept
    assert fake.spools[r.json()["spool_ids"][0]]["remaining_weight"] == 640
    post(client, "/intake/api/spools", {"filament_id": 10, "td": 9.9, "update_td": False})
    assert fake.filaments[10]["extra"]["td"] == "2.6"


@pytest.mark.parametrize("body", [
    {},                                                                    # neither filament nor new filament
    {"filament_id": 10, "filament": {"name": "x", "material": "PLA", "density": 1.2}},
    {"filament": {"name": "x", "material": "PLA", "density": 1.2}},        # no vendor
])
def test_add_spool_needs_one_filament_and_a_vendor(env, body):
    client, _ = env
    r = post(client, "/intake/api/spools", body)
    assert r.status_code == 400 and r.json()["error"]


@pytest.mark.parametrize("body", [
    {"filament_id": 10, "count": 21},
    {"filament_id": 10, "td": 0},
    {"filament_id": 10, "td": 101},
    {"filament_id": 10, "location": "x" * 65},
    {"filament_id": 10, "comment": "bad\x00char"},
    {"vendor_id": 1, "filament": {"name": "x", "material": "PLA", "density": 1.2, "color_hex": "red"}},
    {"vendor_id": 1, "filament": {"name": " ", "material": "PLA", "density": 1.2}},
    {"vendor_id": 1, "filament": {"name": "x", "material": "PLA", "density": 0}},
])
def test_add_spool_validation(env, body):
    client, fake = env
    before = len(fake.calls)
    assert post(client, "/intake/api/spools", body).status_code == 422
    assert len(fake.calls) == before


def test_spoolman_errors_are_reported(env):
    client, fake = env
    fake.fields = []
    r = post(client, "/intake/api/spools", {"vendor_id": 1, "td": 1.2, "filament": {
        "name": "x", "material": "PLA", "density": 1.2}})
    assert r.status_code == 502 and "Unknown extra field td" in r.json()["error"]
    assert post(client, "/intake/api/spools", {"filament_id": 999}).json()["error"].startswith("Spoolman refused")


def test_measure_updates_filament(env):
    client, fake = env
    r = post(client, "/intake/api/filaments/10/measure", {"td": 2.55, "color_hex": "eeeeee"})
    assert r.status_code == 200 and r.json()["filament"]["td"] == 2.55
    assert fake.filaments[10]["color_hex"] == "EEEEEE"
    assert fake.filaments[10]["extra"] == {"td": "2.55", "orca_filament_id": '"GFA00"'}
    assert post(client, "/intake/api/filaments/10/measure", {}).status_code == 400
    assert post(client, "/intake/api/filaments/10/measure", {"color_hex": "12345"}).status_code == 422
    assert post(client, "/intake/api/filaments/0/measure", {"td": 1}).status_code == 422


def test_spoolmandb_search(env):
    client, fake = env
    hits = client.get("/intake/api/spoolmandb", params={"q": "bambu  jade"}).json()
    assert [h["id"] for h in hits] == ["bambulab_pla_jadewhite_1000_175_n"]
    assert hits[0]["extruder_temp"] == 220
    fake.search_supported = False                                  # older Spoolman: whole-catalogue fallback
    assert [h["id"] for h in client.get("/intake/api/spoolmandb", params={"q": "voxel"}).json()] == \
        ["voxelpla_pla_red_1000_175"]
    assert client.get("/intake/api/spoolmandb", params={"q": "x"}).status_code == 422


def test_cross_site_posts_refused(env):
    client, fake = env
    r = client.post("/intake/api/spools", json={"filament_id": 10}, headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    r = client.post("/intake/api/filaments/10/measure", json={"td": 1},
                    headers={"origin": "https://evil.example", "sec-fetch-site": "same-site"})
    assert r.status_code == 403
    assert not fake.calls


def test_added_page_escapes_names(env):
    client, fake = env
    fake.spools[7]["filament"]["vendor"]["name"] = '<script>alert(1)</script>'
    page = client.get("/intake/added", params={"ids": "7,abc,99999"}).text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
    assert "1 spool added" in page
