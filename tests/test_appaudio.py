"""Entrada "Programa": captura de áudio por aplicativo (backend falso; o Windows de verdade não roda aqui)."""
import os
import time
import unittest

import numpy as np

os.environ.setdefault("FBT_NO_SUPERVISE", "1")

from fbtmeeter.appaudio import AppManager, pcm_to_float  # noqa: E402
from fbtmeeter.engine import Engine  # noqa: E402


class FakeBackend:
    def __init__(self):
        self.pids = {"game.exe": [111]}
        self.opened = []
        self.callbacks = {}
        self.ok = True

    def available(self):
        return (self.ok, "" if self.ok else "sem proc-tap")

    def list_apps(self, everything=False):
        return [{"name": "Discord.exe", "pids": [5], "playing": True, "audio": True},
                {"name": "game.exe", "pids": [111], "playing": False, "audio": True}]

    def pids_for(self, exe):
        return list(self.pids.get(exe.lower(), []))

    def open(self, pid, on_data):
        self.opened.append(pid)
        self.callbacks[pid] = on_data
        fb = self

        class H:
            def stop(self_inner):
                fb.callbacks.pop(pid, None)

            def close(self_inner):
                pass
        return H()


def until(fn, t=3.0):
    end = time.time() + t
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


class PcmTests(unittest.TestCase):
    def test_float32_and_int16(self):
        f = np.array([[0.5, -0.5]] * 4, dtype="<f4")
        x = pcm_to_float(f.tobytes(), 4)
        self.assertEqual(x.shape, (4, 2))
        self.assertAlmostEqual(float(x[0, 0]), 0.5)
        i = (np.array([[16384, -16384]] * 4, dtype="<i2"))
        y = pcm_to_float(i.tobytes(), 4)
        self.assertAlmostEqual(float(y[0, 1]), -0.5, places=3)
        self.assertIsNone(pcm_to_float(b"", 0))


class AppSourceTests(unittest.TestCase):
    def setUp(self):
        self.e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        self.be = FakeBackend()
        self.e.apps = AppManager(self.e, backend=self.be)

    def tearDown(self):
        self.e.stop()

    def test_model_validates_source_and_name(self):
        self.e.set_strip("HW2", source="app", app_name="  Discord.exe ")
        self.assertEqual(self.e.strip("HW2").app_name, "Discord.exe")
        with self.assertRaises(ValueError):
            self.e.set_strip("HW2", app_name="a/b")
        with self.assertRaises(ValueError):
            self.e.set_strip("HW2", source="nada")
        self.assertEqual(self.e.strip("HW2").to_dict()["source"], "app")

    def test_capture_feeds_strip_and_reports_status(self):
        self.e.set_strip("HW2", source="app", app_name="game.exe", routes=["A2"])
        self.e.start()
        self.assertTrue(until(lambda: 111 in self.be.callbacks))
        self.assertTrue(until(lambda: self.e.apps.status(self.e.strip("HW2")).startswith("ok")))
        chunk = np.full((480, 2), 0.5, dtype="<f4")
        for _ in range(5):
            self.be.callbacks[111](chunk.tobytes(), 480)
            time.sleep(0.02)
        self.assertTrue(until(lambda: self.e.meters()["strips"]["HW2"][0] > -12))
        out = self.e.render_bus("A2", 128)
        self.assertEqual(out.shape, (128, 2))
        self.assertTrue(self.e.apps.live("HW2"))

    def test_waits_for_program_then_attaches_and_detaches(self):
        self.be.pids = {}
        self.e.set_strip("HW2", source="app", app_name="game.exe")
        self.e.start()
        self.assertTrue(until(lambda: "aguardando" in self.e.apps.status(self.e.strip("HW2"))))
        self.be.pids = {"game.exe": [222]}
        self.assertTrue(until(lambda: 222 in self.be.callbacks, 4))
        self.be.pids = {}
        self.assertTrue(until(lambda: 222 not in self.be.callbacks, 4))

    def test_two_processes_are_mixed(self):
        self.be.pids = {"game.exe": [1, 2]}
        self.e.set_strip("HW2", source="app", app_name="game.exe")
        self.e.start()
        self.assertTrue(until(lambda: {1, 2} <= set(self.be.callbacks)))
        w = self.e.apps.workers["HW2"]
        a = np.full((100, 2), 0.25, dtype="<f4")
        self.be.callbacks[1](a.tobytes(), 100)
        self.be.callbacks[2](a.tobytes(), 100)
        self.assertTrue(until(lambda: w.last_data > 0))

    def test_unavailable_backend_gives_clear_error_and_switching_source_stops_capture(self):
        self.be.ok = False
        self.e.set_strip("HW2", source="app", app_name="game.exe")
        self.e.start()
        self.assertIn("proc-tap", self.e.apps.status(self.e.strip("HW2")))
        self.be.ok = True
        self.e.apps.sync()
        self.assertTrue(until(lambda: 111 in self.be.callbacks))
        self.e.set_strip("HW2", source="device")
        self.assertTrue(until(lambda: 111 not in self.be.callbacks))

    def test_apps_list(self):
        r = self.e.apps.list()
        self.assertTrue(r["available"])
        self.assertEqual(r["apps"][0]["name"], "Discord.exe")
        self.be.ok = False
        self.assertFalse(self.e.apps.list()["available"])


