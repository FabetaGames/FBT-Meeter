import os
import unittest
from unittest import mock

import numpy as np

from fbtmeeter import devices
from fbtmeeter.dsp import lin_to_db
from fbtmeeter.engine import Engine

BLK = 256
USER_ERROR = ("Error starting stream: Unanticipated host error [PaErrorCode -9999]: "
              "'GetNameFromCategory: usbTerminalGUID = 7D1E ' [Windows WDM-KS error -9999]")


class Rec:
    opened: list = []

    def __init__(self, kind, **kw):
        self.kind, self.kw = kind, kw
        self.cb = kw["callback"]
        self.closed = False
        Rec.opened.append(self)

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        self.closed = True


class FakeSD:
    def __init__(self, fail_exclusive=False, asio_fail_until=0):
        self.fail_exclusive = fail_exclusive
        self.asio_fail_until = asio_fail_until  # quantas tentativas ASIO falham antes de uma abrir
        self.asio_tries = 0

    def _check(self, kw):
        es = kw.get("extra_settings")
        if isinstance(es, tuple) and es[:1] == ("asio",):
            self.asio_tries += 1
            if self.asio_tries <= self.asio_fail_until:
                raise RuntimeError("Unanticipated host error [PaErrorCode -9999]: ASIO")
        if kw["device"] == 99:  # índice do WDM-KS
            raise RuntimeError(USER_ERROR)
        if self.fail_exclusive and es == ("excl",):
            raise RuntimeError("Device unavailable [PaErrorCode -9985]")

    def InputStream(self, **kw):
        self._check(kw)
        return Rec("in", **kw)

    def OutputStream(self, **kw):
        self._check(kw)
        return Rec("out", **kw)

    def Stream(self, **kw):
        return Rec("duplex", **kw)

    def AsioSettings(self, channel_selectors):
        return ("asio", tuple(channel_selectors))

    def WasapiSettings(self, exclusive=False, auto_convert=False):
        return ("excl",) if exclusive else ("shared",)

    def query_hostapis(self):
        return [{"name": "Windows WASAPI"}, {"name": "ASIO"}, {"name": "Windows WDM-KS"}]

    def query_devices(self, device=None, kind=None):
        if kind == "output":
            return {"name": "Fone USB"}
        if kind == "input":
            return {"name": "Mic mono"}
        d = lambda api, name, i, o: {"name": name, "hostapi": api, "max_input_channels": i, "max_output_channels": o}
        devs = [d(0, "Interface 8x8", 8, 8), d(0, "Fone USB", 0, 2), dict(d(1, "Interface 8x8", 8, 8), default_samplerate=44100), d(0, "Mic mono", 1, 0)]
        devs += [d(2, "x", 0, 0)] * 95
        devs.append(d(2, "Mic mono", 1, 0))  # índice 99
        return devs


def mk(**kw):
    return Engine(sample_rate=48000, block=BLK, net_options={"enable_discovery": False}, **kw)


def lv(e, sid):
    """Nível dos medidores (dB) sem a queda que meters() aplica."""
    return [lin_to_db(v) for v in e._srt[sid].meter.level]


def feed(cb, data, n=3):
    for _ in range(n):  # o ganho sobe em rampa no primeiro bloco
        cb(data, BLK, None, None)


class Base(unittest.TestCase):
    fail_exclusive = False

    def setUp(self):
        Rec.opened.clear()
        p = mock.patch.object(devices, "sd", FakeSD(self.fail_exclusive))
        p.start()
        self.addCleanup(p.stop)


