"""Writing NFC tags with a computer's reader: the real helper against the real app, with simulated tags."""
import importlib.util
import os
import sqlite3

import httpx
import pytest

from app import writers
from tests.test_app import BASE, FakeBackends, TestClient, create_app, settings

spec = importlib.util.spec_from_file_location("spooltag_writer", writers.HELPER_PATH)
sw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sw)

NTAG = {213: 0x12, 215: 0x3E, 216: 0x6D}
FACTORY = bytes.fromhex("0103a00c340300fe")          # what a new NTAG213 sticker holds


class FakeTag:
    """The memory of an NTAG21x behind a PC/SC reader."""

    def __init__(self, uid="04a1b2c3d4e5f6", kind=213, data=FACTORY, locked=False, gone_after=None):
        self.uid, self.writes, self.gone_after = bytes.fromhex(uid), [], gone_after
        u = self.uid
        self.mem = bytearray(u[:3] + b"\x00" + u[3:7] + b"\x00\x48" + (b"\xff\xff" if locked else b"\0\0")
                             + bytes([0xE1, 0x10, NTAG[kind], 0]) + data.ljust(NTAG[kind] * 8, b"\0") + bytes(20))

    def send(self, apdu):
        if apdu[:2] == b"\xff\xca":
            return self.uid, 0x9000
        page = apdu[3] * 4
        if apdu[:2] == b"\xff\xb0":
            return bytes(self.mem[page:page + 16]), 0x9000
        assert apdu[:2] == b"\xff\xd6" and apdu[4] == 4 and len(apdu) == 9 and apdu[3] >= 4   # never lock bits
        if self.gone_after is not None and len(self.writes) >= self.gone_after:
            raise sw.TagGone()
        self.writes.append(apdu[3])
        self.mem[page:page + 4] = apdu[5:]
        return b"", 0x9000

    def close(self):
        pass

    @property
    def data(self):
        return bytes(self.mem[16:])


def holding(url, **kw):
    tag = FakeTag(**kw)
    sw.Tag(tag).write(url, 5)
    tag.writes.clear()
    return tag


def read(tag):
    return sw.Tag(tag).content()[1]


# The tag format ------------------------------------------------------------------------------------

def test_url_encoding_matches_the_ndef_standard():
    assert sw.encode_url("https://a.b/s/1") == b"\xd1\x01\x08U\x04a.b/s/1"
    assert sw.encode_url("http://www.a.b/s/1") == b"\xd1\x01\x08U\x01a.b/s/1"


@pytest.mark.parametrize("kind", NTAG)
@pytest.mark.parametrize("start", range(0, 9))
@pytest.mark.parametrize("length", [20, 60, 120])
def test_write_and_read_back_at_any_offset(kind, start, length):
    url = ("http://spools.lan:7913/" + "x" * length)[:length - 4] + "/s/7"
    tag = FakeTag(kind=kind, data=bytes(start))
    sw.Tag(tag).write(url, start)
    assert tag.data[:start] == bytes(start)
    at, message = sw.find_message(tag.data)
    assert at == start and sw.describe(message) == url == read(tag)
    assert tag.data[start + 2 + len(message)] == 0xFE


def test_factory_lock_control_block_is_kept():
    tag = FakeTag()
    t = sw.Tag(tag)
    assert t.content() == (5, "")
    t.write("http://10.0.0.5:7913/s/42", 5)
    assert tag.data[:5] == FACTORY[:5] and read(tag) == "http://10.0.0.5:7913/s/42"


@pytest.mark.parametrize("stop", range(0, 9))
def test_tag_pulled_away_never_holds_a_wrong_address(stop):
    old, new = "http://10.0.0.5:7913/s/1", "http://10.0.0.5:7913/s/42"
    tag = holding(old)
    tag.gone_after = stop
    with pytest.raises(sw.TagGone):
        sw.Tag(tag).write(new, 5)
        raise sw.TagGone
    assert read(tag) in (old, "", new)


def test_other_content_is_described_not_called_blank():
    text = b"\x03\x0b\xd1\x01\x07T\x02enHall\xfe"
    assert read(FakeTag(data=text)) == "the text “Hall”"
    assert read(FakeTag(data=b"\x99garbage")) == "data that isn't a web address"
    assert read(FakeTag(data=b"")) == "" and read(FakeTag(data=b"\x03\x03\xd0\0\0\xfe")) == ""


