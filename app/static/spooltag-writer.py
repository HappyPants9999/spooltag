#!/usr/bin/env python3
"""spooltag-writer: lets Spooltag's web page write NFC tags with a USB reader on this computer.

Optional: only needed for writing tags from a computer. One file, Python 3.9 or newer, nothing to
install with pip. It works with any reader the system's smart card service (PC/SC) knows.

    python3 spooltag-writer.py pair http://192.168.1.10:7913 ABCD-EFGH     once; code from Settings
    python3 spooltag-writer.py                                             leave this running

On Windows, type py instead of python3. To start it by itself: "autostart on" (Windows, Linux
desktops) or "sudo ... service on" (Linux without a desktop, e.g. a Raspberry Pi).

It only connects out to your Spooltag, and opens no port. It asks Spooltag for something to write
every two seconds, and asks again right before it writes, so a cancelled or expired request is never
written. It writes only Spooltag tag addresses, replaces other data only after you confirm it for
that very tag, reads every tag back, and never locks a tag.
"""
import argparse
import ctypes
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

VERSION = "1.1"
PROTOCOL = 1
POLL_SECONDS = 2.0
PYTHON = "py" if sys.platform == "win32" else "python3"
EXIT_UNPAIRED = 3           # tells systemd not to start it again
TAG_URL_RE = re.compile(r"^https?://[^/\s?#@]+(/[^\s?#]*)?/(s/[0-9]{1,10}|t/[a-z0-9-]{1,32}/[0-9]{1,3}|l/[a-z0-9-]{1,32})$")


class ReaderError(Exception):
    """The reader or the smart card service isn't usable. The text is shown in Spooltag."""


class TagGone(Exception):
    """No tag on the reader (any more)."""


class TagError(Exception):
    """This tag can't be used. The text is shown in Spooltag."""


# PC/SC: the system's own smart card library, through ctypes ----------------------------------------

NO_CARD = {0x8010000C, 0x80100069, 0x80100066, 0x80100067, 0x80100068, 0x8010000F, 0x80100016, 0x8010002F, 0x80100013}
NO_SERVICE = {0x8010001D, 0x8010001E, 0x80100003}
NO_READER = {0x8010002E, 0x80100009, 0x80100017}