class ChannelMappingTests(Base):
    def test_two_strips_share_one_stream_with_different_channel_pairs(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]", ch_l=1, ch_r=2, routes=["A1"])
        e.set_strip("HW2", device="Interface 8x8 [Windows WASAPI]", ch_l=3, ch_r=3, routes=["A1"])
        e.start()
        try:
            ins = [r for r in Rec.opened if r.kind == "in"]
            self.assertEqual(len(ins), 1)
            self.assertEqual(ins[0].kw["channels"], 3)
            data = np.zeros((BLK, 3), np.float32)
            data[:, 0], data[:, 1], data[:, 2] = 0.1, 0.2, 0.4
            feed(ins[0].cb, data)
            m = {k: lv(e, k) for k in ("HW1", "HW2")}
            self.assertAlmostEqual(m["HW1"][0], 20 * np.log10(0.1), delta=0.2)
            self.assertAlmostEqual(m["HW1"][1], 20 * np.log10(0.2), delta=0.2)
            self.assertAlmostEqual(m["HW2"][0], m["HW2"][1], delta=0.01)
            self.assertAlmostEqual(m["HW2"][0], 20 * np.log10(0.4), delta=0.2)
        finally:
            e.stop()

    def test_bus_writes_left_and_right_to_chosen_output_channels(self):
        e = mk()
        e.set_strip("HW1", routes=["A1"], pan=-1.0)
        e.set_bus("A1", device="Fone USB [Windows WASAPI]", ch_l=2, ch_r=1)
        e.start()
        try:
            out = next(r for r in Rec.opened if r.kind == "out")
            for _ in range(12):
                e.process_strip("HW1", np.full((BLK, 2), 0.5, np.float32))
                buf = np.zeros((BLK, 2), np.float32)
                out.cb(buf, BLK, None, None)
            self.assertGreater(float(np.abs(buf[:, 1]).max()), 0.3)  # esquerdo foi para o canal 2
            self.assertLess(float(np.abs(buf[:, 0]).max()), 0.01)
        finally:
            e.stop()

    def test_asio_opens_only_selected_channels_with_selectors(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [ASIO]", ch_l=5, ch_r=6)
        e.start()
        try:
            r = next(r for r in Rec.opened if r.kind == "in")
            self.assertEqual(r.kw["channels"], 2)
            self.assertEqual(r.kw["extra_settings"], ("asio", (4, 5)))
            self.assertEqual(r.kw["blocksize"], 0)
            data = np.zeros((BLK, 2), np.float32)
            data[:, 0], data[:, 1] = 0.25, 0.5
            feed(r.cb, data)
            m = lv(e, "HW1")
            self.assertAlmostEqual(m[0], 20 * np.log10(0.25), delta=0.2)
            self.assertAlmostEqual(m[1], 20 * np.log10(0.5), delta=0.2)
        finally:
            e.stop()

    def test_asio_input_and_output_of_same_card_become_one_duplex_stream(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [ASIO]", ch_l=1, ch_r=2, routes=["A1"])
        e.set_bus("A1", device="Interface 8x8 [ASIO]", ch_l=3, ch_r=4)
        e.start()
        try:
            self.assertEqual([r.kind for r in Rec.opened], ["duplex"])
            r = Rec.opened[0]
            self.assertEqual(r.kw["channels"], (2, 2))
            self.assertEqual(r.kw["extra_settings"], (("asio", (0, 1)), ("asio", (2, 3))))
            st = e.state()
            self.assertTrue(st["strips"][0]["status"].startswith("ok"))
            self.assertTrue(st["buses"][0]["status"].startswith("ok"))
            ind, outd = np.full((BLK, 2), 0.5, np.float32), np.zeros((BLK, 2), np.float32)
            for _ in range(12):
                r.cb(ind, outd, BLK, None, None)
            self.assertGreater(float(np.abs(outd).max()), 0.3)
        finally:
            e.stop()

    def test_invalid_channel_gives_clear_error_and_does_not_block_others(self):
        e = mk()
        e.set_strip("HW1", device="Mic mono [Windows WASAPI]", ch_l=2)
        e.set_strip("HW2", device="Interface 8x8 [Windows WASAPI]")
        e.start()
        try:
            st = {s["id"]: s["status"] for s in e.state()["strips"]}
            self.assertIn("não existe", st["HW1"])
            self.assertTrue(st["HW2"].startswith("ok"))
        finally:
            e.stop()

    def test_mono_device_defaults_to_same_channel_on_both_sides(self):
        e = mk()
        e.set_strip("HW1", device="Mic mono [Windows WASAPI]")
        e.start()
        try:
            r = next(r for r in Rec.opened if r.kind == "in")
            self.assertEqual(r.kw["channels"], 1)
            feed(r.cb, np.full((BLK, 1), 0.5, np.float32))
            m = lv(e, "HW1")
            self.assertAlmostEqual(m[0], m[1], delta=0.01)
        finally:
            e.stop()

    def test_changing_one_channel_does_not_restart_other_streams(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]")
        e.set_bus("A1", device="Fone USB [Windows WASAPI]")
        e.start()
        try:
            out = next(r for r in Rec.opened if r.kind == "out")
            e.set_strip("HW1", ch_l=3, ch_r=4)
            self.assertFalse(out.closed)
            self.assertEqual(sum(1 for r in Rec.opened if r.kind == "in"), 2)
        finally:
            e.stop()


class WdmKsTests(Base):
    def test_wdmks_hidden_wasapi_first_and_old_key_migrates(self):
        keys = [d["key"] for d in devices.list_devices()["inputs"]]
        self.assertNotIn("Mic mono [Windows WDM-KS]", keys)
        self.assertEqual(keys[0].split(" [")[1][:-1], "Windows WASAPI")
        e = mk()
        e.set_strip("HW1", device="Mic mono [Windows WDM-KS]")
        e.start()
        try:
            st = e.state()["strips"][0]
            self.assertEqual(st["device"], "Mic mono [Windows WASAPI]")
            self.assertTrue(st["status"].startswith("ok"))
        finally:
            e.stop()

    def test_open_failure_shows_actionable_message(self):
        e = mk()
        with mock.patch.dict(os.environ, {"FBT_SHOW_WDMKS": "1"}):
            e.set_strip("HW1", device="Mic mono [Windows WDM-KS]")
            e.start()
            try:
                status = e.state()["strips"][0]["status"]
            finally:
                e.stop()
        # a API escolhida (WDM-KS) falha, então o programa abre sozinho a versão WASAPI do mesmo dispositivo
        self.assertTrue(status.startswith("ok"), status)
        self.assertIn("usando Windows WASAPI", status)
        self.assertIn("WASAPI", e._srt["HW1"].used)

    def test_asio_auto_finds_the_channel_with_signal(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [ASIO]", routes=["A1"])   # canais "auto"
        e.start()
        try:
            ins = [r for r in Rec.opened if r.kind == "in"]
            self.assertEqual(len(ins), 1)
            self.assertEqual(ins[0].kw["channels"], 8)                      # abriu todos para procurar
            data = np.zeros((BLK, 8), np.float32)
            data[:, 4] = 0.2                                                # microfone no canal 5
            feed(ins[0].cb, data)
            self.assertAlmostEqual(lv(e, "HW1")[0], 20 * np.log10(0.2), delta=0.3)
            self.assertIn("canal 5", e.state()["strips"][0]["status"])
            data[:, 4] = 0.0
            data[:, 1] = 0.1                                                # sinal volta ao par padrão
            feed(ins[0].cb, data)
            self.assertNotIn("detectado", e.state()["strips"][0]["status"])
        finally:
            e.stop()

    def test_input_device_plus_vban_sends_processed_audio(self):
        import socket
        from fbtmeeter.vban import decode_packet
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(3)
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]", ch_l=1, ch_r=2, routes=["A1"])
        e.start()
        try:
            e.set_strip("HW1", source="both", send_host="127.0.0.1", send_port=rx.getsockname()[1])
            st = e.strip("HW1")
            self.assertTrue(st.send_name)                         # nome automático
            self.assertIn("S:HW1", e.net.senders)
            self.assertIn("A1", st.routes)                        # continua indo para a placa de som
            ins = [r for r in Rec.opened if r.kind == "in"]
            data = np.full((BLK, 2), 0.25, np.float32)
            got = None
            for _ in range(200):
                feed(ins[-1].cb, data)
                try:
                    pkt, _a = rx.recvfrom(4096)
                except socket.timeout:
                    break
                got = decode_packet(pkt)
                if got and float(np.abs(got[-1]).max()) > 0.2:
                    break
            self.assertIsNotNone(got)
            self.assertGreater(float(np.abs(got[-1]).max()), 0.2)   # o áudio da entrada chega no pacote
            self.assertIn("VBAN", e.state()["strips"][0]["status"])
        finally:
            e.stop()
            rx.close()

    def test_supervisor_reopens_failed_and_dead_streams(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]", ch_l=1, ch_r=2, routes=["A1"])
        e.start()
        try:
            n = len([r for r in Rec.opened if r.kind == "in"])
            self.assertFalse(e._supervise())          # tudo ok: não mexe
            g = next(iter(e._groups.values()))
            g.stream.active = False                   # dispositivo sumiu
            self.assertTrue(e._supervise())
            self.assertEqual(len([r for r in Rec.opened if r.kind == "in"]), n + 1)
            next(iter(e._groups.values())).stream = None   # falha na abertura
            self.assertTrue(e._supervise())
            self.assertIsNotNone(next(iter(e._groups.values())).stream)
        finally:
            e.stop()

    def test_open_failure_without_alternative_shows_actionable_message(self):
        e = mk()
        with mock.patch.dict(os.environ, {"FBT_SHOW_WDMKS": "1"}), \
                mock.patch.object(Engine, "_alternates", lambda self, d, k: []):
            e.set_strip("HW1", device="Mic mono [Windows WDM-KS]")
            e.start()
            try:
                status = e.state()["strips"][0]["status"]
            finally:
                e.stop()
        self.assertTrue(status.startswith("erro"))
        self.assertIn("WASAPI", status)

    def test_stale_wdmks_text_is_not_blamed_on_a_wasapi_device(self):
        stale = Exception("Error starting stream: Unanticipated host error [PaErrorCode -9999]: "
                          "'WdmSyncIoctl: DeviceIoControl GLE = 0x492' [Windows WDM-KS error 0]")
        m = devices.friendly_error(stale, False, "Windows WASAPI")
        self.assertIn("exclusivo", m)
        self.assertNotIn("use a versão [Windows WASAPI]", m)
        self.assertIn("WASAPI", devices.friendly_error(stale, False, "Windows WDM-KS"))   # aqui a dica antiga vale

    def test_friendly_errors(self):
        self.assertIn("ocupado", devices.friendly_error(Exception("Device unavailable [PaErrorCode -9985]")))
        self.assertIn("taxa", devices.friendly_error(Exception("Invalid sample rate [PaErrorCode -9997]")))
        self.assertEqual(devices.friendly_error(Exception("algo novo")), "algo novo")


class OptionsTests(Base):
    def test_exclusive_mode_requested_and_reported(self):
        e = mk(exclusive=True)
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]")
        e.start()
        try:
            self.assertEqual(Rec.opened[0].kw["extra_settings"], ("excl",))
            self.assertIn("exclusivo", e.state()["strips"][0]["status"])
        finally:
            e.stop()

    def test_set_options_changes_block_and_restarts(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]", eq=[3, 0, 0])
        e.start()
        try:
            e.set_options(block=128)
            self.assertEqual(e.block, 128)
            self.assertTrue(e.running)
            self.assertEqual(Rec.opened[-1].kw["blocksize"], 128)
            self.assertEqual(e.strip("HW1").eq, [3, 0, 0])
            with self.assertRaises(ValueError):
                e.set_options(block=100)
            self.assertLess(e.buffer_stats()["latency_ms"], 15)
        finally:
            e.stop()

    def test_options_roundtrip_in_config(self):
        e = mk(exclusive=True)
        e.set_options(block=128)
        e2 = mk()
        e2.load_config(e.to_config())
        self.assertEqual((e2.block, e2.exclusive), (128, True))


class ExclusiveFallbackTests(Base):
    fail_exclusive = True

    def test_falls_back_to_shared_when_device_is_busy(self):
        e = mk(exclusive=True)
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]")
        e.start()
        try:
            self.assertEqual(e.state()["strips"][0]["status"], "ok")
            self.assertEqual(Rec.opened[-1].kw["extra_settings"], ("shared",))
        finally:
            e.stop()


