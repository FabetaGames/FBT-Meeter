import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from fbtmeeter.app import AutoSave, Lifecycle, app_command, restore
from fbtmeeter.engine import Engine
from fbtmeeter.server import make_server

ROOT = Path(__file__).resolve().parent.parent


def mk():
    return Engine(sample_rate=48000, block=256, net_options={"enable_discovery": False})


class Http:
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}"
        self.port = port

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        return urllib.request.urlopen(req, timeout=5)

    def post(self, path, body=None, headers=None):
        h = {"X-FBT": "1", "Content-Type": "application/json"} if headers is None else headers
        req = urllib.request.Request(self.base + path, data=json.dumps(body or {}).encode(), headers=h, method="POST")
        return urllib.request.urlopen(req, timeout=5)

    def j(self, resp):
        return json.loads(resp.read().decode())


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.eng = mk()
        self.saved = []
        auto = type("A", (), {"mark": lambda s: self.saved.append(1)})()
        self.srv = make_server(self.eng, 0, Path(self.tmp.name), None, auto)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.h = Http(self.srv.server_address[1])

    def err(self, fn):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            fn()
        return cm.exception.code

    def test_state_and_page(self):
        st = self.h.j(self.h.get("/api/state"))
        self.assertEqual((len(st["strips"]), len(st["buses"])), (10, 12))
        self.assertEqual(st["latency_blocks"], [64, 128, 256, 512, 1024])
        self.assertIn(b"FBT", self.h.get("/").read())
        self.assertEqual(self.h.j(self.h.get("/api/ping"))["app"], "fbtmeeter")

    def test_edit_strip_bus_options_and_autosave_mark(self):
        self.h.post("/api/strip/HW6", {"gain_db": -3, "noise": 2, "ch_l": 3, "ch_r": 4, "routes": ["A7", "B5"]})
        self.h.post("/api/bus/A7", {"ch_l": 5, "ch_r": 6})
        self.h.post("/api/options", {"block": 128, "exclusive": True})
        self.assertGreaterEqual(len(self.saved), 3)
        st = self.h.j(self.h.get("/api/state"))
        s6 = next(s for s in st["strips"] if s["id"] == "HW6")
        self.assertEqual((s6["gain_db"], s6["noise"], s6["ch_l"], s6["routes"]), (-3.0, 2, 3, ["A7", "B5"]))
        self.assertEqual((st["block"], st["exclusive"]), (128, True))

    def test_validation_errors_are_400(self):
        for path, body in (("/api/strip/HW1", {"noise": 9}), ("/api/strip/HW1", {"nope": 1}), ("/api/strip/HW99", {"mute": True}),
                           ("/api/strip/HW1", {"routes": ["Z1"]}), ("/api/bus/A1", {"vban_port": 70000}),
                           ("/api/options", {"block": 100}), ("/api/options", {"x": 1}), ("/api/save", {"name": "../x"}),
                           ("/api/load", {"name": "inexistente"})):
            self.assertEqual(self.err(lambda p=path, b=body: self.h.post(p, b)), 400, (path, body))

    def test_security_headers_and_host(self):
        self.assertEqual(self.err(lambda: self.h.post("/api/start", {}, headers={"Content-Type": "application/json"})), 403)
        self.assertEqual(self.err(lambda: self.h.get("/api/state", headers={"Host": "evil.com"})), 403)
        self.assertEqual(self.err(lambda: self.h.post("/api/start", {}, headers={"X-FBT": "1", "Host": "evil.com"})), 403)

    def test_presets_roundtrip(self):
        self.h.post("/api/strip/HW1", {"gain_db": -9})
        self.h.post("/api/save", {"name": "meu preset"})
        self.assertEqual(self.h.j(self.h.get("/api/presets"))["presets"], ["meu preset"])
        self.h.post("/api/strip/HW1", {"gain_db": 0})
        self.h.post("/api/load", {"name": "meu preset"})
        self.assertEqual(self.eng.strip("HW1").gain_db, -9.0)
        self.h.post("/api/delete", {"name": "meu preset"})
        self.assertEqual(self.h.j(self.h.get("/api/presets"))["presets"], [])
        self.assertEqual(self.err(lambda: self.h.post("/api/delete", {"name": "meu preset"})), 400)

    def test_start_stop_without_devices(self):
        self.h.post("/api/start", {})
        self.assertTrue(self.h.j(self.h.get("/api/state"))["running"])
        self.h.post("/api/stop", {})
        self.assertFalse(self.eng.running)