class PCSC:
    """The few PC/SC calls needed, on Linux (pcsc-lite), macOS and Windows."""

    def __init__(self):
        if sys.platform == "win32":
            self.dword, self.handle = ctypes.c_uint32, ctypes.c_size_t
            load, suffix = lambda: ctypes.WinDLL("winscard"), "A"
        elif sys.platform == "darwin":
            self.dword, self.handle = ctypes.c_uint32, ctypes.c_int32
            load, suffix = lambda: ctypes.CDLL("/System/Library/Frameworks/PCSC.framework/PCSC"), ""
        else:
            self.dword, self.handle = ctypes.c_ulong, ctypes.c_long
            load, suffix = lambda: ctypes.CDLL("libpcsclite.so.1"), ""
        try:
            lib = load()
        except OSError:
            raise ReaderError("The smart card service isn't installed (on Debian, Ubuntu or Mint: "
                              "sudo apt install pcscd)") from None
        dword, handle, ptr = self.dword, self.handle, ctypes.POINTER

        class IoRequest(ctypes.Structure):
            _fields_ = [("protocol", dword), ("length", dword)]
        self.io_request = IoRequest

        def function(name, *argtypes):
            f = getattr(lib, name)
            f.argtypes = argtypes
            f.restype = ctypes.c_uint32 if sys.platform in ("win32", "darwin") else ctypes.c_ulong
            return f
        self.establish = function("SCardEstablishContext", dword, ctypes.c_void_p, ctypes.c_void_p, ptr(handle))
        self.release = function("SCardReleaseContext", handle)
        self.list_readers = function("SCardListReaders" + suffix, handle, ctypes.c_char_p, ctypes.c_char_p, ptr(dword))
        self.connect_card = function("SCardConnect" + suffix, handle, ctypes.c_char_p, dword, dword, ptr(handle),
                                     ptr(dword))
        self.disconnect = function("SCardDisconnect", handle, dword)
        self.begin = function("SCardBeginTransaction", handle)
        self.end = function("SCardEndTransaction", handle, dword)
        self.transmit = function("SCardTransmit", handle, ptr(IoRequest), ctypes.c_char_p, dword, ctypes.c_void_p,
                                 ctypes.c_char_p, ptr(dword))
        self.context = None

    def check(self, code):
        code &= 0xFFFFFFFF
        if code == 0:
            return
        if code in NO_CARD:
            raise TagGone()
        if code in NO_SERVICE:
            self.close()
            if sys.platform == "win32":     # Windows stops the service itself while no reader is attached
                raise ReaderError(no_reader_text())
            raise ReaderError("The smart card service isn't running (on Linux: sudo systemctl start pcscd.socket)")
        if code in NO_READER:
            raise ReaderError(no_reader_text())
        if code == 0x8010000B:
            raise ReaderError("Another program is using the reader")
        if code == 0x8010006A:
            raise ReaderError("This user isn't allowed to use the smart card service (start the helper from your "
                              "desktop session, or without a desktop set it up with: sudo python3 "
                              "spooltag-writer.py service on)")
        self.close()
        raise ReaderError("Smart card error 0x%08X" % code)

    def close(self):
        if self.context is not None:
            self.release(self.context)
            self.context = None

    def ready(self):
        if self.context is None:
            context = self.handle()
            self.check(self.establish(2, None, None, ctypes.byref(context)))
            self.context = context

    def readers(self):
        self.ready()
        size = self.dword(0)
        code = self.list_readers(self.context, None, None, ctypes.byref(size)) & 0xFFFFFFFF
        if code == 0x8010002E:
            return []
        self.check(code)
        buffer = ctypes.create_string_buffer(size.value + 1)
        self.check(self.list_readers(self.context, None, buffer, ctypes.byref(size)))
        return [n.decode("utf-8", "replace") for n in buffer.raw[:size.value].split(b"\0") if n]

    def connect(self, reader):
        """The tag on the reader; raises TagGone when there is none."""
        self.ready()
        card, protocol = self.handle(), self.dword()
        self.check(self.connect_card(self.context, reader.encode(), 2, 3, ctypes.byref(card), ctypes.byref(protocol)))
        try:
            self.check(self.begin(card))
        except Exception:
            self.disconnect(card, 1)
            raise
        return Card(self, card, protocol.value)


class Card:
    def __init__(self, pcsc, card, protocol):
        self.pcsc, self.card, self.protocol = pcsc, card, protocol

    def send(self, data):
        """(response, status word) of one command."""
        pcsc = self.pcsc
        request = pcsc.io_request(self.protocol, ctypes.sizeof(pcsc.io_request))
        buffer, size = ctypes.create_string_buffer(258), pcsc.dword(258)
        pcsc.check(pcsc.transmit(self.card, ctypes.byref(request), bytes(data), len(data), None, buffer,
                                 ctypes.byref(size)))
        answer = buffer.raw[:size.value]
        return answer[:-2], int.from_bytes(answer[-2:], "big")

    def close(self):
        self.pcsc.end(self.card, 0)
        self.pcsc.disconnect(self.card, 1)      # reset, so a refused command doesn't affect the next look


def no_reader_text():
    if sys.platform.startswith("linux") and os.path.exists("/sys/module/pn533_usb"):
        return ("No NFC reader found. Linux's own pn533_usb driver is loaded and can hold the reader; "
                "see Troubleshooting in Spooltag's README")
    if sys.platform == "win32" and ctypes.windll.user32.GetSystemMetrics(0x1000):     # SM_REMOTESESSION
        return ("No NFC reader found. In a Remote Desktop session, Windows hides this computer's own readers; "
                "start the helper at the computer itself")
    return "No NFC reader found"