class OutputBufferAndXrunTests(Base):
    def test_bus_buffer_is_passed_to_the_stream_and_reopens_on_change(self):
        e = mk()
        e.set_bus("A1", device="Fone USB [Windows WASAPI]")
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]", routes=["A1"])
        e.start()
        try:
            out = [r for r in Rec.opened if r.kind == "out"]
            self.assertTrue(out)
            self.assertEqual(out[-1].kw["latency"], "low")          # Auto: igual a antes
            n = len(Rec.opened)
            e.set_bus("A1", buf_ms=20)
            reopened = [r for r in Rec.opened[n:] if r.kind == "out"]
            self.assertTrue(reopened)                               # mudar o buffer reabre só essa saída
            self.assertAlmostEqual(reopened[-1].kw["latency"], 0.02)
            with self.assertRaises(ValueError):
                e.set_bus("A1", buf_ms=-1)
        finally:
            e.stop()

    def test_underflow_flag_from_the_device_is_counted_and_shown(self):
        e = mk()
        e.set_bus("A1", device="Fone USB [Windows WASAPI]")
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]", routes=["A1"])
        e.start()
        try:
            out = [r for r in Rec.opened if r.kind == "out"][-1]
            flags = mock.Mock(input_overflow=False, output_underflow=True)
            data = np.zeros((BLK, 2), dtype=np.float32)
            out.cb(data, BLK, None, flags)          # no 1º segundo depois de abrir: ruído de partida, não conta
            self.assertEqual(e._brt["A1"].xruns, 0)
            e._brt["A1"].opened_at -= 5.0           # "passaram-se" 5 s
            out.cb(data, BLK, None, flags)
            out.cb(data, BLK, None, flags)
            out.cb(data, BLK, None, None)
            self.assertEqual(e._brt["A1"].xruns, 2)
            self.assertIn("falhas da placa: 2", e.state()["buses"][0]["status"])
            self.assertEqual(e.state()["stats"]["xruns"], 2)
        finally:
            e.stop()