def test_unsupported_tags():
    class Classic(FakeTag):
        def send(self, apdu):
            return (self.uid[:4], 0x9000) if apdu[1] == 0xCA else (b"", 0x6300)
    with pytest.raises(sw.TagError, match="NTAG213"):
        sw.Tag(Classic())
    blank = FakeTag()
    blank.mem[12:16] = bytes(4)                                     # would need a one-way change: refuse
    with pytest.raises(sw.TagError, match="isn't set up"):
        sw.Tag(blank)


def test_reader_choice():
    names = ["ACS ACR1252 1S CL Reader [SAM] 01 00", "ACS ACR1252 1S CL Reader [PICC] 00 00", "Gemalto PC Twin 02 00"]
    assert "PICC" in sw.pick_reader(names) and "Gemalto" in sw.pick_reader(names, "gemalto")
    assert sw.pick_reader(names, "omnikey") is None and sw.pick_reader([]) is None


def test_only_spooltag_addresses_are_written():
    for ok in ("http://10.0.0.5:7913/s/1", "https://spools.lan/t/sv08/7", "https://x.y/tags/l/dry-box-1"):
        assert sw.TAG_URL_RE.match(ok)
    for bad in ("http://evil/x", "javascript:/s/1", "http://u@h/s/1", "http://h/s/1?x=/s/1", "http://h/s/1\n"):
        assert not sw.TAG_URL_RE.match(bad) or bad.endswith("\n")


# Server and helper together --------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Desk:
    """One computer: the real helper, with a simulated reader and a clock the tests move."""

    def __init__(self, client, clock, name):
        self.client, self.clock, self.name = client, clock, name
        self.tag, self.readers_list, self.script, self.offline = None, ["ACS ACR122U PICC Interface 00 00"], [], False
        page = client.post("/settings/writers/pair").text
        code = page.split('<div class="big"><code>')[1][:9]
        r = client.post("/api/writer/pair", json={"code": code.lower(), "name": name})
        assert r.status_code == 200, r.text
        self.token, self.code = r.json()["token"], code
        self.helper = sw.Helper(self, lambda: self, say=lambda t: None, clock=clock, sleep=self.sleep)
        self.id = next(w["id"] for w in client.get("/api/writers").json()["writers"] if w["name"] == name)

    # what the helper uses
    def post(self, path, body):
        if self.offline:
            raise sw.ServerError("offline")
        r = self.client.post(path, json=body, headers={"Authorization": "Bearer " + self.token})
        if r.status_code == 401:
            raise sw.Revoked(r.json()["error"])
        if r.status_code >= 400:
            raise sw.ServerError(r.json()["error"])
        return r.json()

    def readers(self):
        return self.readers_list

    def connect(self, reader):
        if self.tag is None:
            raise sw.TagGone()
        return self.tag

    def sleep(self, seconds):
        self.clock.now += seconds
        if self.script and self.clock.now >= self.script[0][0]:
            self.script.pop(0)[1]()

    # what the tests use
    def after(self, seconds, action):
        self.script.append((self.clock.now + seconds, action))

    def put(self, tag):
        self.tag = tag

    def ask(self, path="/s/42", **kw):
        return self.client.post("/api/writer-jobs", json={"writer": self.id, "path": path, **kw})

    def state(self, job):
        return self.client.get(f"/api/writer-jobs/{job['id']}").json()