if __name__ == "__main__":
    unittest.main()


class ObsTapTests(unittest.TestCase):
    def test_pcm_endpoint_streams_received_audio_and_releases_tap(self):
        import http.client
        import threading
        import tempfile
        from pathlib import Path
        from fbtmeeter.server import make_server
        e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        srv = make_server(e, 0, Path(tempfile.mkdtemp()), None, None)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/obs/pcm?stream=Teste-A2")
            r = c.getresponse()
            self.assertEqual(r.status, 200)
            self.assertTrue(until(lambda: "Teste-A2" in e.net.taps))
            x = np.full((480, 2), 0.5, dtype=np.float32)
            e.net.feed_taps("Teste-A2", 48000, x)
            got = b""
            end = time.time() + 3
            while len(got) < 480 * 4 and time.time() < end:
                got += r.read1(4096) if hasattr(r, "read1") else r.read(1)
            pcm = np.frombuffer(got[: (len(got) // 4) * 4], dtype="<i2")
            self.assertGreater(int(pcm.max()), 16000)               # ~0,5 de escala cheia
            self.assertTrue(any(s["name"] == "Teste-A2" and s["obs"] == 1 for s in e.net.streams()))
            c.close()
            e.net.feed_taps("Teste-A2", 48000, x)                   # a escrita seguinte percebe o fechamento
            self.assertTrue(until(lambda: "Teste-A2" not in e.net.taps, 8))
            c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c2.request("GET", "/obs/pcm?stream=" + "x" * 40)
            self.assertEqual(c2.getresponse().status, 400)
            c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c3.request("GET", "/obs?stream=A")
            r3 = c3.getresponse()
            self.assertEqual(r3.status, 200)
            self.assertIn(b"/obs/pcm", r3.read())
        finally:
            srv.shutdown()
            e.stop()


class ObsEndToEndTests(unittest.TestCase):
    def test_udp_vban_packet_reaches_obs_tap_without_any_strip(self):
        import socket
        from fbtmeeter.vban import encode_packet
        s0 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s0.bind(("127.0.0.1", 0))
        port = s0.getsockname()[1]
        s0.close()
        e = Engine(sample_rate=48000, block=128, net_options={"vban_port": port, "enable_discovery": False})
        tap = e.net.open_tap("Discord-A2")          # nenhum strip em modo VBAN, motor desligado
        try:
            self.assertTrue(until(lambda: e.net.rx is not None))
            snd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            pcm = np.full((128, 2), 0.25, dtype=np.float32)
            for i in range(6):
                snd.sendto(encode_packet("Discord-A2", 48000, i, pcm), ("127.0.0.1", e.net.rx.port))
                time.sleep(0.01)
            got = tap.pull(2.0)
            self.assertIsNotNone(got)
            rate, x = got
            self.assertEqual(rate, 48000)
            self.assertGreater(float(x.max()), 0.2)
        finally:
            e.net.close_tap(tap)
            e.stop()


def test_app_strip_can_send_over_vban_with_auto_name():
    from fbtmeeter.engine import Engine
    eng = Engine()
    eng.set_strip("HW2", source="app", app_name="brave.exe")
    eng.set_strip("HW2", send_name="auto")
    s = eng.strip("HW2")
    assert s.send_name and len(s.send_name) <= 16
    eng.set_strip("HW2", send_name="")
    assert not eng.strip("HW2").send_name


def test_pcm_with_unknown_frame_count_is_accepted():
    import numpy as np
    from fbtmeeter.appaudio import pcm_to_float
    pcm = (np.ones((480, 2), dtype="<f4") * 0.5).tobytes()
    for frames in (-1, 0):
        x = pcm_to_float(pcm, frames)
        assert x is not None and x.shape == (480, 2) and abs(float(x[0, 0]) - 0.5) < 1e-6


def test_proctap_exposes_the_class_we_use():
    import pytest
    proctap = pytest.importorskip("proctap")
    assert getattr(proctap, "ProcessAudioCapture", None) or getattr(proctap, "ProcTap", None)


def test_crash_guard_blocks_capture_after_unclean_exit(tmp_path):
    guard = tmp_path / "g.lock"
    guard.write_text("1")          # sobrou de uma queda anterior
    eng = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
    be = FakeBackend()
    eng.apps = AppManager(eng, backend=be)
    eng.apps.guard_file = guard
    eng.set_strip("HW2", source="app", app_name="game.exe", routes=["A2"])
    eng.start()
    try:
        assert eng.apps.blocked and not eng.apps.workers and not be.opened
        assert not guard.exists()
        assert "desligada" in eng.apps.status(eng.strip("HW2"))
        eng.set_strip("HW2", app_name="Discord.exe")      # o usuário escolhe de novo: tenta outra vez
        assert not eng.apps.blocked and eng.apps.workers
        assert guard.exists()
    finally:
        eng.stop()
    assert not guard.exists()      # saída normal limpa a marca
