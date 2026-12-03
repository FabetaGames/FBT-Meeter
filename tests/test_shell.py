import tempfile
import threading
import time
import unittest
from pathlib import Path

from fbtmeeter import autostart
from fbtmeeter.app import Lifecycle
from fbtmeeter.shell import Shell
from fbtmeeter.server import make_server
from tests.test_app import Http, mk


class FakeReg:
    HKEY_CURRENT_USER = 1
    KEY_READ = KEY_SET_VALUE = 0
    REG_SZ = 1

    def __init__(self):
        self.vals = {}

    class _K:
        def __enter__(s): return s
        def __exit__(s, *a): return False

    def OpenKey(self, *a): return self._K()
    CreateKey = OpenKey

    def QueryValueEx(self, k, name):
        if name not in self.vals:
            raise FileNotFoundError(name)
        return self.vals[name], 1

    def SetValueEx(self, k, name, _r, _t, v): self.vals[name] = v

    def DeleteValue(self, k, name):
        if name not in self.vals:
            raise FileNotFoundError(name)
        del self.vals[name]


class FakeTray:
    def __init__(self): self.visible = False; self.shown = 0
    def show(self): self.visible = True; self.shown += 1; return True
    def hide(self): self.visible = False


class AutostartTests(unittest.TestCase):
    def test_enable_disable(self):
        reg = FakeReg()
        self.assertFalse(autostart.is_enabled(reg))
        autostart.enable(True, reg)
        self.assertTrue(autostart.is_enabled(reg))
        self.assertIn("--minimizado", reg.vals[autostart.VALUE])
        autostart.enable(False, reg)
        self.assertNotIn("--minimizado", reg.vals[autostart.VALUE])
        autostart.disable(reg)
        autostart.disable(reg)  # idempotente
        self.assertFalse(autostart.is_enabled(reg))

    def test_unsupported_off_windows(self):
        import sys
        if sys.platform != "win32":
            self.assertIsNone(autostart.is_enabled())
            with self.assertRaises(OSError):
                autostart.enable()


class ShellTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reg, self.tray, self.quit = FakeReg(), FakeTray(), threading.Event()
        self.sh = Shell(Path(self.tmp.name), lambda: None, self.quit.set, tray_factory=lambda: self.tray, reg=self.reg)

    def test_tray_setting_persists_and_controls_lifecycle(self):
        self.assertFalse(self.sh.persist())
        self.sh.update({"tray": True})
        self.assertTrue(self.sh.persist() and self.tray.visible)
        sh2 = Shell(Path(self.tmp.name), lambda: None, lambda: None, tray_factory=FakeTray, reg=self.reg)
        self.assertTrue(sh2.get()["tray"])
        self.sh.update({"tray": False})
        self.assertFalse(self.sh.persist() or self.tray.visible)

    def test_autostart_follows_minimized_flag(self):
        self.sh.update({"autostart": True})
        self.assertIn("--minimizado", self.reg.vals[autostart.VALUE])
        self.sh.update({"start_minimized": False})
        self.assertNotIn("--minimizado", self.reg.vals[autostart.VALUE])
        self.sh.update({"autostart": False})
        self.assertFalse(self.sh.get()["autostart"])

    def test_rejects_bad_input(self):
        with self.assertRaises(KeyError):
            self.sh.update({"x": True})
        with self.assertRaises(ValueError):
            self.sh.update({"tray": "sim"})

    def test_tray_unavailable_is_refused(self):
        self.sh._tray_ok = False
        with self.assertRaises(ValueError):
            self.sh.update({"tray": True})

    def test_forced_tray_for_minimized_start(self):
        self.sh.apply_tray(force=True)
        self.assertTrue(self.sh.persist())


class LifecyclePersistTests(unittest.TestCase):
    def test_persist_blocks_exit_until_released(self):
        fired, keep = threading.Event(), [True]
        lc = Lifecycle(fired.set, grace=0.2, idle=60, startup=60, persist=lambda: keep[0])
        lc.start()
        lc.ping()
        lc.bye()
        time.sleep(0.8)
        self.assertFalse(fired.is_set())
        keep[0] = False
        lc.ping()
        lc.bye()
        self.assertTrue(fired.wait(2))
        lc.stop()


class WindowTests(unittest.TestCase):
    def test_window_alive_and_show_window(self):
        from unittest import mock
        from fbtmeeter import app
        lc = Lifecycle(lambda: None)
        self.assertFalse(lc.window_alive())
        lc.ping()
        self.assertTrue(lc.window_alive())
        lc.bye()
        self.assertFalse(lc.window_alive())
        with mock.patch.object(app, "focus_window", return_value=True) as f, \
                mock.patch.object(app, "open_window") as o:
            app.show_window("u", alive=lambda: True)
            self.assertTrue(f.called and not o.called)
            app.show_window("u", alive=lambda: False)     # sem janela aberta: abre uma nova
            self.assertTrue(o.called)
        with mock.patch.object(app, "focus_window", return_value=False), mock.patch.object(app, "open_window") as o:
            app.show_window("u", alive=lambda: True)      # não achou a janela: abre
            self.assertTrue(o.called)


class ApiTests(unittest.TestCase):
    def test_settings_and_quit_endpoints(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        quit_ = threading.Event()
        sh = Shell(Path(tmp.name), lambda: None, quit_.set, tray_factory=FakeTray, reg=FakeReg())
        srv = make_server(mk(), 0, Path(tmp.name), None, None, sh)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        h = Http(srv.server_address[1])
        self.assertEqual(h.j(h.get("/api/settings"))["autostart"], False)
        r = h.j(h.post("/api/settings", {"autostart": True, "tray": True}))
        self.assertTrue(r["autostart"] and r["tray"])
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as cm:
            h.post("/api/settings", {"tray": 1})
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual(h.get("/icon.png").read()[:4], b"\x89PNG")
        h.post("/api/show")
        self.assertIn("streams", h.j(h.post("/api/listen")))
        self.assertIn("rx_error", h.j(h.get("/api/streams")))
        h.post("/api/settings", {"tray": True})
        h.post("/api/reset")
        self.assertFalse(h.j(h.get("/api/settings"))["tray"])
        restarted = threading.Event()
        sh.on_restart = restarted.set
        h.post("/api/restart")
        self.assertTrue(restarted.wait(2))
        h.post("/api/quit")
        self.assertTrue(quit_.wait(2))


if __name__ == "__main__":
    unittest.main()