if __name__ == "__main__":
    unittest.main()


class DiagnosticsTests(Base):
    def test_status_warns_when_device_delivers_nothing_or_only_silence(self):
        import time as _t
        e = mk()
        e.set_strip("HW1", device="Mic mono [Windows WASAPI]")
        e.set_bus("A1", device="Fone USB [Windows WASAPI]")
        e.start()
        try:
            self.assertEqual(e.state()["strips"][0]["status"], "ok")           # recém aberto: ainda sem veredito
            e._srt["HW1"].opened_at -= 10
            e._brt["A1"].opened_at -= 10
            st = e.state()
            self.assertIn("não está entregando áudio", st["strips"][0]["status"])
            self.assertIn("não está pedindo áudio", st["buses"][0]["status"])
            r = next(r for r in Rec.opened if r.kind == "in")
            for _ in range(3):
                r.cb(np.zeros((BLK, 1), np.float32), BLK, None, None)          # chamadas, mas silêncio absoluto
            self.assertIn("sem sinal", e.state()["strips"][0]["status"])
            self.assertIn("Privacidade", e.state()["strips"][0]["status"])
            for _ in range(3):
                r.cb(np.full((BLK, 1), 0.01, np.float32), BLK, None, None)     # agora chega som
            self.assertEqual(e.state()["strips"][0]["status"], "ok")
            self.assertEqual(e.io_stats()["strips"]["HW1"]["calls"], 6)
        finally:
            e.stop()

    def test_diagnose_explains_missing_asio(self):
        sd = devices.sd
        sd.get_portaudio_version = lambda: (1, "PortAudio V19")
        sd.__version__ = "0.5.0"
        with mock.patch.object(devices.sys, "platform", "win32"):
            d = devices.diagnose()
            self.assertEqual([p["code"] for p in d["problems"]], [])  # FakeSD já tem ASIO
            with mock.patch.object(sd, "query_hostapis", lambda: [{"name": "Windows WASAPI"}]), \
                    mock.patch.object(sd, "query_devices", lambda: [{"name": "Mic", "hostapi": 0, "max_input_channels": 2, "max_output_channels": 0}]):
                d = devices.diagnose()
                self.assertIn("0.5.0", d["problems"][0]["msg"])           # versão sem ASIO
                self.assertIn("pip install", d["problems"][0]["msg"])
                sd.__version__ = "0.5.4"
                d = devices.diagnose()
                self.assertIn("ASIO4ALL", d["problems"][0]["msg"])        # versão ok: driver não visível
                self.assertIn("bits", d["problems"][0]["msg"])
        self.assertEqual(len(d["devices"]), 1)


