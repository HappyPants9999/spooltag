"""Runs the NFC helper for real on the system it's started on, against a stand-in for Spooltag.

Not a pytest file: the "helper" job in .github/workflows/docker.yml runs it on Windows, macOS and Linux.
It changes login items and (on Linux, through sudo) system services, so don't run it on your own computer.
"""
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "static", "spooltag-writer.py")
URL = "http://127.0.0.1:8123"
polls, revoked = [], False


class Spooltag(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/pair"):
            code, answer = 200, {"name": body["name"], "token": "secret"}
        elif revoked or self.headers["Authorization"] != "Bearer secret":
            code, answer = 401, {"error": "Not paired."}
        else:
            polls.append(body)
            code, answer = 200, {"job": None}
        data = json.dumps(answer).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def helper(*args, sudo=False):
    r = subprocess.run((["sudo"] if sudo else []) + [sys.executable, SCRIPT, *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    print("$", *args, "->", r.returncode, (r.stdout + r.stderr).strip(), flush=True)
    return r


def next_poll(seconds=25):
    """What the helper reports from now on."""
    polls.clear()
    end = time.time() + seconds
    while time.time() < end:
        if polls:
            print("  reported:", polls[-1], flush=True)
            return polls[-1]
        time.sleep(0.2)
    return None


def main():
    global revoked
    sys.stdout.reconfigure(errors="replace")
    threading.Thread(target=HTTPServer(("127.0.0.1", 8123), Spooltag).serve_forever, daemon=True).start()
    assert helper("pair", URL, "ABCD-EFGH", "--name", "ci").returncode == 0
    listed = helper("readers")

    if sys.platform.startswith("linux"):                # a runner has no desktop: like a Raspberry Pi over SSH
        assert "isn't allowed" in listed.stdout + listed.stderr, "expected Linux to refuse without the rule"
        assert helper("service", "on").returncode != 0                                  # needs sudo
        assert helper("service", "on", sudo=True).returncode == 0
        try:
            time.sleep(3)
            report = next_poll()
            assert report and (report["reader"] or "").startswith("Virtual PCD"), report
            revoked = True
            time.sleep(14)
            state = subprocess.run(["systemctl", "show", "-p", "ActiveState,ExecMainStatus", "spooltag-writer"],
                                   capture_output=True, text=True).stdout
            print(state)
            assert "ExecMainStatus=3" in state and "ActiveState=active" not in state    # not restarted for ever
        finally:
            subprocess.run(["journalctl", "-u", "spooltag-writer", "-u", "pcscd", "--no-pager", "-n", "40"])
            assert helper("service", "off", sudo=True).returncode == 0
        assert not os.path.exists("/etc/systemd/system/spooltag-writer.service")
        assert not os.path.exists("/etc/polkit-1/rules.d/50-spooltag-writer.rules")
        return

    assert "No NFC reader found" in listed.stdout + listed.stderr, "no reader must not look like a broken service"
    command = [sys.executable, SCRIPT]
    if sys.platform == "win32":
        import winreg
        run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
        assert helper("autostart", "on").returncode == 0
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_key) as key:
            value = winreg.QueryValueEx(key, "SpooltagWriter")[0]
        print("login item:", value)
        assert "pythonw.exe" in value
        command = [p.strip('"') for p in shlex.split(value, posix=False)]
        assert helper("autostart", "off").returncode == 0
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_key) as key:
            try:
                winreg.QueryValueEx(key, "SpooltagWriter")
                raise AssertionError("still there")
            except FileNotFoundError:
                pass
    process = subprocess.Popen(command)                 # on Windows exactly what login starts
    try:
        report = next_poll()
        assert report and report["reader"] is None and "No NFC reader found" in report["problem"], report
        time.sleep(75 if sys.platform == "win32" else 1)    # Windows stops the service after a minute without readers
        report = next_poll()
        assert report and "No NFC reader found" in report["problem"], report
        revoked = True
        assert process.wait(15) == 3
    finally:
        process.kill() if process.poll() is None else None


main()
print("OK on", sys.platform)
