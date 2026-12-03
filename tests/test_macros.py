import json
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path

import numpy as np
from scipy.io import wavfile

from fbtmeeter import hotkeys
from fbtmeeter.engine import Engine
from fbtmeeter.macros import MacroError, MacroService
from fbtmeeter.server import make_server
from tests.test_app import Http


class FakeBackend:
    def __init__(self, refuse=()):
        self.bound, self.refuse = {}, set(refuse)

    def apply(self, bindings):
        self.bound = dict(bindings)
        return {h: (k not in self.refuse) for h, k in bindings.items()}

    def stop(self):
        self.bound = {}


def eng():
    return Engine(sample_rate=48000, block=256, net_options={"enable_discovery": False})


def wav(path, seconds=0.5, level=0.4, rate=48000):
    n = int(rate * seconds)
    wavfile.write(path, rate, (np.full((n, 2), level) * 32767).astype(np.int16))


class HotkeyParseTests(unittest.TestCase):
    def test_parse_and_normalize(self):
        self.assertEqual(hotkeys.normalize("ctrl + alt + m"), "Ctrl+Alt+M")
        self.assertEqual(hotkeys.normalize("shift+f5"), "Shift+F5")
        self.assertEqual(hotkeys.normalize("f9"), "F9")
        self.assertEqual(hotkeys.normalize("win+up"), "Win+Up")
        self.assertEqual(hotkeys.parse("Ctrl+Alt+M"), (hotkeys.MOD_CONTROL | hotkeys.MOD_ALT, ord("M")))

    def test_rejects_bad_hotkeys(self):
        for bad in ("", "m", "ctrl", "ctrl+a+b", "ctrl+xx", "5"):
            with self.assertRaises(ValueError, msg=bad):
                hotkeys.parse(bad)

    def test_manager_registers_reports_conflicts_and_fires(self):
        fired = []
        be = FakeBackend(refuse=[hotkeys.parse("ctrl+alt+x")])
        hm = hotkeys.HotkeyManager(fired.append, backend=be)
        errs = hm.set_bindings({"a": "Ctrl+Alt+M", "b": "Ctrl+Alt+X", "c": "Ctrl+Alt+M", "d": "m"})
        self.assertEqual(set(errs), {"b", "c", "d"})
        self.assertEqual(len(be.bound), 2)                       # a e b foram tentados; b foi recusado
        hid = next(h for h, b in hm._ids.items() if b == "a")
        hm._fire(hid)
        time.sleep(0.1)
        self.assertEqual(fired, ["a"])
        hm.clear()
        self.assertEqual(be.bound, {})


class MacroServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.e = eng()
        self.restarted = threading.Event()
        self.be = FakeBackend()
        self.m = MacroService(self.e, Path(self.tmp.name), on_restart=self.restarted.set, backend=self.be)
        self.e.start = lambda: None   # sem placa de som nos testes

    def add(self, label, actions, hotkey=""):
        self.m.replace_buttons([*self.m.buttons, {"label": label, "hotkey": hotkey, "actions": actions}])
        return self.m.buttons[-1]["id"]

    def test_mute_toggle_on_off_for_strips_and_buses(self):
        bid = self.add("Mic", [{"type": "mute", "target": "strip", "id": "HW1"}])
        self.m.run(bid)
        self.assertTrue(self.e.strip("HW1").mute)
        self.assertTrue(self.m.button_state(self.m.find(bid)))
        self.m.run(bid)
        self.assertFalse(self.e.strip("HW1").mute)
        b2 = self.add("A1 off", [{"type": "mute", "target": "bus", "id": "A1", "mode": "on"}])
        self.m.run(b2)
        self.m.run(b2)
        self.assertTrue(self.e.bus("A1").mute)

    def test_volume_step_set_and_clamp(self):
        up = self.add("+", [{"type": "volume", "target": "strip", "id": "HW1", "mode": "step", "value": 3}])
        down = self.add("-", [{"type": "volume", "target": "strip", "id": "HW1", "mode": "step", "value": -5}])
        setv = self.add("set", [{"type": "volume", "target": "bus", "id": "A2", "mode": "set", "value": -10}])
        self.m.run(up)
        self.m.run(up)
        self.assertAlmostEqual(self.e.strip("HW1").gain_db, 6.0)
        self.m.run(down)
        self.assertAlmostEqual(self.e.strip("HW1").gain_db, 1.0)
        for _ in range(10):
            self.m.run(up)
        self.assertLessEqual(self.e.strip("HW1").gain_db, 12.0)
        self.m.run(setv)
        self.assertAlmostEqual(self.e.bus("A2").gain_db, -10.0)

    def test_route_toggle_for_a_and_b_outputs(self):
        a3 = self.add("A3", [{"type": "route", "strip": "HW1", "bus": "A3"}])
        b2 = self.add("B2", [{"type": "route", "strip": "HW1", "bus": "B2", "mode": "on"}])
        self.m.run(a3)
        self.assertIn("A3", self.e.strip("HW1").routes)
        self.m.run(a3)
        self.assertNotIn("A3", self.e.strip("HW1").routes)
        self.m.run(b2)
        self.assertIn("B2", self.e.strip("HW1").routes)

    def test_several_actions_in_order_and_restart(self):
        bid = self.add("Combo", [{"type": "mute", "target": "strip", "id": "HW1", "mode": "on"},
                                 {"type": "volume", "target": "strip", "id": "HW2", "mode": "set", "value": -6},
                                 {"type": "restart"}])
        self.m.run(bid)
        self.assertTrue(self.e.strip("HW1").mute)
        self.assertEqual(self.e.strip("HW2").gain_db, -6)
        self.assertTrue(self.restarted.wait(2))

    def test_sound_plays_on_chosen_output_together_with_mic_and_stops(self):
        f = Path(self.tmp.name) / "som.wav"
        wav(str(f), level=0.4)
        bid = self.add("Som", [{"type": "sound", "mode": "toggle", "path": str(f), "bus": "A1", "gain_db": 0}])
        self.m.run(bid)
        self.assertTrue(self.e.sound_playing(bid))
        self.assertTrue(self.m.button_state(self.m.find(bid)))
        out = self.e.render_bus("A1", 256)
        self.assertAlmostEqual(float(out[:, 0].mean()), 0.4, delta=0.02)
        self.assertAlmostEqual(float(self.e.render_bus("A2", 256).max()), 0.0)   # só na saída escolhida
        self.m.run(bid)                                                          # alterna: para
        self.assertFalse(self.e.sound_playing(bid))
        self.assertEqual(float(self.e.render_bus("A1", 256).max()), 0.0)

    def test_sound_ends_by_itself_and_resamples(self):
        f = Path(self.tmp.name) / "curto.wav"
        wav(str(f), seconds=0.05, level=0.3, rate=44100)
        self.e.play_sound("k", str(f), "A1")
        for _ in range(20):
            self.e.render_bus("A1", 256)
        self.assertFalse(self.e.sound_playing("k"))

    def test_validation_errors(self):
        for bad in ([{"type": "mute", "target": "strip", "id": "XX"}], [{"type": "route", "strip": "HW1", "bus": "Z9"}],
                    [{"type": "sound", "mode": "play", "path": "", "bus": "A1"}], [{"type": "nada"}],
                    [{"type": "volume", "target": "bus", "id": "A1", "value": 999}]):
            with self.assertRaises(MacroError, msg=str(bad)):
                self.m.replace_buttons([{"label": "x", "actions": bad}])
        with self.assertRaises(MacroError):
            self.m.replace_buttons([{"label": "x", "hotkey": "m", "actions": []}])

    def test_persistence_active_flag_and_hotkeys(self):
        bid = self.add("Mic", [{"type": "mute", "target": "strip", "id": "HW1"}], hotkey="ctrl+alt+m")
        self.assertEqual(self.m.find(bid)["hotkey"], "Ctrl+Alt+M")
        self.assertEqual(self.be.bound, {})                      # inativo: nenhum atalho registrado
        self.m.set_active(True)
        self.assertEqual(len(self.be.bound), 1)
        self.assertTrue(self.m.describe()["buttons"][0]["hotkey_on"])
        self.m.set_active_on_start(True)
        be2 = FakeBackend()
        m2 = MacroService(self.e, Path(self.tmp.name), backend=be2)
        self.assertEqual([b["label"] for b in m2.buttons], ["Mic"])
        self.assertFalse(m2.active)
        m2.start()                                               # "iniciar sempre ativo"
        self.assertTrue(m2.active)
        self.assertEqual(len(be2.bound), 1)
        m2.set_active(False)
        self.assertEqual(be2.bound, {})

    def test_button_color_is_validated_and_saved(self):
        self.m.replace_buttons([{"label": "a", "color": "#FF0000", "actions": []},
                                {"label": "b", "color": "vermelho", "actions": []}])
        self.assertEqual([b["color"] for b in self.m.buttons], ["#ff0000", ""])
        m2 = MacroService(self.e, Path(self.tmp.name), backend=FakeBackend())
        self.assertEqual(m2.buttons[0]["color"], "#ff0000")

    def test_ran_counter_and_show_on_start_option(self):
        bid = self.add("Mic", [{"type": "mute", "target": "strip", "id": "HW1"}])
        self.assertEqual(self.m.describe()["buttons"][0]["ran"], 0)
        self.m.run(bid)
        self.m.run(bid)
        self.assertEqual(self.m.describe()["buttons"][0]["ran"], 2)
        self.assertFalse(self.m.show_on_start)
        self.m.set_show_on_start(True)
        m2 = MacroService(self.e, Path(self.tmp.name), backend=FakeBackend())
        self.assertTrue(m2.show_on_start)

    def test_rename_button(self):
        bid = self.add("Antigo", [])
        b = dict(self.m.find(bid), label="Novo nome")
        self.m.replace_buttons([b])
        self.assertEqual(self.m.find(bid)["label"], "Novo nome")