class LifecycleTests(unittest.TestCase):
    def test_bye_exits_after_grace_and_reload_cancels(self):
        fired = threading.Event()
        lc = Lifecycle(fired.set, grace=0.4, idle=60, startup=60)
        lc.start()
        lc.ping()
        lc.bye()
        time.sleep(0.2)
        lc.ping()                      # recarregou a página
        time.sleep(0.7)
        self.assertFalse(fired.is_set())
        lc.bye()
        self.assertTrue(fired.wait(2))
        lc.stop()

    def test_startup_and_idle_timeouts(self):
        for kw, ping in ((dict(startup=0.3, idle=60), False), (dict(startup=60, idle=0.4), True)):
            fired = threading.Event()
            lc = Lifecycle(fired.set, grace=5, **kw)
            lc.start()
            if ping:
                lc.ping()
            self.assertTrue(fired.wait(2))
            lc.stop()


class SessionTests(unittest.TestCase):
    def test_autosave_and_restore(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "session.json"
            e = mk()
            e.set_strip("HW7", gain_db=-12, noise=3, ch_l=7, ch_r=8)
            e.start()
            a = AutoSave(e, path, delay=0.05)
            a.mark()
            time.sleep(0.3)
            a.close()
            e.stop()
            self.assertTrue(json.loads(path.read_text())["running"])
            e2 = mk()
            self.assertIsNone(restore(e2, path))
            try:
                self.assertTrue(e2.running)
                s = e2.strip("HW7")
                self.assertEqual((s.gain_db, s.noise, s.ch_l, s.ch_r), (-12.0, 3, 7, 8))
            finally:
                e2.stop()

    def test_corrupt_session_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "session.json"
            p.write_text("{não é json")
            self.assertIn("ignorada", restore(mk(), p))
            self.assertIsNone(restore(mk(), Path(d) / "nao-existe.json"))

    def test_app_command(self):
        cmd = app_command("/x/edge", "http://127.0.0.1:1/", Path("/tmp/d"))
        self.assertIn("--app=http://127.0.0.1:1/", cmd)
        self.assertTrue(any(c.startswith("--user-data-dir=") for c in cmd))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class ProcessTests(unittest.TestCase):
    """Roda o programa de verdade, como o usuário: fechar a janela (bye) encerra o processo."""

    def launch(self, data_dir, port, *extra):
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        return subprocess.Popen([sys.executable, "-m", "fbtmeeter", "--app", "--no-browser", "--port", str(port),
                                 "--data-dir", data_dir, "--no-discovery", *extra],
                                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def wait_up(self, port, p):
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.5)
                return
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
                if p.poll() is not None:
                    self.fail("processo terminou: " + (p.stdout.read() or ""))
        self.fail("servidor não subiu")

    def test_closing_window_stops_process_and_session_is_restored(self):
        with tempfile.TemporaryDirectory() as d:
            port = free_port()
            p = self.launch(d, port)
            try:
                self.wait_up(port, p)
                h = Http(port)
                h.post("/api/ping")
                h.post("/api/strip/HW3", {"gain_db": -7})
                h.post("/api/start")
                time.sleep(0.8)
                h.post("/api/bye")
                p.wait(timeout=15)
                self.assertEqual(p.returncode, 0)
            finally:
                if p.poll() is None:
                    p.kill()
                p.stdout.close()
            sess = json.loads((Path(d) / "session.json").read_text())
            self.assertTrue(sess["running"])
            port2 = free_port()
            p2 = self.launch(d, port2)
            try:
                self.wait_up(port2, p2)
                st = Http(port2).j(Http(port2).get("/api/state"))
                self.assertTrue(st["running"])
                self.assertEqual(next(s for s in st["strips"] if s["id"] == "HW3")["gain_db"], -7.0)
            finally:
                p2.kill()
                p2.wait()
                p2.stdout.close()

    def test_busy_or_forbidden_port_falls_back_to_another(self):
        """Windows erro 10013 / porta ocupada: o programa usa outra porta em vez de desistir."""
        with tempfile.TemporaryDirectory() as d:
            blocker = socket.socket()
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy = blocker.getsockname()[1]
            p = self.launch(d, busy)
            try:
                lines, line = [], ""
                for _ in range(100):
                    line = p.stdout.readline()
                    lines.append(line)
                    if "em http" in line:
                        break
                    self.assertIsNone(p.poll(), "caiu: " + line)
                self.assertTrue(any("usando a" in l for l in lines), lines)
                port = int(line.rsplit(":", 1)[1].strip("/\n "))
                self.assertNotEqual(port, busy)
                self.wait_up(port, p)
                # segunda execução acha a instância pela porta anotada e não sobe outra
                p2 = self.launch(d, busy)
                out, _ = p2.communicate(timeout=15)
                self.assertEqual(p2.returncode, 0)
                self.assertNotIn("em http", out)
            finally:
                p.kill()
                p.wait()
                p.stdout.close()
                blocker.close()

    def test_second_instance_does_not_start_another_server(self):
        with tempfile.TemporaryDirectory() as d:
            port = free_port()
            p = self.launch(d, port)
            try:
                self.wait_up(port, p)
                p2 = self.launch(d, port)
                out, _ = p2.communicate(timeout=15)
                self.assertEqual(p2.returncode, 0)
                self.assertNotIn("em http", out)
            finally:
                p.kill()
                p.wait()
                p.stdout.close()


if __name__ == "__main__":
    unittest.main()


class NoConsoleTests(unittest.TestCase):
    def test_runs_with_no_stdout_like_pythonw_and_writes_log(self):
        """Sem console (pythonw/exe janelado) stdout e stderr não existem: tudo vai para um log."""
        with tempfile.TemporaryDirectory() as d:
            port = free_port()
            code = ("import sys; sys.stdout = None; sys.stderr = None\n"
                    "from fbtmeeter.__main__ import main\n"
                    f"sys_exit = main(['--no-browser','--port','{port}','--data-dir',r'{d}','--no-discovery'])\n")
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            p = subprocess.Popen([sys.executable, "-c", code], cwd=str(ROOT), env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                for _ in range(100):
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.5)
                        break
                    except Exception:  # noqa: BLE001
                        time.sleep(0.1)
                        self.assertIsNone(p.poll(), "caiu sem stdout")
                else:
                    self.fail("não subiu")
                self.assertIn("FBT Meeter", (Path(d) / "fbtmeeter.log").read_text(encoding="utf-8"))
            finally:
                p.kill()
                p.wait()

    def test_launchers_hide_the_console(self):
        bat = (ROOT / "iniciar.bat").read_bytes().decode("ascii")
        self.assertIn("\r\n", bat)
        self.assertIn('start "" %PYW% FBTMeeter.pyw', bat)          # pythonw: sem console
        self.assertNotIn("-m fbtmeeter --app", bat)                    # não roda mais com python.exe visível
        vbs = (ROOT / "FBT Meeter.vbs").read_text(encoding="utf-8")
        self.assertIn(", 0, False", vbs)                           # janela oculta
        spec = (ROOT / "fbtmeeter.spec").read_text(encoding="utf-8")
        self.assertIn("console=False", spec)
        compile((ROOT / "FBTMeeter.pyw").read_text(encoding="utf-8"), "FBTMeeter.pyw", "exec")


class CheckAndLaunchTests(unittest.TestCase):
    def test_version_parsing_and_requirement(self):
        from fbtmeeter import check
        self.assertLess(check.parse("0.5.0"), check.MINIMUM["sounddevice"])      # 0.5.0 removeu o ASIO
        self.assertGreaterEqual(check.parse("0.5.4"), check.MINIMUM["sounddevice"])
        self.assertGreaterEqual(check.parse("0.5.1.post1"), check.MINIMUM["sounddevice"])
        self.assertIn("sounddevice>=0.5.1", (ROOT / "requirements.txt").read_text())

    def test_launchers_upgrade_old_libraries(self):
        bat = (ROOT / "iniciar.bat").read_bytes().decode("ascii")
        self.assertIn("-m fbtmeeter.check", bat)
        self.assertIn("pip install --upgrade", bat)
        self.assertIn("-m fbtmeeter.check", (ROOT / "FBT Meeter.vbs").read_text())
        self.assertTrue((ROOT / "diagnostico.bat").exists())

    def test_diagnostics_endpoint_and_cli(self):
        with tempfile.TemporaryDirectory() as d:
            eng = mk()
            srv = make_server(eng, 0, Path(d), None, None)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                h = Http(srv.server_address[1])
                j = h.j(h.get("/api/diagnostics"))
                self.assertIn("audio", j)
                self.assertIn("problems", j["audio"])
                self.assertEqual(j["io"]["block"], 256)
            finally:
                srv.shutdown()
                srv.server_close()
        out = subprocess.run([sys.executable, "-m", "fbtmeeter", "--diagnostico"], cwd=str(ROOT),
                             env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0)
        self.assertIn("problems", json.loads(out.stdout))


class LifecyclePersistTests(unittest.TestCase):
    def test_persist_callable_keeps_app_when_windows_close(self):
        from fbtmeeter.app import Lifecycle
        fired, keep = [], {"on": True}
        lc = Lifecycle(lambda: fired.append(1), grace=0.05, idle=60, startup=60, persist=lambda: keep["on"])
        lc.start()
        lc.ping(); lc.bye()
        time.sleep(0.6)
        self.assertEqual(fired, [])            # macros ativados: continua rodando sem janelas
        keep["on"] = False
        lc.ping(); lc.bye()
        time.sleep(0.6)
        self.assertEqual(fired, [1])           # macros desativados: encerra
        lc.stop()