class AsioRateTests(Base):
    def test_error_shown_is_from_first_attempt(self):
        class Fs(FakeSD):
            def _check(self, kw):
                self.n = getattr(self, "n", 0) + 1
                raise RuntimeError("primeiro erro real" if self.n == 1 else "Failed to load ASIO driver")
        with mock.patch.object(devices, "sd", Fs()), mock.patch.object(devices.time, "sleep"):
            e = mk()
            e.set_strip("HW1", device="Interface 8x8 [ASIO]", ch_l=2, ch_r=2)
            e.start()
            try:
                self.assertIn("primeiro erro real", e.statuses()["strips"]["HW1"])
            finally:
                e.stop()

    def test_auto_rate_follows_asio_driver(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [ASIO]", ch_l=2, ch_r=2, routes=["A1"])
        e.start()
        try:
            self.assertEqual(e.sample_rate, 44100)
            self.assertEqual(Rec.opened[-1].kw["samplerate"], 44100)
        finally:
            e.stop()

    def test_fixed_rate_and_roundtrip(self):
        e = mk()
        e.set_options(rate=48000)
        e.set_strip("HW1", device="Interface 8x8 [ASIO]", ch_l=2, ch_r=2)
        e.start()
        try:
            self.assertEqual(e.sample_rate, 48000)
            self.assertEqual(e.state()["rate_mode"], 48000)
            with self.assertRaises(ValueError):
                e.set_options(rate=12345)
        finally:
            e.stop()
        e2 = mk()
        e2.load_config(e.to_config())
        self.assertEqual((e2.rate_mode, e2.sample_rate), (48000, 48000))

    def test_non_asio_stays_at_48k(self):
        e = mk()
        e.set_strip("HW1", device="Interface 8x8 [Windows WASAPI]", routes=["A1"])
        e.start()
        try:
            self.assertEqual(e.sample_rate, 48000)
        finally:
            e.stop()

    def test_asio_retries_buffer_settings(self):
        with mock.patch.object(devices, "sd", FakeSD(asio_fail_until=2)):
            e = mk()
            e.set_strip("HW1", device="Interface 8x8 [ASIO]", ch_l=2, ch_r=2)
            e.start()
            try:
                self.assertTrue(e.statuses()["strips"]["HW1"].startswith("ok"))
                asio = [r for r in Rec.opened if isinstance(r.kw.get("extra_settings"), tuple) and r.kw["extra_settings"][0] == "asio"]
                self.assertEqual(asio[-1].kw["blocksize"], 512)
            finally:
                e.stop()

    def test_asio_failure_explains_single_client(self):
        with mock.patch.object(devices, "sd", FakeSD(asio_fail_until=99)):
            e = mk()
            e.set_strip("HW1", device="Interface 8x8 [ASIO]", ch_l=2, ch_r=2)
            e.start()
            try:
                st = e.statuses()["strips"]["HW1"]
                self.assertIn("Voicemeeter", st)
            finally:
                e.stop()

    def test_one_sided_mic_is_mirrored_when_channels_are_default(self):
        e = mk()
        e.set_strip("HW1", device="Mic mono [Windows WASAPI]", routes=["A1"])
        e.set_strip("HW2", device="Interface 8x8 [Windows WASAPI]", routes=["A1"])
        e.start()
        try:
            cb = [r for r in Rec.opened if r.kind == "in" and r.kw["channels"] == 2][0].cb
            data = np.zeros((BLK, 2), np.float32)
            data[:, 1] = 0.3  # só o canal 2 tem sinal
            feed(cb, data)
            l, r = lv(e, "HW2")
            self.assertAlmostEqual(l, r, delta=0.5)
            self.assertGreater(l, -20)
        finally:
            e.stop()

    def test_list_devices_reports_rate(self):
        ins = devices.list_devices()["inputs"]
        self.assertEqual([d["rate"] for d in ins if d["hostapi"] == "ASIO"], [44100])


class AsioLoadErrorTests(unittest.TestCase):
    def test_failed_to_load_explains_bitness_not_busy_driver(self):
        msg = devices.friendly_error(RuntimeError("Unanticipated host error [PaErrorCode -9999]: 'Failed to load ASIO driver'"), True)
        self.assertIn("bits", msg)  # menciona bitness e driver já aberto
        self.assertNotIn("Voicemeeter", msg)


class AsioStuckDriverTests(unittest.TestCase):
    def test_failed_asio_open_recovers_after_portaudio_reset(self):
        class Sticky(FakeSD):
            stuck = False
            resets = 0

            def _check(self, kw):
                es = kw.get("extra_settings")
                if isinstance(es, tuple) and es[:1] == ("asio",):
                    if self.stuck:
                        raise RuntimeError("Failed to load ASIO driver")
                    if kw["channels"] == 1 and es[1] == (5,):   # configuração inválida que deixa o driver preso
                        self.stuck = True
                        raise RuntimeError("Unanticipated host error")

            def _terminate(self):
                self.stuck = False
                self.resets += 1

            def _initialize(self):
                pass

        fake = Sticky()
        with mock.patch.object(devices, "sd", fake), mock.patch.object(devices.time, "sleep"):
            e = mk()
            e.set_strip("HW1", device="Interface 8x8 [ASIO]", ch_l=6, ch_r=6)
            e.start()
            self.assertTrue(e.statuses()["strips"]["HW1"].startswith("erro"))
            e.set_strip("HW1", ch_l=2, ch_r=2)          # volta a uma configuração que funciona
            self.assertTrue(e.statuses()["strips"]["HW1"].startswith("ok"))
            self.assertGreaterEqual(fake.resets, 1)
            e.stop()


class NoDeviceOutputTests(Base):
    def test_output_without_device_is_live_but_opens_nothing(self):
        import time
        e = mk()
        e.set_strip("HW1", device="Mic mono [Windows WASAPI]", routes=["A1"])
        e.start()
        try:
            self.assertEqual([r for r in Rec.opened if r.kind == "out"], [])      # nada vai para o Windows
            self.assertTrue(e.statuses()["buses"]["A1"].startswith("ok"))
            cb = [r for r in Rec.opened if r.kind == "in"][0].cb
            data = np.full((BLK, 1), 0.2, np.float32)
            t0 = time.time()
            lvl = -60.0
            while time.time() - t0 < 3 and lvl < -30:
                cb(data, BLK, None, None)
                time.sleep(0.01)
                lvl = max(lin_to_db(v) for v in e._brt["A1"].meter.level)
            self.assertGreater(lvl, -30)                                           # o áudio chegou na saída A1
            self.assertEqual(e.statuses()["buses"]["A2"][:2], "ok")                # sem rota: ok, só parada
        finally:
            e.stop()
        self.assertIsNone(e._ghost_thread)

    def test_explicit_windows_default_still_available(self):
        e = mk()
        e.set_bus("A2", device=devices.DEFAULT_KEY)
        e.set_strip("HW1", device=devices.DEFAULT_KEY, routes=["A2"])
        e.start()
        try:
            self.assertEqual(e.bus("A2").device, devices.DEFAULT_KEY)
            self.assertTrue(e.statuses()["buses"]["A2"].startswith("ok"))
            self.assertTrue(e.statuses()["strips"]["HW1"].startswith("ok"))
        finally:
            e.stop()


class NoDeviceOutputFromVbanTests(Base):
    def test_vban_input_feeds_meter_of_output_without_device(self):
        import time
        from fbtmeeter.vban import encode_packet
        import socket
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tmp.bind(("127.0.0.1", 0))
        port = tmp.getsockname()[1]
        tmp.close()
        e = Engine(sample_rate=48000, block=BLK, net_options={"vban_port": port, "enable_discovery": False})
        e.set_strip("V1", source="vban", vban_name="Remoto", routes=["A1"])
        e.start()
        try:
            t = np.arange(256)
            blk = np.stack([0.4 * np.sin(2 * np.pi * 440 * t / 48000)] * 2, 1).astype(np.float32)
            lvl, c, t0 = -60.0, 0, time.time()
            while time.time() - t0 < 4 and lvl < -30:
                sock.sendto(encode_packet("Remoto", 48000, c, blk), ("127.0.0.1", port))
                c += 1
                time.sleep(256 / 48000)
                lvl = max(lin_to_db(v) for v in e._brt["A1"].meter.level)
            self.assertGreater(lvl, -30)
        finally:
            sock.close()
            e.stop()