def pick_reader(names, wanted=""):
    """The reader to use: the one asked for, else the most likely contactless one."""
    if wanted:
        return next((n for n in names if wanted.lower() in n.lower()), None)

    def score(name):
        name = name.lower()
        return (not re.search(r"\bsam\b", name), any(w in name for w in ("picc", "contactless", "nfc", "acr122", " cl ")))
    return max(names, key=score) if names else None


# NDEF: how an address is stored on an NFC Forum Type 2 tag (NTAG213/215/216) ----------------------

PREFIXES = ["", "http://www.", "https://www.", "http://", "https://"]


def encode_url(url):
    """The NDEF message holding one URL."""
    code = max((i for i, p in enumerate(PREFIXES) if url.startswith(p)), key=lambda i: len(PREFIXES[i]))
    payload = bytes([code]) + url[len(PREFIXES[code]):].encode()
    if len(payload) > 255:
        raise TagError("The address is too long for a tag")
    return b"\xD1\x01" + bytes([len(payload)]) + b"U" + payload


def describe(message):
    """What an NDEF message holds, in a few words. A URL is returned as it is."""
    try:
        head, type_len = message[0], message[1]
        if head & 0x10:
            size, at = message[2], 3
        else:
            size, at = int.from_bytes(message[2:6], "big"), 6
        id_len = 0
        if head & 0x08:
            id_len, at = message[at], at + 1
        kind, payload = message[at:at + type_len], message[at + type_len + id_len:][:size]
        if head & 0x07 == 1 and kind == b"U":
            prefix = PREFIXES[payload[0]] if payload[0] < len(PREFIXES) else ""
            return prefix + payload[1:].decode("utf-8", "replace")
        if head & 0x07 == 1 and kind == b"T":
            return "the text “" + payload[1 + (payload[0] & 0x3F):].decode("utf-8", "replace")[:60] + "”"
        return "other data (" + (kind.decode("ascii", "replace")[:40] or "unknown type") + ")"
    except IndexError:
        return "other data"


def find_message(data):
    """(start of the NDEF block, message or None) in a tag's data area.

    Blocks before it (NTAG stickers come with a lock-control block) are kept as they are."""
    at = 0
    while at < len(data):
        kind = data[at]
        if kind == 0x00:
            at += 1
            continue
        if kind == 0xFE or at + 1 >= len(data):
            break
        size, body = data[at + 1], at + 2
        if size == 0xFF:
            size, body = int.from_bytes(data[at + 2:at + 4], "big"), at + 4
        if kind == 0x03:
            return at, data[body:body + size]
        if kind not in (0x01, 0x02, 0xFD):
            return 0, None
        at = body + size
    return (at if at < len(data) and data[at] == 0xFE else 0), None


