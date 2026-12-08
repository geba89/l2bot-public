"""Console side effects without a page, --dry mode's header lookup, and a safe installer
(code review 2026-09-26)."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import install_proxy as ip
from l2bot.webserver import BotWebServer


def test_hdr_is_never_a_dryframe_stub():
    class Real:
        def __init__(self):
            self._hdr = type("H", (), {"exp_lo": 5, "exp_hi": 0})()
    class Dry:                                   # like DryFrame: any unknown name -> a logging stub
        def __init__(self, real): self._r = real
        def __getattr__(self, name): return lambda *a, **k: None
    srv = BotWebServer.__new__(BotWebServer)
    srv.brain = type("B", (), {})()
    srv.brain.frame = Dry(Real())
    h = srv._hdr()
    assert h is not None and h.exp_lo == 5, f"got {h!r}"
    srv.brain.frame = Dry(None)
    assert srv._hdr() is None


def test_housekeeping_runs_once_per_window_even_with_two_callers():
    calls = {"pump": 0}
    srv = BotWebServer.__new__(BotWebServer)
    class S: pass
    srv.brain = type("B", (), {})()
    srv.brain.frame = type("F", (), {"read": lambda self: S(), "read_inventory": lambda self: []})()
    srv.stats = type("St", (), {"update": lambda self, *a: None})()
    srv._hdr = lambda: None
    def pump(frame, s):
        calls["pump"] += 1; time.sleep(0.05)
    srv._pump_notify = pump
    srv._alerts = lambda s, inv, hdr: []
    srv._maybe_autostop = lambda alerts: None
    ts = [threading.Thread(target=srv._housekeeping) for _ in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert calls["pump"] == 1, f"two viewers pumped the message ring {calls['pump']} times (drops counted twice)"


def _client(tmp_path, proxy_bytes=b"x" * 1000 + b"ddraw_orig", real=b"R" * 5000):
    proxy = tmp_path / "proxy.dll"; proxy.write_bytes(proxy_bytes)
    real_dd = tmp_path / "sys_ddraw.dll"; real_dd.write_bytes(real)
    client = tmp_path / "system"; client.mkdir()
    return proxy, real_dd, client


def test_install_replaces_an_orig_that_is_our_proxy(tmp_path, monkeypatch):
    proxy, real_dd, client = _client(tmp_path)
    monkeypatch.setattr(ip, "PROXY", proxy); monkeypatch.setattr(ip, "REAL_DDRAW", real_dd)
    (client / "ddraw_orig.dll").write_bytes(proxy.read_bytes())     # a proxy as the forward target
    ip.install(client)
    assert not ip.is_our_proxy(client / "ddraw_orig.dll"), "the proxy still forwards to itself"
    assert ip.is_our_proxy(client / "ddraw.dll")
    assert not (client / "ddraw.dll.new").exists(), "the temporary copy was left behind"


def test_restore_recovers_a_truncated_proxy(tmp_path, monkeypatch):
    proxy, real_dd, client = _client(tmp_path)
    monkeypatch.setattr(ip, "PROXY", proxy); monkeypatch.setattr(ip, "REAL_DDRAW", real_dd)
    (client / "ddraw_orig.dll").write_bytes(real_dd.read_bytes())
    (client / "ddraw.dll").write_bytes(proxy.read_bytes()[:300])    # an interrupted copy: no marker left
    ip.restore(client)
    assert (client / "ddraw.dll").read_bytes() == real_dd.read_bytes(), "the truncated ddraw.dll was not restored"


def _main(monkeypatch, *argv):
    """Run install_proxy's command line; returns the exit code (sys.exit with a message -> 1)."""
    monkeypatch.setattr(sys, "argv", ["install_proxy.py", *argv])
    try:
        return ip.main()
    except SystemExit as e:
        return 0 if e.code in (0, None) else 1


def test_install_into_a_folder_without_l2exe_is_refused(tmp_path, monkeypatch):
    """A wrong pick in the folder dialog must not get a ddraw.dll, nor become the remembered client
    (new PC, game folder chosen by hand -- 2026-11-15)."""
    proxy, real_dd, client = _client(tmp_path)
    monkeypatch.setattr(ip, "PROXY", proxy); monkeypatch.setattr(ip, "REAL_DDRAW", real_dd)
    monkeypatch.setattr(ip, "SAVED", tmp_path / "client_path.txt")
    assert _main(monkeypatch, "--client", str(client), "install") == 1
    assert not (client / "ddraw.dll").exists(), "a ddraw.dll was dropped into a folder with no game"
    assert not (tmp_path / "client_path.txt").exists(), "the wrong folder was remembered"


def test_pasting_the_game_folder_itself_installs_into_system_and_remembers(tmp_path, monkeypatch):
    proxy, real_dd, client = _client(tmp_path)          # client = <tmp>/system
    (client / "L2.exe").write_bytes(b"MZ")
    monkeypatch.setattr(ip, "PROXY", proxy); monkeypatch.setattr(ip, "REAL_DDRAW", real_dd)
    monkeypatch.setattr(ip, "SAVED", tmp_path / "client_path.txt")
    assert _main(monkeypatch, "--client", str(tmp_path), "install") == 0   # the parent, not system
    assert ip.is_our_proxy(client / "ddraw.dll")
    assert ip.saved_client() == client, "the next launcher run would not find this game"
    assert ip.default_client() == client
