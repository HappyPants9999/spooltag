"""End-to-end tests against fake Spoolman and Moonraker servers (httpx MockTransport)."""
import json
import re

import httpx
import pytest

from app.config import LegacyPrinter, Settings
from app.main import create_app as _create_app
from app.store import Printer, Store

BASE = "http://spools.lan:7913"
# Fake DNS: every backend name is on the LAN, so the outgoing-request guard lets it through.
FAKE_DNS = {"spoolman": "10.0.0.10", "printer": "10.0.0.20", "v0": "10.0.0.21", "bambuddy": "10.0.0.30",
            "x": "10.0.0.40", "b": "10.0.0.41", "metadata.evil": "169.254.169.254", "public.example": "93.184.215.14"}


async def fake_resolve(host: str, port: int) -> list[str]:
    if host in FAKE_DNS:
        return [FAKE_DNS[host]]
    raise OSError(f"unknown host {host}")


def create_app(s, transport=None, resolver=fake_resolve):
    return _create_app(s, transport=transport, resolver=resolver)


def TestClient(app, **kw):  # noqa: N802 - every test client talks to the app by its real host name
    from fastapi.testclient import TestClient as _TC
    kw.setdefault("base_url", BASE)
    return _TC(app, **kw)


def backend_host(request: httpx.Request) -> str:
    """Connections are pinned to the checked IP, so the backend name is in the Host header."""
    return request.headers["host"].split(":")[0]