class PickerTests(unittest.TestCase):
    def test_uses_native_dialog_on_windows_and_falls_back_with_clear_error(self):
        from unittest import mock
        from fbtmeeter import macros as mm
        with mock.patch.object(mm.sys, "platform", "win32"), \
                mock.patch.object(mm, "_windows_open_dialog", return_value="C:\\som.wav"):
            self.assertEqual(mm.pick_audio_file(), "C:\\som.wav")
        with mock.patch.object(mm.sys, "platform", "win32"), \
                mock.patch.object(mm, "_windows_open_dialog", side_effect=OSError("x")), \
                mock.patch.object(mm, "_tk_open_dialog", return_value="D:\\a.wav"):
            self.assertEqual(mm.pick_audio_file(), "D:\\a.wav")                 # sem o nativo, tenta o tkinter
        with mock.patch.object(mm.sys, "platform", "win32"), \
                mock.patch.object(mm, "_windows_open_dialog", side_effect=OSError("x")), \
                mock.patch.object(mm, "_tk_open_dialog", side_effect=ImportError("No module named 'tkinter'")):
            with self.assertRaises(MacroError) as cm:
                mm.pick_audio_file()
            self.assertIn("cole o caminho", str(cm.exception))


class MacroApiTests(unittest.TestCase):
    def test_endpoints_and_page(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        e = eng()
        m = MacroService(e, Path(tmp.name), backend=FakeBackend())
        srv = make_server(e, 0, Path(tmp.name), None, None, None, m)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        h = Http(srv.server_address[1])
        self.assertIn(b"FBT Macro", h.get("/macros").read())
        d = h.j(h.post("/api/macros", {"op": "buttons", "value": [
            {"label": "Mic", "hotkey": "Ctrl+M", "actions": [{"type": "mute", "target": "strip", "id": "HW1"}]}]}))
        self.assertEqual(d["buttons"][0]["label"], "Mic")
        bid = d["buttons"][0]["id"]
        self.assertIn("mudo", h.j(h.post("/api/macros/run", {"id": bid}))["result"])
        self.assertTrue(h.j(h.get("/api/macros"))["buttons"][0]["state"])
        self.assertTrue(h.j(h.post("/api/macros", {"op": "active", "value": True}))["active"])
        with self.assertRaises(urllib.error.HTTPError) as cm:
            h.post("/api/macros", {"op": "buttons", "value": [{"label": "x", "actions": [{"type": "mute", "target": "strip", "id": "ZZ"}]}]})
        self.assertEqual(cm.exception.code, 400)
        h.post("/api/reset")
        self.assertEqual(h.j(h.get("/api/macros"))["buttons"], [])


if __name__ == "__main__":
    unittest.main()


class Mp3Tests(unittest.TestCase):
    def test_mp3_decodes_via_ffmpeg_fallback(self):
        import shutil, subprocess, tempfile, os
        if not shutil.which("ffmpeg"):
            self.skipTest("sem ffmpeg")
        from fbtmeeter import sounds
        d = tempfile.mkdtemp()
        p = os.path.join(d, "t.mp3")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5", p], check=True)
        data = sounds.load_audio(p, 48000)
        self.assertEqual(data.shape[1], 2)
        self.assertGreater(len(data), 20000)
        self.assertGreater(float(abs(data).max()), 0.05)


class SoundToStripTests(unittest.TestCase):
    def test_sound_to_strip_follows_its_routes(self):
        import numpy as np
        from fbtmeeter.engine import Engine
        from fbtmeeter.sounds import SoundPlayer
        e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        e.set_strip("HW1", routes=["B1"])
        e._sounds["k"] = SoundPlayer(np.full((48000, 2), 0.5, dtype=np.float32), "HW1", 0.0, False)
        self.assertGreater(float(abs(e.render_bus("B1", 128, "dev")).max()), 0.1)
        self.assertLess(float(abs(e.render_bus("A1", 128, "dev")).max()), 0.01)

    def test_sound_on_two_routes_plays_at_normal_speed_and_ignores_bus_gain(self):
        import numpy as np
        from fbtmeeter.engine import Engine
        from fbtmeeter.sounds import SoundPlayer
        e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        e.set_strip("HW1", routes=["A1", "B1"])
        e.set_bus("B1", gain_db=-60)
        ramp = np.stack([np.arange(48000, dtype=np.float32) / 100000.0] * 2, axis=1)
        e._sounds["k"] = SoundPlayer(ramp, "HW1", 0.0, False)
        for _ in range(3):
            a = e.render_bus("A1", 128, "dev")
            b = e.render_bus("B1", 128, "dev")
        np.testing.assert_allclose(a, b, atol=1e-6)               # as duas saídas ouvem a mesma coisa
        np.testing.assert_allclose(a[:, 0], ramp[256:384, 0], atol=1e-6)   # 3º bloco = amostras 256..383 (velocidade normal)

    def test_strip_meter_moves_with_macro_sound_and_state_has_port_active(self):
        import numpy as np
        from fbtmeeter.engine import Engine
        from fbtmeeter.sounds import SoundPlayer
        e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        e.set_strip("HW1", routes=["B1"])
        e._sounds["k"] = SoundPlayer(np.full((48000, 2), 0.5, dtype=np.float32), "HW1", 0.0, False)
        e.render_bus("B1", 128, "dev")
        self.assertGreater(e.meters()["strips"]["HW1"][0], -12)
        st = e.state()
        self.assertIn("port_active", st["buses"][0])
        self.assertIsNone(st["buses"][0]["port_active"])

    def test_muted_meter_keeps_showing_signal_and_reports_muted(self):
        import numpy as np
        from fbtmeeter.engine import Engine
        e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        e.set_strip("HW1", mute=True)
        for _ in range(3):
            e.process_strip("HW1", np.full((128, 2), 0.5, dtype=np.float32))
        m = e.meters()
        self.assertGreater(m["strips"]["HW1"][0], -12)
        self.assertTrue(m["muted"]["HW1"])

    def test_sound_on_strip_is_included_in_its_own_vban_send(self):
        import numpy as np
        from fbtmeeter.engine import Engine
        from fbtmeeter.sounds import SoundPlayer
        e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        e._sounds["k"] = SoundPlayer(np.full((48000, 2), 0.5, dtype=np.float32), "HW1", 0.0, False)
        out = e.render_strip("HW1", 128, "net")
        self.assertGreater(float(abs(out).max()), 0.4)


class PanelTests(unittest.TestCase):
    def test_panel_keeps_order_drops_unknown_and_deleted(self):
        import tempfile
        from fbtmeeter.engine import Engine
        from fbtmeeter.macros import MacroService
        d = tempfile.mkdtemp()
        e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        m = MacroService(e, d, backend=FakeBackend())
        mk = lambda n: {"id": "", "label": n, "hotkey": "", "actions": [{"type": "mute", "target": "strip", "id": "HW1", "mode": "toggle"}]}
        m.replace_buttons([mk("a"), mk("b"), mk("c")])
        ids = [b["id"] for b in m.buttons]
        m.set_panel([ids[2], "nope", ids[0], ids[2]])
        self.assertEqual(m.panel, [ids[2], ids[0]])
        m.replace_buttons([b for b in m.buttons if b["id"] != ids[0]])
        self.assertEqual(m.panel, [ids[2]])
        m2 = MacroService(e, d, backend=FakeBackend())
        self.assertEqual(m2.panel, [ids[2]])                      # persiste
        self.assertEqual(m2.describe()["panel"], [ids[2]])
        m2.reset()
        self.assertEqual(m2.panel, [])


class MiniSizeTests(unittest.TestCase):
    def test_mini_size_default_fits_buttons_and_is_remembered(self):
        import tempfile
        from fbtmeeter.engine import Engine
        from fbtmeeter.macros import MacroService
        d = tempfile.mkdtemp()
        e = Engine(sample_rate=48000, block=128, net_options={"enable_discovery": False})
        m = MacroService(e, d, backend=FakeBackend())
        mk = lambda n: {"id": "", "label": n, "hotkey": "", "actions": [{"type": "mute", "target": "strip", "id": "HW1", "mode": "toggle"}]}
        m.replace_buttons([mk(str(i)) for i in range(6)])
        m.set_panel([b["id"] for b in m.buttons[:2]])
        w2, h2 = map(int, m.mini_window_size().split(","))
        m.set_panel([b["id"] for b in m.buttons])
        w6, h6 = map(int, m.mini_window_size().split(","))
        self.assertGreater(w6, w2)
        self.assertGreater(h6, h2)                      # mais botões = janela maior
        m.set_mini_size(500, 321)
        self.assertEqual(m.mini_window_size(), "500,321")
        self.assertEqual(MacroService(e, d, backend=FakeBackend()).mini_window_size(), "500,321")   # persiste
        with self.assertRaises(MacroError):
            m.set_mini_size(10, 10)