class Tag:
    """A Type 2 tag, through the reader's standard PC/SC commands."""

    def __init__(self, card):
        self.card = card
        uid, status = card.send(b"\xFF\xCA\x00\x00\x00")
        self.uid = uid.hex() if status == 0x9000 else ""
        head = self._read(0)
        if head is None:
            raise TagError("This kind of tag isn't supported. Use an NTAG213, NTAG215 or NTAG216 sticker")
        self.uid = self.uid or (head[:3] + head[4:8]).hex()
        capability = head[12:16]
        if capability[0] != 0xE1:
            raise TagError("This tag isn't set up for web addresses. Use an NTAG213, NTAG215 or NTAG216 sticker")
        self.size = capability[2] * 8
        self.read_only = bool(capability[3] & 0x0F) or bool(head[10] | head[11])

    def _read(self, page):
        data, status = self.card.send(bytes([0xFF, 0xB0, 0x00, page, 16]))
        return data if status == 0x9000 and len(data) == 16 else None

    def read(self, size):
        """The first `size` bytes of the data area, which starts at page 4."""
        out = b""
        while len(out) < size:
            block = self._read(4 + len(out) // 4)
            if block is None:
                raise TagError("The tag couldn't be read. Put it flat on the reader and try again")
            out += block
        return out[:size]

    def _write(self, page, data):
        _, status = self.card.send(bytes([0xFF, 0xD6, 0x00, page, 4]) + data)
        if status != 0x9000:
            raise TagError("The tag refused the write. It may be locked or have moved; try again or use another tag")

    def content(self):
        """(where the NDEF block starts, what's on the tag: "" if blank)."""
        data = self.read(min(self.size, 48))
        start, message = find_message(data)
        if message is not None or any(data):
            data = self.read(self.size)          # the message, or what else there is, may be longer
            start, message = find_message(data)
        if message is None:
            empty = not any(b for b in data[start:] if b != 0xFE)
            return start, "" if empty else "data that isn't a web address"
        return start, describe(message) if message and message[0] & 0x07 else ""

    def write(self, url, start):
        message = encode_url(url)
        block = b"\x03" + bytes([len(message)] if len(message) < 255 else
                                [255, len(message) >> 8, len(message) & 255]) + message
        if start + len(block) > self.size:
            raise TagError("The address doesn't fit on this tag")
        if start + len(block) < self.size:
            block += b"\xFE"
        first = start // 4 * 4                   # pages are written whole, so keep what's before the block
        block = self.read(start)[first:] + block if start % 4 else block
        block += bytes(-len(block) % 4)
        pages = [(4 + (first + i) // 4, block[i:i + 4]) for i in range(0, len(block), 4)]
        # The length goes in last: a tag pulled away half-way then reads as empty, not as a wrong address.
        # It's in the first page, or in the second when the block starts at the end of the first.
        last = 1 if start % 4 == 3 else 0
        at = start + 1 - first - last * 4
        page, data = pages[last]
        self._write(page, data[:at] + b"\x00" + data[at + 1:])
        for i, (number, chunk) in enumerate(pages):
            if i != last:
                self._write(number, chunk)
        self._write(page, data)
        if self.read(first + len(block))[first:] != block:
            raise TagError("The tag didn't read back correctly. Try again or use another tag")


# Spooltag ------------------------------------------------------------------------------------------

class Revoked(Exception):
    """Spooltag doesn't know this computer (any more)."""


class ServerError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ServerError("Spooltag redirects to %s; pair with that address instead" % newurl.split("/api/")[0])


class Server:
    def __init__(self, url, token="", ca_file=""):
        self.url, self.token = url.rstrip("/"), token
        context = ssl.create_default_context(cafile=ca_file or None)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                                  urllib.request.HTTPSHandler(context=context))

    def post(self, path, body):
        headers = {"Content-Type": "application/json", "User-Agent": "spooltag-writer/" + VERSION}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(self.url + path, json.dumps(body).encode(), headers, method="POST")
        try:
            with self.opener.open(request, timeout=4) as answer:
                return json.loads(answer.read(65536))
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read(65536)).get("error", "")
            except (ValueError, AttributeError):
                detail = ""
            if e.code == 401:
                raise Revoked(detail) from None
            raise ServerError(detail or "Spooltag answered HTTP %d" % e.code) from None
        except (OSError, ValueError) as e:
            raise ServerError("Spooltag isn't reachable (%s)" % (getattr(e, "reason", None) or e)) from None


class Helper:
    def __init__(self, server, pcsc, wanted="", say=print, clock=time.monotonic, sleep=time.sleep):
        self.server, self.make_pcsc, self.wanted = server, pcsc, wanted
        self.say, self.clock, self.sleep = say, clock, sleep
        self.pcsc = None

    def reader(self):
        """(reader name or None, what's wrong)."""
        try:
            if self.pcsc is None:
                self.pcsc = self.make_pcsc()
            names = self.pcsc.readers()
        except (ReaderError, TagGone) as e:
            return None, str(e) or "The reader isn't ready"
        name = pick_reader(names, self.wanted)
        if name is None:
            return None, ("No reader named “%s” found" % self.wanted) if names and self.wanted else no_reader_text()
        return name, ""

    def poll(self):
        """Report in once, and do the job if there is one."""
        name, problem = self.reader()
        job = self.server.post("/api/writer/poll", {"protocol": PROTOCOL, "version": VERSION, "reader": name,
                                                    "problem": problem}).get("job")
        if job and name:
            self.do(job, name)
        return name, problem

    def do(self, job, reader):
        """Wait for a tag and write it, for as long as Spooltag says the request stands."""
        url, deadline = job["url"], self.clock() + float(job["expires_in"])
        allowed = job.get("replace_uid")
        reported, reported_at = None, 0.0

        def report(event, **more):
            return self.server.post("/api/writer/jobs/%s" % job["id"], {"event": event, **more})
        if not TAG_URL_RE.match(url):
            report("failed", error="That isn't a Spooltag tag address")
            return
        self.say("Waiting for a tag to write %s" % url)
        while self.clock() < deadline:
            seen = ("waiting", {})
            card = None
            try:
                card = self.pcsc.connect(reader)
                tag = Tag(card)
                if tag.uid == job.get("ignore_uid"):
                    seen = ("waiting", {"problem": "Take the finished tag off and put the next one on"})
                else:
                    start, current = tag.content()
                    if current == url:
                        self.finish(report, "written", uid=tag.uid, already=True)
                        return
                    if tag.read_only:
                        raise TagError("This tag is locked. Use another one")
                    if current and allowed != tag.uid:
                        seen = ("occupied", {"uid": tag.uid, "current": current[:200]})
                    else:
                        # The last word is Spooltag's: cancelled, expired or unreachable means no write.
                        if not report("start", uid=tag.uid, replaces=bool(current)).get("go"):
                            return
                        try:
                            tag.write(url, start)
                        except (TagError, TagGone) as e:
                            self.finish(report, "failed", uid=tag.uid, error=str(e) or
                                        "The tag was taken away too early. Write it again")
                            return
                        self.finish(report, "written", uid=tag.uid)
                        return
            except TagGone:
                pass
            except TagError as e:
                seen = ("waiting", {"problem": str(e)})
            except ReaderError as e:
                self.finish(report, "failed", error=str(e))
                return
            except ServerError as e:
                self.say(str(e))
                self.sleep(1)
                continue
            finally:
                if card:
                    card.close()
            if seen != reported or self.clock() - reported_at > 0.8:
                try:
                    answer = report(seen[0], **seen[1])
                except ServerError as e:
                    self.say(str(e))
                    self.sleep(1)
                    continue
                if not answer.get("active"):
                    self.say("Cancelled")
                    return
                allowed = answer.get("replace_uid")
                deadline = self.clock() + float(answer["expires_in"])
                reported, reported_at = seen, self.clock()
            self.sleep(0.25)
        self.say("No tag in time; nothing written")

    def finish(self, report, event, **more):
        self.say({"written": "Written and checked"}.get(event) or more.get("error") or event)
        for _ in range(5):                       # the tag is done; only the news of it may be late
            try:
                report(event, **more)
                return
            except ServerError:
                self.sleep(1)

    def run(self):
        last = None
        while True:
            try:
                name, problem = self.poll()
                state = "Connected, reader: " + name if name else "Connected, but: " + problem
            except ServerError as e:
                state = str(e)
            if state != last:
                self.say(state)
                last = state
            self.sleep(POLL_SECONDS)


# Command line --------------------------------------------------------------------------------------

def config_path():
    base = os.environ.get("APPDATA") if sys.platform == "win32" else os.environ.get("XDG_CONFIG_HOME")
    return os.path.join(base or os.path.join(os.path.expanduser("~"), ".config"), "spooltag-writer.json")


def load_config():
    try:
        with open(config_path(), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        sys.exit("This computer isn't paired yet. In Spooltag, open Settings > NFC writers > Pair a computer.")
    except ValueError:
        sys.exit("%s is damaged. Delete it and pair again." % config_path())


def save_config(config):
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    new = path + ".new"
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(config, f)                     # holds the pairing key: readable by this user only
    os.replace(new, path)


def pair(args):
    url = args.url.rstrip("/")
    if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc:
        sys.exit("Give Spooltag's address like http://192.168.1.10:7913")
    ca_file = os.path.abspath(args.ca_file) if args.ca_file else ""
    answer = Server(url, ca_file=ca_file).post("/api/writer/pair", {"code": args.code, "name": args.name})
    save_config({"url": url, "token": answer["token"], "reader": args.reader, "ca_file": ca_file})
    print("Paired as “%s”. Start the helper with: %s %s" % (answer["name"], PYTHON, sys.argv[0]))


def autostart_windows(on):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
        if on:
            quiet = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")     # runs without a window
            python = quiet if os.path.exists(quiet) else sys.executable
            winreg.SetValueEx(key, "SpooltagWriter", 0, winreg.REG_SZ, '"%s" "%s"' % (python, os.path.abspath(__file__)))
        else:
            try:
                winreg.DeleteValue(key, "SpooltagWriter")
            except FileNotFoundError:
                pass


def autostart(args):
    if sys.platform == "win32":
        if args.state == "on":
            load_config()
        autostart_windows(args.state == "on")
        print("The helper starts the next time you log in, without a window. Keep this file where it is."
              if args.state == "on" else "The helper no longer starts by itself.")
        return
    if not sys.platform.startswith("linux"):
        sys.exit("This works on Windows and Linux desktops. On a Mac, add the helper to your login items yourself.")
    path = os.path.join(os.path.dirname(config_path()), "autostart", "spooltag-writer.desktop")
    if args.state == "off":
        if os.path.exists(path):
            os.remove(path)
        print("The helper no longer starts by itself.")
        return
    load_config()

    def quote(text):
        return '"' + re.sub(r'(["`$\\])', r"\\\1", text).replace("\\", "\\\\").replace("%", "%%") + '"'
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("[Desktop Entry]\nType=Application\nName=Spooltag writer\nExec=%s %s\nTerminal=false\n"
                % (quote(sys.executable), quote(os.path.abspath(__file__))))
    print("The helper starts the next time you log in.")


UNIT_PATH = "/etc/systemd/system/spooltag-writer.service"
RULE_PATH = "/etc/polkit-1/rules.d/50-spooltag-writer.rules"


def service_files(user, python, script):
    """(systemd unit, polkit rule) to run the helper as `user` without a desktop session."""
    def quote(path):
        return '"' + path.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'
    unit = ("[Unit]\nDescription=Spooltag NFC writer\nWants=network-online.target\nAfter=network-online.target\n\n"
            "[Service]\nUser=%s\nExecStart=%s %s run\nRestart=always\nRestartSec=10\n"
            "RestartPreventExitStatus=%d\nNoNewPrivileges=yes\nProtectSystem=strict\nPrivateTmp=yes\n\n"
            "[Install]\nWantedBy=multi-user.target\n" % (user, quote(python), quote(script), EXIT_UNPAIRED))
    # Linux lets only people sitting at the computer use smart card readers; this adds one user.
    rule = ('polkit.addRule(function(action, subject) {\n'
            '    if ((action.id == "org.debian.pcsc-lite.access_pcsc" ||\n'
            '         action.id == "org.debian.pcsc-lite.access_card") && subject.user == %s) {\n'
            '        return polkit.Result.YES;\n    }\n});\n' % json.dumps(user))
    return unit, rule


def service(args):
    if not sys.platform.startswith("linux") or not os.path.isdir("/run/systemd/system"):
        sys.exit("This is for Linux with systemd. Use “autostart on” on Windows.")
    user = os.environ.get("SUDO_USER", "")
    if os.geteuid() != 0 or user in ("", "root"):
        sys.exit("Run this with sudo, from the account that paired the helper.")

    def systemctl(*command):
        subprocess.run(("systemctl",) + command, check=False)
    if args.state == "off":
        systemctl("disable", "--now", "spooltag-writer.service")
        for path in (UNIT_PATH, RULE_PATH):
            if os.path.exists(path):
                os.remove(path)
        systemctl("daemon-reload")
        print("The helper no longer runs in the background.")
        return
    if not os.path.exists(os.path.join(os.path.expanduser("~" + user), ".config", "spooltag-writer.json")):
        sys.exit("Pair first, without sudo: python3 %s pair ..." % sys.argv[0])
    if not os.path.isdir(os.path.dirname(RULE_PATH)):
        sys.exit("The folder /etc/polkit-1/rules.d is missing. Install the smart card service first "
                 "(sudo apt install pcscd polkitd); this needs Debian 12, Raspberry Pi OS 12 or newer.")
    for path, text in zip((UNIT_PATH, RULE_PATH), service_files(user, sys.executable, os.path.abspath(__file__))):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(path, 0o644)                    # polkit runs as its own user and has to read its rule
    systemctl("daemon-reload")
    systemctl("enable", "spooltag-writer.service")
    systemctl("restart", "spooltag-writer.service")
    print("The helper now runs in the background and starts with the computer.\n"
          "See what it's doing with: journalctl -u spooltag-writer -f")


def main():
    parser = argparse.ArgumentParser(prog="spooltag-writer", description="Writes NFC tags for Spooltag.")
    parser.add_argument("--version", action="version", version=VERSION)
    commands = parser.add_subparsers(dest="command")
    p = commands.add_parser("pair", help="connect this computer to Spooltag (once)")
    p.add_argument("url", help="Spooltag's address, e.g. http://192.168.1.10:7913")
    p.add_argument("code", help="the code from Settings > NFC writers")
    p.add_argument("--name", default=socket.gethostname().split(".")[0], help="name shown in Spooltag")
    p.add_argument("--reader", default="", help="use the reader whose name contains this text")
    p.add_argument("--ca-file", default="", help="certificate file, if Spooltag uses your own certificate authority")
    commands.add_parser("run", help="wait for tags to write (the default)")
    commands.add_parser("readers", help="list the readers this computer has")
    p = commands.add_parser("autostart", help="start at login (Windows, Linux desktops)")
    p.add_argument("state", choices=["on", "off"])
    p = commands.add_parser("service", help="run in the background (Linux without a desktop; needs sudo)")
    p.add_argument("state", choices=["on", "off"])
    commands.add_parser("unpair", help="forget the pairing on this computer")
    args = parser.parse_args()
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace", line_buffering=True)
    try:
        if args.command == "pair":
            pair(args)
        elif args.command == "readers":
            names = PCSC().readers()
            print("\n".join(names) or no_reader_text())
        elif args.command == "autostart":
            autostart(args)
        elif args.command == "service":
            service(args)
        elif args.command == "unpair":
            if os.path.exists(config_path()):
                os.remove(config_path())
            print("Forgotten here. Remove this computer in Spooltag's Settings too.")
        else:
            config = load_config()
            Helper(Server(config["url"], config["token"], config.get("ca_file", "")), PCSC,
                   config.get("reader", "")).run()
    except Revoked as e:
        print("%s Pair this computer again from Spooltag's Settings." % (e or "Spooltag refused this computer."))
        sys.exit(EXIT_UNPAIRED)
    except (ServerError, ReaderError) as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