class FakeBackends:
    """Spoolman at host 'spoolman'; Moonraker at hosts 'printer' (SV08) and 'v0'; Bambuddy at 'bambuddy'."""

    def __init__(self):
        self.spools = {
            42: {"id": 42, "location": "Dry rack", "remaining_weight": 812.4,
                 "filament": {"name": "Galaxy Blue", "material": "PLA", "color_hex": "1E88E5",
                              "settings_extruder_temp": 210, "settings_bed_temp": 60,
                              "vendor": {"name": "Overture"}, "extra": {}},
                 "extra": {"orca_filament_id": '"P42abc"'}},
            7: {"id": 7, "location": "Shelf", "remaining_weight": 1000,
                "filament": {"name": "Black", "material": "ASA", "color_hex": "000000",
                             "vendor": {"name": "Polymaker"}}},
        }
        self.lanes: dict[str, dict] = {"printer": {}, "v0": {}}
        self.gcode: dict[str, list[str]] = {"printer": [], "v0": []}
        self.down: set[str] = set()
        self.ams: dict[tuple[int, int, int], int] = {}     # (printer_id, ams_id, tray_id) -> spool id
        self.bambuddy_calls: list[tuple[str, str, dict]] = []
        self.bambuddy_error: tuple[int, str] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        host = backend_host(request)
        if host == "spoolman":
            m = re.fullmatch(r"/api/v1/spool/(\d+)", url.path)
            if m:
                sid = int(m.group(1))
                if sid not in self.spools:
                    return httpx.Response(404, json={"message": "not found"})
                if request.method == "PATCH":
                    self.spools[sid].update(json.loads(request.content))
                return httpx.Response(200, json=self.spools[sid])
            if url.path == "/api/v1/spool":
                spools = list(self.spools.values())
                if "location" in url.params:
                    spools = [s for s in spools if s.get("location") == url.params["location"]]
                return httpx.Response(200, json=spools)
        if host in self.lanes:
            if host in self.down:
                raise httpx.ConnectError("refused", request=request)
            lanes = self.lanes[host]
            if url.path == "/server/database/item":
                if request.method == "GET":
                    if not lanes:
                        return httpx.Response(404, json={"error": {"message": "Namespace not found"}})
                    return httpx.Response(200, json={"result": {"namespace": "lane_data", "value": lanes}})
                if request.method == "POST":
                    body = json.loads(request.content)
                    lanes[body["key"]] = body["value"]
                    return httpx.Response(200, json={"result": body})
                if request.method == "DELETE":
                    lanes.pop(url.params["key"], None)
                    return httpx.Response(200, json={"result": {}})
            if url.path == "/printer/gcode/script":
                self.gcode[host].append(json.loads(request.content)["script"])
                return httpx.Response(200, json={"result": "ok"})
        if host == "bambuddy":
            return self.bambuddy(request)
        return httpx.Response(500, json={"unexpected": str(url)})

    def bambuddy(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if "bambuddy" in self.down:
            raise httpx.ConnectError("refused", request=request)
        if request.headers.get("x-api-key") != "bb_test":
            return httpx.Response(401, json={"detail": "Invalid API key"})
        base = "/api/v1/spoolman/inventory/slot-assignments"
        body = json.loads(request.content) if request.content else {}
        self.bambuddy_calls.append((request.method, url.path, body))
        if request.method == "GET" and url.path == base + "/all":
            pid = int(url.params["printer_id"])
            return httpx.Response(200, json=[
                {"printer_id": p, "ams_id": a, "tray_id": t, "spoolman_spool_id": s,
                 "printer_name": "P1S", "ams_label": None}
                for (p, a, t), s in self.ams.items() if p == pid])
        if request.method == "POST" and url.path == base:
            if self.bambuddy_error:
                code, detail = self.bambuddy_error
                return httpx.Response(code, json={"detail": detail})
            assert body["move"] is True
            sid = body["spoolman_spool_id"]
            self.ams = {k: v for k, v in self.ams.items() if v != sid}
            self.ams[(body["printer_id"], body["ams_id"], body["tray_id"])] = sid
            return httpx.Response(200, json={"ok": True})
        m = re.fullmatch(base + r"/(\d+)", url.path)
        if request.method == "DELETE" and m:
            sid = int(m.group(1))
            self.ams = {k: v for k, v in self.ams.items() if v != sid}
            return httpx.Response(200, json={"id": sid})
        return httpx.Response(500, json={"unexpected": str(url)})


def settings(tmp_path, **kw) -> Settings:
    base = dict(spoolman_url="http://spoolman:8000", base_url="http://spools.lan:7913",
                location_format="{printer} T{tool}", unload_location="Dry rack", pending_timeout=120,
                data_dir=str(tmp_path),
                legacy_printer=LegacyPrinter("SV08", "http://printer:7125", "", 8, True, False))
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def env(tmp_path):
    fake = FakeBackends()
    app = create_app(settings(tmp_path), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        client.post("/settings/printers", data={"name": "Voron V0", "slug": "v0", "num_tools": "1",
                                                "moonraker_url": "http://v0:7125"})
        client.post("/settings/locations", data={"name": "Dry box 1"})
        yield client, fake


# Loading tools -------------------------------------------------------------------------------

def test_legacy_env_becomes_first_printer(env):
    client, _ = env
    page = client.get("/settings").text
    assert "SV08" in page and "/t/sv08/" in page and "Voron V0" in page


def test_spool_then_tool_loads(env):
    client, fake = env
    assert "Now scan a tool or storage tag" in client.get("/s/42").text
    r = client.get("/t/sv08/3")
    assert "✓ Loaded" in r.text
    lane = fake.lanes["printer"]["T3"]
    assert lane["lane"] == "3" and lane["spool_id"] == 42
    assert lane["material"] == "PLA" and lane["color"] == "#1E88E5"
    assert lane["nozzle_temp"] == 210 and lane["filament_id"] == "P42abc"
    assert fake.spools[42]["location"] == "SV08 T3"
    assert fake.gcode["printer"] == ["SAVE_VARIABLE VARIABLE=t3__spool_id VALUE=42"]


def test_tool_then_spool_and_legacy_url(env):
    client, fake = env
    assert "Now scan a spool tag" in client.get("/t/T5").text      # 0.1 tag → first printer
    assert "✓ Loaded" in client.get("/s/7").text
    assert fake.lanes["printer"]["T5"]["spool_id"] == 7
    assert "filament_id" not in fake.lanes["printer"]["T5"]


def test_second_printer(env):
    client, fake = env
    client.get("/s/7"); client.get("/t/v0/0")
    assert fake.lanes["v0"]["T0"]["spool_id"] == 7
    assert fake.spools[7]["location"] == "Voron V0 T0"
    assert fake.gcode["v0"] == []                                   # Klipper vars off for this printer


def test_move_between_printers_removes_old_lane(env):
    client, fake = env
    client.get("/s/42"); client.get("/t/sv08/2")
    client.get("/s/42"); client.get("/t/v0/0")
    assert "T2" not in fake.lanes["printer"] and fake.lanes["v0"]["T0"]["spool_id"] == 42
    assert "SAVE_VARIABLE VARIABLE=t2__spool_id VALUE=None" in fake.gcode["printer"]


def test_replacing_spool_moves_old_one(env):
    client, fake = env
    client.get("/s/7"); client.get("/t/sv08/2")
    client.get("/s/42"); client.get("/t/sv08/2")
    assert fake.lanes["printer"]["T2"]["spool_id"] == 42
    assert fake.spools[7]["location"] == "Dry rack"


def test_removes_duplicate_key_for_same_lane(env):
    client, fake = env
    fake.lanes["printer"]["lane3"] = {"lane": "3", "spool_id": 7, "material": "ASA"}
    client.get("/s/42"); client.get("/t/sv08/3")
    assert "lane3" not in fake.lanes["printer"] and fake.lanes["printer"]["T3"]["spool_id"] == 42


def test_offline_printer_is_partial_and_other_printer_offline_is_fine(env):
    client, fake = env
    fake.down.add("v0")
    client.get("/s/42")
    r = client.get("/t/sv08/1")
    assert "✓ Loaded</h1>" in r.text and "Voron V0 not reachable" in r.text
    fake.down = {"printer"}
    client.get("/s/7")
    r = client.get("/t/sv08/4")
    assert "Loaded with problems" in r.text and "is the printer on?" in r.text
    assert fake.spools[7]["location"] == "SV08 T4"


# Storage ----------------------------------------------------------------------------------

def test_store_spool_removes_it_from_printer(env):
    client, fake = env
    client.get("/s/42"); client.get("/t/sv08/6")
    assert "Scan a spool to store it here" in client.get("/l/dry-box-1").text
    r = client.get("/s/42")
    assert "✓ Stored" in r.text
    assert fake.spools[42]["location"] == "Dry box 1"
    assert "T6" not in fake.lanes["printer"]


def test_spool_then_location_and_contents(env):
    client, fake = env
    client.get("/s/7")
    assert "✓ Stored" in client.get("/l/dry-box-1").text
    page = client.get("/locations/dry-box-1").text
    assert "#7 Polymaker ASA Black" in page and "#42" not in page
    assert "1 spool" in client.get("/").text


# Errors, status, tags, settings ------------------------------------------------------------

def test_unknown_things(env):
    client, _ = env
    assert client.get("/s/999").status_code == 404
    assert client.get("/t/sv08/8").status_code == 404
    assert client.get("/t/v0/1").status_code == 404
    assert client.get("/t/nope/0").status_code == 404
    assert client.get("/l/nope").status_code == 404


def test_status_tags_and_clear(env):
    client, fake = env
    client.get("/s/42"); client.get("/t/sv08/0")
    page = client.get("/").text
    assert "SV08" in page and "Voron V0" in page and "#42" in page and "Dry box 1" in page
    tags = client.get("/tags").text
    for url in ("/t/sv08/7", "/t/v0/0", "/l/dry-box-1", "/s/42"):
        assert "http://spools.lan:7913" + url in tags
    r = client.post("/p/sv08/tools/0/clear", follow_redirects=False)
    assert r.status_code == 303 and "T0" not in fake.lanes["printer"]
    assert fake.spools[42]["location"] == "Dry rack"


def test_settings_validation_and_edit(env):
    client, _ = env
    bad = client.post("/settings/printers", data={"name": "X", "slug": "v0", "num_tools": "1",
                                                  "moonraker_url": "http://x:7125"})
    assert bad.status_code == 400 and "already used" in bad.text
    assert client.post("/settings/printers", data={"name": "X", "num_tools": "1",
                                                   "moonraker_url": "x:7125"}).status_code == 400
    assert client.post("/settings/locations", data={"name": "dry box 1"}).status_code == 400
    r = client.post("/settings/printers", data={"name": "Voron V0.2", "slug": "v0", "mode": "edit",
                                                "num_tools": "1", "moonraker_url": "http://v0:7125"})
    assert r.status_code == 200 and "Voron V0.2 saved." in r.text
    client.post("/settings/locations/dry-box-1/delete")
    assert client.get("/l/dry-box-1").status_code == 404


def test_upgrade_from_01_database(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "spooltag.db")
    db.execute("CREATE TABLE pending (id INTEGER PRIMARY KEY, kind TEXT, value INTEGER, ts REAL)")
    db.execute("CREATE TABLE log (ts REAL, spool_id INTEGER, tool INTEGER, action TEXT, detail TEXT)")
    db.execute("INSERT INTO log VALUES (1, 42, 3, 'assign', 'old')")
    db.commit(); db.close()
    store = Store(str(tmp_path))
    assert store.recent()[0][2] == "T3"
    store.set_pending("phone-a", "spool", "42")
    assert store.get_pending("phone-a", 60).ref == "42"
    assert store.get_pending("phone-b", 60) is None


def test_label_skips_name_equal_to_material():
    from app.clients import spool_label
    spool = {"id": 1, "filament": {"name": "ABS", "material": "ABS", "vendor": {"name": "Bambu Lab"}}}
    assert spool_label(spool) == "Bambu Lab ABS"


def test_pending_expires(tmp_path):
    fake = FakeBackends()
    app = create_app(settings(tmp_path, pending_timeout=-1), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        client.get("/s/42")
        assert "Now scan a spool tag" in client.get("/t/sv08/3").text
        assert "T3" not in fake.lanes["printer"]


def test_no_printers(tmp_path):
    fake = FakeBackends()
    app = create_app(settings(tmp_path, legacy_printer=None), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        assert "Add one in Settings" in client.get("/").text
        assert client.get("/t/3").status_code == 404


# Bambu AMS via Bambuddy ------------------------------------------------------------------------

@pytest.fixture
def ams(env):
    client, fake = env
    r = client.post("/settings/printers", data={"kind": "bambuddy", "name": "P1S", "slug": "p1s",
                                                "num_tools": "4", "moonraker_url": "http://bambuddy:8000/",
                                                "api_key": "bb_test", "remote_id": "3"})
    assert r.status_code == 200 and "P1S added." in r.text
    return client, fake


def test_ams_slot_assigns_through_bambuddy(ams):
    client, fake = ams
    client.get("/s/42"); client.get("/t/sv08/1")                    # start in an SV08 tool
    client.get("/s/42")
    r = client.get("/t/p1s/2")
    assert "✓ Loaded" in r.text and "Bambuddy assigned #42 to P1S AMS 2" in r.text
    assert fake.ams == {(3, 0, 1): 42}
    assert fake.spools[42]["location"] == "P1S AMS 2"
    assert "T1" not in fake.lanes["printer"]                         # one place only
    assert not any(m == "DELETE" for m, _, _ in fake.bambuddy_calls)  # move=True handled the AMS


def test_ams_slot_then_spool_and_replace(ams):
    client, fake = ams
    client.get("/s/7"); client.get("/t/p1s/4")
    assert "Now scan a spool tag" in client.get("/t/p1s/4").text
    assert "✓ Loaded" in client.get("/s/42").text
    assert fake.ams == {(3, 0, 3): 42}
    assert fake.spools[7]["location"] == "Dry rack"                 # pushed out → UNLOAD_LOCATION


def test_ams_spool_moved_to_klipper_or_storage_leaves_ams(ams):
    client, fake = ams
    client.get("/s/42"); client.get("/t/p1s/1")
    r = (client.get("/s/42"), client.get("/t/v0/0"))[1]
    assert "Removed #42 from P1S AMS 1" in r.text and fake.ams == {}
    client.get("/s/7"); client.get("/t/p1s/3")
    client.get("/s/7"); client.get("/l/dry-box-1")
    assert fake.ams == {} and fake.spools[7]["location"] == "Dry box 1"


def test_ams_status_tags_clear_and_bounds(ams):
    client, fake = ams
    client.get("/s/42"); client.get("/t/p1s/1")
    page = client.get("/").text
    assert "AMS via Bambuddy" in page and "AMS 1" in page and "AMS 4" in page and "#42" in page
    tags = client.get("/tags").text
    assert all(f"http://spools.lan:7913/t/p1s/{n}" in tags for n in range(1, 5))
    assert "/t/p1s/0" not in tags
    assert client.get("/t/p1s/0").status_code == 404 and client.get("/t/p1s/5").status_code == 404
    client.post("/p/p1s/tools/1/clear")
    assert fake.ams == {} and fake.spools[42]["location"] == "Dry rack"


def test_ams_errors(ams):
    client, fake = ams
    fake.bambuddy_error = (400, "Spoolman integration is not enabled")
    client.get("/s/42")
    r = client.get("/t/p1s/1")
    assert "Loaded with problems" in r.text and "Spoolman integration is not enabled" in r.text
    fake.bambuddy_error = None
    fake.down.add("bambuddy")
    client.get("/s/7")
    r = client.get("/t/sv08/2")                                     # AMS offline doesn't block Klipper
    assert "✓ Loaded, but check below" in r.text and "⚠ P1S (Bambuddy) not reachable" in r.text
    assert "Bambuddy unreachable" in client.get("/").text


def test_klipper_printer_off_warns_only_if_the_spool_was_in_it(env):
    client, fake = env
    client.get("/s/42"); client.get("/t/v0/0")
    fake.down.add("v0")
    client.get("/s/42")
    r = client.get("/l/dry-box-1")
    assert "✓ Stored, but check below" in r.text and "#42 was last in Voron V0 T0" in r.text
    assert "<small>unknown</small>" in client.get("/").text          # off isn't the same as empty


# Following what Bambuddy does by itself (RFID) ------------------------------------------------

EDIT = {"kind": "bambuddy", "name": "P1S", "slug": "p1s", "mode": "edit", "num_tools": "4",
        "moonraker_url": "http://bambuddy:8000", "remote_id": "3"}


def follow(client):
    client.portal.call(client.app.state.service.follow_ams)


@pytest.fixture
def followed(ams):
    client, fake = ams
    client.post("/settings/printers", data={**EDIT, "follow_ams": "on"})
    follow(client)                                                  # first look: empty AMS
    return client, fake


def test_follow_is_off_by_default_and_saved(ams):
    client, fake = ams
    fake.ams[(3, 0, 1)] = 42
    follow(client); follow(client)
    assert fake.spools[42]["location"] == "Dry rack"
    assert "name=\"follow_ams\" checked" not in client.get("/settings").text
    client.post("/settings/printers", data={**EDIT, "follow_ams": "on"})
    assert "name=\"follow_ams\" checked" in client.get("/settings").text


def test_follow_rfid_load_move_and_unload(followed):
    client, fake = followed
    fake.ams[(3, 0, 1)] = 42
    follow(client)
    assert fake.spools[42]["location"] == "P1S AMS 2"
    assert "ams-load" in client.get("/").text
    fake.ams = {(3, 0, 3): 42}                                      # moved to another slot
    follow(client)
    assert fake.spools[42]["location"] == "P1S AMS 4"
    fake.ams = {}
    follow(client)
    assert fake.spools[42]["location"] == "Dry rack"                # the unload location


def test_follow_clears_location_without_an_unload_location(followed):
    client, fake = followed
    client.app.state.service.s.unload_location = ""
    fake.ams[(3, 0, 0)] = 42
    follow(client)
    fake.ams = {}
    follow(client)
    assert fake.spools[42]["location"] is None


def test_follow_takes_the_spool_out_of_a_klipper_tool(followed):
    client, fake = followed
    client.get("/s/42"); client.get("/t/sv08/3")
    fake.ams[(3, 0, 0)] = 42
    follow(client)
    assert fake.lanes["printer"] == {} and fake.ams == {(3, 0, 0): 42}


def test_follow_does_not_undo_scans(followed):
    client, fake = followed
    fake.ams[(3, 0, 1)] = 42
    follow(client)
    client.get("/s/42"); client.get("/l/dry-box-1")                 # takes it out of Bambuddy too
    follow(client)
    assert fake.spools[42]["location"] == "Dry box 1"
    fake.ams[(3, 0, 1)] = 7
    follow(client)
    fake.down.add("bambuddy")
    client.get("/s/7")
    assert "⚠ P1S (Bambuddy) not reachable" in client.get("/l/dry-box-1").text
    fake.down.clear()                                               # Bambuddy still lists 7, unchanged
    follow(client)
    assert fake.spools[7]["location"] == "Dry box 1"
    assert "Spoolman: Dry box 1" in client.get("/").text            # and the page shows they disagree


def test_follow_first_look_only_fills_missing_locations(ams):
    client, fake = ams
    fake.spools[7]["location"] = None
    fake.ams = {(3, 0, 0): 7, (3, 0, 1): 42}
    client.post("/settings/printers", data={**EDIT, "follow_ams": "on"})
    follow(client)
    assert fake.spools[7]["location"] == "P1S AMS 1" and fake.spools[42]["location"] == "Dry rack"


def test_follow_retries_after_an_error_and_survives_a_restart(followed, tmp_path):
    client, fake = followed
    fake.ams[(3, 0, 1)] = 42
    fake.down.add("bambuddy")
    follow(client)
    assert fake.spools[42]["location"] == "Dry rack"
    fake.down.clear()
    again = create_app(settings(tmp_path), transport=httpx.MockTransport(fake.handler))
    with TestClient(again) as second:                               # loaded while spooltag was down
        follow(second)
    assert fake.spools[42]["location"] == "P1S AMS 2"


def test_follow_gives_way_to_a_scan_that_started_meanwhile(followed):
    client, fake = followed
    service = client.app.state.service
    fake.ams[(3, 0, 1)] = 42
    real = service.spoolman.spool

    async def spool(spool_id):
        service._scans_started += 1                                 # a scan comes in during the read
        return await real(spool_id)
    service.spoolman.spool = spool
    follow(client)
    assert fake.spools[42]["location"] == "Dry rack"
    service.spoolman.spool = real
    follow(client)                                                  # next look catches up
    assert fake.spools[42]["location"] == "P1S AMS 2"


def test_follow_loop_runs_in_the_app(ams, monkeypatch, tmp_path):
    import time
    import app.main as main
    client, fake = ams
    client.post("/settings/printers", data={**EDIT, "follow_ams": "on"})
    monkeypatch.setattr(main, "FOLLOW_SECONDS", 0.02)
    fake.spools[42]["location"] = None
    fake.ams[(3, 0, 1)] = 42
    with TestClient(create_app(settings(tmp_path), transport=httpx.MockTransport(fake.handler))):
        end = time.time() + 3
        while fake.spools[42]["location"] is None and time.time() < end:
            time.sleep(0.02)
    assert fake.spools[42]["location"] == "P1S AMS 2"


def test_backup_leaves_out_what_the_ams_held(followed, tmp_path):
    import sqlite3
    client, _ = followed
    data = client.post("/settings/backup").content
    db = sqlite3.connect(":memory:")
    db.deserialize(data)
    assert "ams_seen" not in {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    assert db.execute("SELECT follow_ams FROM printers WHERE slug = 'p1s'").fetchone() == (1,)
    r = client.post("/settings/restore", files={"backup": ("b.db", data)}, data={"confirm_replace": "on"})
    assert r.status_code == 200, r.text
    assert client.app.state.service.store.ams_seen("p1s") is None   # so the next look is a first look
    follow(client)
    assert client.app.state.service.store.ams_seen("p1s") == {}


def test_ams_settings_need_bambuddy_id(env):
    client, _ = env
    r = client.post("/settings/printers", data={"kind": "bambuddy", "name": "P1S", "num_tools": "4",
                                                "moonraker_url": "http://bambuddy:8000"})
    assert r.status_code == 400 and "id in Bambuddy" in r.text


def test_upgrade_adds_printer_kind(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "spooltag.db")
    db.execute("CREATE TABLE printers (slug TEXT PRIMARY KEY, name TEXT NOT NULL, moonraker_url TEXT NOT NULL,"
               " api_key TEXT NOT NULL DEFAULT '', num_tools INTEGER NOT NULL, save_variables INTEGER NOT NULL"
               " DEFAULT 0, macro_variable INTEGER NOT NULL DEFAULT 0, position INTEGER NOT NULL DEFAULT 0)")
    db.execute("INSERT INTO printers VALUES ('sv08', 'SV08', 'http://printer:7125', '', 8, 1, 0, 1)")
    db.commit(); db.close()
    p = Store(str(tmp_path)).printer("sv08")
    assert p.kind == "moonraker" and not p.is_ams and list(p.tool_numbers()) == list(range(8))


# General settings ----------------------------------------------------------------------------

GENERAL = {"spoolman_url": "http://spoolman:8000/", "base_url": "http://tags.lan:7913",
           "location_format": "{printer} tool {tool}", "unload_location": "Shelf",
           "pending_timeout": "300", "timezone": "America/Denver", "extra_hosts": "spools.lan"}


def test_general_settings_saved_and_applied(env):
    client, fake = env
    page = client.get("/settings").text
    assert page.index("General") < page.index("Printers") and 'value="http://spools.lan:7913"' in page
    r = client.post("/settings/general", data=GENERAL)
    assert r.status_code == 200 and "General settings saved." in r.text
    assert 'value="America/Denver"' in r.text and 'value="Shelf"' in r.text
    assert "http://tags.lan:7913/t/sv08/0" in client.get("/tags").text
    client.get("/s/42")
    assert "Loaded" in client.get("/t/sv08/2").text
    assert fake.spools[42]["location"] == "SV08 tool 2"
    client.get("/s/7")
    client.get("/t/sv08/2")
    assert fake.spools[42]["location"] == "Shelf"          # the replaced spool's unload location


def test_general_settings_validation(env):
    client, _ = env
    for key, value in (("spoolman_url", "spoolman:8000"), ("base_url", "tags.lan"),
                       ("location_format", "{printer} {slot}"), ("location_format", "{0}"),
                       ("pending_timeout", "5"), ("pending_timeout", "abc"), ("timezone", "Mars/Base")):
        r = client.post("/settings/general", data={**GENERAL, key: value})
        assert r.status_code == 400, (key, value)
    assert 'value="http://spools.lan:7913"' in client.get("/settings").text   # nothing saved


def test_saved_settings_beat_env_on_restart(tmp_path):
    fake = FakeBackends()
    with TestClient(create_app(settings(tmp_path), transport=httpx.MockTransport(fake.handler))) as client:
        client.post("/settings/general", data=GENERAL)
    restarted = create_app(settings(tmp_path, base_url="http://from-env:1", unload_location="Env rack"),
                           transport=httpx.MockTransport(fake.handler))
    with TestClient(restarted) as client:
        page = client.get("/settings").text
        assert 'value="http://tags.lan:7913"' in page and 'value="Shelf"' in page
        assert "from-env" not in page and "Env rack" not in page


# INDX_SET_SPOOL ----------------------------------------------------------------------------

def _indx_on(client, slug="sv08", **extra):
    data = {"mode": "edit", "slug": slug, "name": "SV08", "num_tools": "8",
            "moonraker_url": "http://printer:7125", "indx_spool": "on"}
    data.update(extra)
    assert client.post("/settings/printers", data=data).status_code in (200, 303)


def test_indx_spool_set_on_load_and_cleared_on_move_and_clear(env):
    client, fake = env
    _indx_on(client)
    assert 'name="indx_spool" checked' in client.get("/settings").text
    client.get("/s/42"); client.get("/t/sv08/3")
    assert fake.gcode["printer"][-1] == "INDX_SET_SPOOL TOOL=3 ID=42"
    client.get("/s/42"); client.get("/l/dry-box-1")                 # stocked → tool forgets it
    assert fake.gcode["printer"][-1] == "INDX_SET_SPOOL TOOL=3 ID=0"
    client.get("/s/7"); client.get("/t/sv08/5")
    fake.gcode["printer"].clear()
    client.post("/p/sv08/tools/5/clear")
    assert fake.gcode["printer"] == ["INDX_SET_SPOOL TOOL=5 ID=0"]


def test_indx_spool_off_by_default(env):
    client, fake = env
    client.get("/s/7"); client.get("/t/v0/0")
    assert not any("INDX_SET_SPOOL" in g for g in fake.gcode["v0"] + fake.gcode["printer"])
