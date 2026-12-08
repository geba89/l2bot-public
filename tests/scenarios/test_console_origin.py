"""The console has no login, so a web page open on a device that can reach it must not be able to
drive it through that browser. Real HTTP against a real server. Run: python test_console_origin.py"""
import json
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.webserver import BotWebServer
import test_bag as tb

PORT = 8799
BASE = "http://127.0.0.1:%d" % PORT


def call(path, headers=None, body=None):
    """(status, frame calls happened?) for one request; `body` makes it a POST."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_all():
    f = tb.BagFrame()
    srv = BotWebServer(FarmBrain(f, FarmConfig()), host="127.0.0.1", port=PORT, save_cb=lambda c: None)
    srv.start()
    use = {"type": "use_item", "id": tb.POTION}
    try:
        assert call("/api/command", {"Origin": "https://evil.example"}, use) == 403 and not f.used, "a foreign site used an item"
        assert call("/api/command?type=quit", {"Origin": "https://evil.example"}, {}) == 403, "query-string command got through"
        assert call("/api/command", {"Origin": "null"}, use) == 403 and not f.used, "a sandboxed page used an item"
        # the same host on ANOTHER port is another origin: the other bot's page has no business here
        assert call("/api/command", {"Origin": "http://127.0.0.1:8777"}, use) == 403 and not f.used
        assert call("/api/bag", {"Host": "evil.example"}) == 403, "DNS rebinding: a foreign Host read the bag"
        assert call("/api/command", {"Host": "evil.example:8777", "Origin": "http://evil.example:8777"}, use) == 403 and not f.used
        print("PASS: foreign Origins and Hosts are refused, nothing reached the game")

        assert call("/api/command", {"Origin": BASE}, use) == 200 and f.used == [tb.POTION], "the console's own page was refused"
        assert call("/api/command", None, use) == 200 and len(f.used) == 2, "a bot / curl (no Origin) was refused"
        for bad in ("my-vm:8777", "someone.tail1234.ts.net:8777", "printer.local:8777"):
            assert call("/api/bag", {"Host": bad}) == 403, bad
        for host in ("100.101.102.103:8777", "localhost:8777", socket.gethostname() + ":8777", "[fd7a:115c::1]:8777"):
            assert call("/api/bag", {"Host": host}) == 200, host
            assert call("/api/command", {"Host": host, "Origin": "http://" + host}, use) == 200, host
        print("PASS: the console itself, bots, and the phone over Tailscale all still work")
    finally:
        srv._httpd.shutdown()


if __name__ == "__main__":
    test_all()
    print("\nALL PASS")