@pytest.fixture
def world(tmp_path, monkeypatch):
    clock, fake = Clock(), FakeBackends()
    monkeypatch.setattr(writers.Hub.__init__, "__defaults__", (clock,))
    app = create_app(settings(tmp_path), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        client.post("/settings/locations", data={"name": "Dry box 1"})
        yield client, clock


@pytest.fixture
def desk(world):
    d = Desk(*world, "Haven")
    d.helper.poll()
    return d


def test_nothing_shows_until_a_computer_is_paired(world):
    client, clock = world
    page = client.get("/tags").text
    assert "Write tag<" not in page and "writer.js" not in page and "Write tags with" not in page
    assert "writer.js" not in client.get("/settings").text
    Desk(client, clock, "Haven")
    page = client.get("/tags").text
    assert 'data-write="/s/42" data-label="#42 ' in page and 'data-write="/t/sv08/3" data-label="SV08 T3"' in page
    assert 'data-write="/l/dry-box-1"' in page and ">Haven</option>" in page and "/static/writer.js?v=" in page
    assert "Write all these tags" in client.get("/intake/added?ids=42,7").text


def test_write_a_blank_tag(desk):
    job = desk.ask().json()
    desk.put(FakeTag())
    desk.helper.poll()
    assert read(desk.tag) == BASE + "/s/42"
    assert desk.state(job)["state"] == "written"
    assert "write-tag" in desk.client.get("/").text and "with Haven" in desk.client.get("/").text


def test_tool_and_storage_tags_and_bad_paths(desk):
    for path in ("/t/sv08/3", "/l/dry-box-1"):
        desk.put(FakeTag())
        assert desk.ask(path).status_code == 200
        desk.helper.poll()
        assert read(desk.tag) == BASE + path
    for path in ("/t/sv08/99", "/t/nope/1", "/l/nope", "/s/0", "/settings", "http://evil/s/1", ""):
        assert desk.ask(path).status_code == 400


def test_named_writers_only_get_their_own_jobs(world):
    haven, dusk = Desk(*world, "Haven"), Desk(*world, "duskleaf")
    haven.helper.poll(); dusk.helper.poll()
    haven.put(FakeTag()); dusk.put(FakeTag(uid="04000000000001"))
    job = dusk.ask("/s/7").json()
    haven.helper.poll()
    assert read(haven.tag) == ""
    assert haven.post(f"/api/writer/jobs/{job['id']}", {"event": "start", "uid": "aa", "replaces": False}) == {
        "active": False, "go": False}
    dusk.helper.poll()
    assert read(dusk.tag) == BASE + "/s/7"


def test_status_shows_connection_and_reader(desk):
    def status():
        return desk.client.get("/api/writers").json()["writers"][0]
    assert status()["ready"] and "ACR122U" in status()["text"]
    desk.readers_list = []
    desk.helper.poll()
    assert status()["online"] and not status()["ready"] and "No NFC reader found" in status()["text"]
    assert desk.ask().status_code == 409                            # nothing is queued for later
    desk.clock.now += 11
    assert not status()["online"] and status()["text"] == "not connected"
    assert "not connected" in desk.client.get("/settings").text
    r = desk.ask()
    assert r.status_code == 409 and "Haven: not connected" in r.json()["error"]


def test_request_expires(desk):
    job = desk.ask().json()
    desk.helper.poll()                                              # waits for a tag until the time is up
    assert desk.state(job)["state"] == "expired"
    desk.put(FakeTag())
    desk.helper.poll()
    assert read(desk.tag) == "" and desk.tag.writes == []


def test_helper_coming_back_hours_later_writes_nothing(desk):
    """E.g. a laptop that slept: the helper still has the job, but has to ask before writing."""
    job = desk.ask().json()
    given = desk.post("/api/writer/poll", {"protocol": 1, "reader": "ACR122U"})["job"]
    desk.clock.now += 3 * 3600
    desk.put(FakeTag())
    desk.helper.do({**given, "expires_in": 60}, "ACR122U")
    assert desk.tag.writes == []
    assert desk.client.get(f"/api/writer-jobs/{job['id']}").status_code == 404 or desk.state(job)["state"] == "expired"


def test_cancel_while_waiting(desk):
    job = desk.ask().json()
    desk.after(5, lambda: desk.client.post(f"/api/writer-jobs/{job['id']}/cancel"))
    desk.after(7, lambda: desk.put(FakeTag()))
    desk.helper.poll()
    assert desk.state(job)["state"] == "cancelled" and desk.clock.now < 1010


def test_no_write_without_spooltags_go_ahead(desk):
    desk.ask()
    desk.after(2, lambda: setattr(desk, "offline", True))
    desk.after(3, lambda: desk.put(FakeTag()))
    desk.helper.poll()
    assert desk.tag.writes == []


def test_used_tag_needs_confirmation(desk):
    job = desk.ask().json()
    desk.put(holding(BASE + "/s/7"))
    desk.helper.poll()                                              # nobody confirms
    assert desk.tag.writes == [] and desk.state(job)["state"] == "expired"
    job = desk.ask().json()

    def confirm():
        s = desk.state(job)
        assert s["state"] == "confirm" and s["current"] == BASE + "/s/7" and desk.tag.writes == []
        assert desk.client.post(f"/api/writer-jobs/{job['id']}/replace", json={"uid": "00"}).status_code == 409
        assert desk.client.post(f"/api/writer-jobs/{job['id']}/replace", json={"uid": s["uid"]}).status_code == 200
    desk.after(5, confirm)
    desk.helper.poll()
    assert read(desk.tag) == BASE + "/s/42" and desk.state(job)["state"] == "written"
    assert f"replacing {BASE}/s/7" in desk.client.get("/").text


def test_confirmation_counts_for_that_tag_only(desk):
    job = desk.ask().json()
    first, second = holding(BASE + "/s/7"), holding(BASE + "/s/8", uid="04999999999999")
    desk.put(first)

    def swap():
        uid = desk.state(job)["uid"]
        desk.put(second)                                            # swapped just as "Replace" is clicked
        desk.client.post(f"/api/writer-jobs/{job['id']}/replace", json={"uid": uid})
    desk.after(3, swap)
    desk.after(6, lambda: desk.put(None))
    desk.after(8, lambda: desk.put(first))                          # and back: asked again
    desk.helper.poll()
    assert first.writes == second.writes == [] and desk.state(job)["state"] == "expired"


def test_same_address_is_not_written_again(desk):
    desk.put(holding(BASE + "/s/42"))
    job = desk.ask().json()
    desk.helper.poll()
    assert desk.state(job)["already"] and desk.tag.writes == []


def test_locked_or_wrong_tag_can_be_swapped(desk):
    job = desk.ask().json()
    desk.put(FakeTag(locked=True))

    def swap():
        assert "locked" in desk.state(job)["problem"]
        desk.put(FakeTag(uid="04222222222222"))
    desk.after(3, swap)
    desk.helper.poll()
    assert desk.state(job)["state"] == "written"


def test_tag_taken_away_while_writing_is_reported(desk):
    job = desk.ask().json()
    desk.put(FakeTag(gone_after=2))
    desk.helper.poll()
    assert desk.state(job)["state"] == "failed" and "taken away" in desk.state(job)["problem"]
    assert read(desk.tag) == ""


def test_several_in_a_row_wait_for_the_next_tag(desk):
    desk.put(FakeTag())
    first = desk.ask("/s/42").json()
    desk.helper.poll()
    second = desk.ask("/s/7", after=first["id"]).json()
    done, fresh = desk.tag, FakeTag(uid="04333333333333")

    def swap():
        assert "next one" in desk.state(second)["problem"] and desk.state(second)["state"] == "waiting"
        desk.put(fresh)
    desk.after(3, swap)
    desk.helper.poll()
    assert read(done) == BASE + "/s/42" and read(fresh) == BASE + "/s/7"


def test_one_request_per_computer(desk):
    assert desk.ask("/s/42").status_code == 200
    r = desk.ask("/s/7")
    assert r.status_code == 409 and "spool #42" in r.json()["error"]


def test_helper_dying_while_writing(desk):
    job = desk.ask().json()
    assert desk.post(f"/api/writer/jobs/{job['id']}", {"event": "start", "uid": "aa", "replaces": False})["go"]
    desk.clock.now += 21
    assert desk.state(job)["state"] == "failed" and "Check this tag" in desk.state(job)["problem"]


# Pairing ---------------------------------------------------------------------------------------------

def test_pairing_code_works_once_and_expires(world):
    client, clock = world
    desk = Desk(client, clock, "Haven")
    r = client.post("/api/writer/pair", json={"code": desk.code, "name": "Other"})
    assert r.status_code == 403
    code = client.post("/settings/writers/pair").text.split('<div class="big"><code>')[1][:9]
    assert client.post("/api/writer/pair", json={"code": code, "name": "haven"}).status_code == 409
    clock.now += 601
    assert client.post("/api/writer/pair", json={"code": code, "name": "Other"}).status_code == 403


def test_pairing_is_rate_limited(world):
    client, _ = world
    client.post("/settings/writers/pair")
    codes = [client.post("/api/writer/pair", json={"code": "AAAA-AAAA", "name": "x"}).status_code for _ in range(6)]
    assert codes == [403] * 5 + [429]


def test_removed_computer_is_cut_off(desk):
    job = desk.ask().json()

    def remove():
        desk.client.post(f"/settings/writers/{desk.id}/delete")
        desk.put(FakeTag())
    desk.after(3, remove)
    tag_before = desk.tag
    with pytest.raises(sw.Revoked):
        desk.helper.poll()
    assert tag_before is None and desk.tag.writes == [] and desk.state(job)["state"] == "cancelled"
    with pytest.raises(sw.Revoked):
        desk.helper.poll()
    assert "Write tag<" not in desk.client.get("/tags").text


def test_token_is_stored_hashed_and_left_out_of_backups(desk):
    store = desk.client.app.state.service.store
    with open(store.path, "rb") as f:
        assert desk.token.encode() not in f.read()
    data = desk.client.post("/settings/backup").content
    db = sqlite3.connect(":memory:")
    db.deserialize(data)
    assert "writers" not in {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    r = desk.client.post("/settings/restore", files={"backup": ("b.db", data)}, data={"confirm_replace": "on"})
    assert r.status_code == 200 and store.writers() == []


def test_web_side_needs_the_admin_password(desk):
    client = desk.client
    client.post("/settings/password", data={"action": "set", "new": "correct horse", "confirm": "correct horse"})
    client.cookies.clear()
    assert client.get("/api/writers", follow_redirects=False).status_code == 303
    assert client.post("/api/writer-jobs", json={}, follow_redirects=False).status_code == 303
    assert client.post("/settings/writers/pair", follow_redirects=False).status_code == 303
    page = client.get("/tags").text
    assert "Write tag<" not in page and "to write tags with a computer" in page and "/s/42" in page
    assert desk.post("/api/writer/poll", {"protocol": 1, "reader": "x"}) == {"job": None}   # the helper goes on


def test_other_websites_cannot_write(desk):
    r = desk.client.post("/api/writer-jobs", json={"writer": desk.id, "path": "/s/42"},
                         headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403


def test_bad_requests_from_a_helper(desk):
    client, auth = desk.client, {"Authorization": "Bearer " + desk.token}
    assert client.post("/api/writer/poll", json={"protocol": 1}).status_code == 401
    assert client.post("/api/writer/poll", content=b"[1]", headers=auth).status_code == 400
    assert client.post("/api/writer/poll", content=b"x" * 20000, headers=auth).status_code == 400
    assert client.post("/api/writer/poll", json={"protocol": 99}, headers=auth).status_code == 409
    assert "another version" in client.get("/api/writers").json()["writers"][0]["text"]


def test_names_are_escaped(world):
    desk = Desk(*world, '"><script>x</script>')
    for page in ("/settings", "/tags"):
        assert "<script>x" not in desk.client.get(page).text


def test_helper_download_and_config_file(world, tmp_path, monkeypatch):
    client, _ = world
    r = client.get("/writer/spooltag-writer.py")
    assert r.status_code == 200 and r.text.startswith("#!/usr/bin/env python3")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    sw.save_config({"token": "t"})
    if os.name == "posix":
        assert os.stat(sw.config_path()).st_mode & 0o777 == 0o600
    assert sw.load_config() == {"token": "t"}


def test_instructions_for_each_system(world):
    client, _ = world

    def opened(agent):
        page = client.post("/settings/writers/pair", headers={"User-Agent": agent}).text
        assert "py spooltag-writer.py pair " + BASE in page and "service on" in page and "curl.exe" in page
        return [p.split("</summary>")[0] for p in page.split("<details open><summary>")[1:]]
    assert opened("Mozilla/5.0 (Windows NT 10.0; Win64; x64)") == ["Windows"]
    assert opened("Mozilla/5.0 (X11; Linux x86_64)") == ["Linux with a desktop"]
    assert opened("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)") == ["macOS"]
    assert opened("Mozilla/5.0 (Linux; Android 16; Pixel 9)") == []


def test_service_files_quote_paths():
    unit, rule = sw.service_files("glen", "/usr/bin/python3", "/home/glen/50% of $x/spooltag-writer.py")
    assert 'ExecStart="/usr/bin/python3" "/home/glen/50%% of $$x/spooltag-writer.py" run' in unit
    assert "User=glen" in unit and 'subject.user == "glen"' in rule
