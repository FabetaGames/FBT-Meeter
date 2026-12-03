import math
import os
import socket
import time
import unittest
from unittest import mock

import numpy as np

from fbtmeeter.engine import Engine
from fbtmeeter.vban import (Discovery, LinearResampler, VbanReceiver, decode_packet, encode_packet, to_stereo)

FS, BLK = 48000, 256


def setUpModule():
    # estes testes puxam o áudio das saídas à mão (papel da placa de som): sem o relógio das saídas "sem dispositivo"
    global _env
    _env = mock.patch.dict(os.environ, {"FBT_NO_GHOST": "1"})
    _env.start()


def tearDownModule():
    _env.stop()


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def rms(x):
    return float(np.sqrt(np.mean(np.square(x))))


def tone(n, f=440.0, amp=0.4, start=0):
    v = (amp * np.sin(2 * math.pi * f * (np.arange(n) + start) / FS)).astype(np.float32)
    return np.stack([v, v], 1)


class ProtocolTests(unittest.TestCase):
    def test_roundtrip(self):
        x = tone(256)
        pkt = encode_packet("Stream1", 48000, 7, x)
        self.assertEqual(pkt[:4], b"VBAN")
        self.assertEqual(len(pkt), 28 + 256 * 2 * 2)
        name, sr, counter, y = decode_packet(pkt)
        self.assertEqual((name, sr, counter), ("Stream1", 48000, 7))
        np.testing.assert_allclose(y, x, atol=2 / 32768)

    def test_header_layout_matches_spec(self):
        pkt = encode_packet("A", 44100, 1, tone(10))
        self.assertEqual(pkt[4], 16)       # índice 44100 na tabela, sub-protocolo 0
        self.assertEqual(pkt[5], 9)        # amostras - 1
        self.assertEqual(pkt[6], 1)        # canais - 1
        self.assertEqual(pkt[7], 1)        # int16, PCM
        self.assertEqual(pkt[8:24], b"A" + b"\0" * 15)

    def test_other_formats(self):
        import struct
        base = b"VBAN" + bytes([3, 1, 0, 0]) + b"S".ljust(16, b"\0") + struct.pack("<I", 0)
        _, _, _, u8 = decode_packet(base + bytes([128, 255]))
        self.assertAlmostEqual(float(u8[0, 0]), 0.0)
        self.assertGreater(float(u8[1, 0]), 0.99)
        base = b"VBAN" + bytes([3, 0, 0, 2]) + b"S".ljust(16, b"\0") + struct.pack("<I", 0)
        _, _, _, i24 = decode_packet(base + (0x400000).to_bytes(3, "little"))
        self.assertAlmostEqual(float(i24[0, 0]), 0.5)
        _, _, _, neg = decode_packet(base + (0xC00000).to_bytes(3, "little"))
        self.assertAlmostEqual(float(neg[0, 0]), -0.5)
        base = b"VBAN" + bytes([3, 0, 1, 4]) + b"S".ljust(16, b"\0") + struct.pack("<I", 0)
        _, _, _, f = decode_packet(base + struct.pack("<2f", 0.25, -0.25))
        self.assertEqual(f.shape, (1, 2))

    def test_rejects_garbage(self):
        for bad in (b"", b"VBAN", b"XXXX" + b"\0" * 40, b"VBAN" + bytes([0x20, 0, 0, 1]) + b"\0" * 30,
                    b"VBAN" + bytes([3, 255, 1, 1]) + b"\0" * 24 + b"\0" * 10):
            self.assertIsNone(decode_packet(bad))
        with self.assertRaises(ValueError):
            encode_packet("x" * 17, 48000, 0, tone(10))
        with self.assertRaises(ValueError):
            encode_packet("a", 12345, 0, tone(10))

    def test_to_stereo(self):
        self.assertEqual(to_stereo(np.ones((4, 1), np.float32)).shape, (4, 2))
        self.assertEqual(to_stereo(np.ones((4, 6), np.float32)).shape, (4, 2))


class ResamplerTests(unittest.TestCase):
    def test_44100_to_48000_keeps_pitch_and_continuity(self):
        rs = LinearResampler(44100, 48000)
        t = np.arange(44100 * 2)
        src = (0.5 * np.sin(2 * math.pi * 1000 * t / 44100)).astype(np.float32)
        x = np.stack([src, src], 1)
        out = np.concatenate([rs.process(x[i:i + 256]) for i in range(0, len(x), 256)])
        self.assertAlmostEqual(len(out) / (len(x) * 48000 / 44100), 1.0, delta=0.001)
        y = out[:, 0]
        zc = np.where(np.diff(np.signbit(y)))[0]
        f = (len(zc) / 2) / (len(y) / 48000)
        self.assertAlmostEqual(f, 1000, delta=15)
        self.assertLess(float(np.abs(np.diff(y)).max()), 0.2)  # sem saltos entre blocos


class LossConcealmentTests(unittest.TestCase):
    def _rx(self):
        return VbanReceiver(None, 0)

    def test_gap_is_filled_to_keep_timeline(self):
        rx = self._rx()
        x = np.ones((256, 2), np.float32)
        self.assertEqual(len(rx._track("s", 10, x)), 256)
        out = rx._track("s", 13, x)
        self.assertEqual(len(out), 256 * 3)
        self.assertEqual(rx.stats["s"]["lost"], 2)
        self.assertAlmostEqual(float(out[0, 0]), 1.0, places=3)
        self.assertLess(float(abs(out[255 * 2, 0])), 0.01)

    def test_late_and_duplicate_packets_are_dropped(self):
        rx = self._rx()
        x = np.ones((64, 2), np.float32)
        for c in (5, 6, 7):
            rx._track("s", c, x)
        self.assertIsNone(rx._track("s", 6, x))
        self.assertIsNone(rx._track("s", 7, x))
        self.assertEqual(rx.stats["s"]["late"], 2)
        self.assertEqual(len(rx._track("s", 8, x)), 64)

    def test_counter_wraparound(self):
        rx = self._rx()
        x = np.ones((64, 2), np.float32)
        rx._track("s", 0xFFFFFFFF, x)
        self.assertEqual(len(rx._track("s", 0, x)), 64)
        self.assertEqual(rx.stats["s"]["lost"], 0)

    def test_restart_resyncs(self):
        rx = self._rx()
        x = np.ones((64, 2), np.float32)
        rx._track("s", 1000, x)
        self.assertEqual(len(rx._track("s", 5, x)), 64)   # remetente reiniciou
        self.assertEqual(len(rx._track("s", 6, x)), 64)   # e a sequência nova é aceita


class DiscoveryTests(unittest.TestCase):
    def test_listener_learns_stream_owner_by_name(self):
        port = free_udp_port()
        listener = Discovery(port=port, broadcast="127.0.0.1", interval=0.1)
        talker = Discovery(port=0, broadcast="127.0.0.1", interval=0.1, dest_port=port)
        self.assertIsNone(listener.start())
        self.assertIsNone(talker.start())
        talker.host = "PC-DA-SALA"
        talker.set_streams(["Mic", "Jogo"])
        try:
            t0 = time.time()
            while listener.lookup("Jogo") is None and time.time() - t0 < 3:
                time.sleep(0.05)
            self.assertEqual(listener.lookup("Jogo"), "127.0.0.1")
            self.assertIsNone(listener.lookup("Outro"))
            self.assertEqual(listener.peers()[0]["host"], "PC-DA-SALA")
        finally:
            listener.stop()
            talker.stop()

    def test_ignores_foreign_and_malformed_packets(self):
        port = free_udp_port()
        d = Discovery(port=port, broadcast="127.0.0.1", interval=5)
        d.start()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for junk in (b"\xff\xfe", b"{}", b'{"app":"outro","streams":["x"]}', b'{"app":"fbtmeeter","streams":"x"}'):
                s.sendto(junk, ("127.0.0.1", port))
            time.sleep(0.4)
            self.assertEqual(d.peers(), [])
        finally:
            s.close()
            d.stop()


class PortConflictTests(unittest.TestCase):
    def test_receiver_falls_back_when_port_is_taken_and_announces_it(self):
        eng = Engine(sample_rate=48000, block=256, net_options={"enable_discovery": False})
        blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        blocker.bind(("0.0.0.0", 0))
        taken = blocker.getsockname()[1]
        rx = VbanReceiver(eng, taken)
        try:
            self.assertIsNone(rx.start())                      # não dá mais erro
            self.assertNotEqual(rx.port, taken)
            self.assertIn("ocupada", rx.note)
        finally:
            rx.stop()
            blocker.close()

    def test_discovery_carries_receiver_port_and_sender_uses_it(self):
        port = free_udp_port()
        listener = Discovery(port=port, broadcast="127.0.0.1", interval=0.1)
        talker = Discovery(port=0, broadcast="127.0.0.1", interval=0.1, dest_port=port)
        listener.start()
        talker.start()
        talker.set_streams(["Mic"], rx_port=6990)
        try:
            t0 = time.time()
            while listener.lookup_peer("Mic") is None and time.time() - t0 < 3:
                time.sleep(0.05)
            self.assertEqual(listener.lookup_peer("Mic")["port"], 6990)
        finally:
            listener.stop()
            talker.stop()

    def test_old_peers_without_port_still_work(self):
        port = free_udp_port()
        d = Discovery(port=port, broadcast="127.0.0.1", interval=5)
        d.start()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendto(b'{"app":"fbtmeeter","host":"x","streams":["A"]}', ("127.0.0.1", port))
            t0 = time.time()
            while d.lookup_peer("A") is None and time.time() - t0 < 3:
                time.sleep(0.05)
            self.assertIsNone(d.lookup_peer("A")["port"])
        finally:
            s.close()
            d.stop()


class StreamListTests(unittest.TestCase):
    def mk(self, port, dport):
        # broadcast de loopback: entrega a TODOS os sockets que dividem a porta (dois motores no mesmo teste)
        return Engine(sample_rate=FS, block=BLK, net_options={"vban_port": port, "discovery_port": dport,
                                                              "broadcast": "127.255.255.255"})

    def test_auto_name_is_valid_and_editable(self):
        from fbtmeeter.model import auto_stream_name, valid_stream_name
        for bid in ("A1", "B5"):
            n = auto_stream_name(bid)
            self.assertTrue(valid_stream_name(n), n)
            self.assertTrue(n.endswith("-" + bid))
        e = Engine(sample_rate=FS, block=BLK, net_options={"enable_discovery": False})
        e.set_bus("B1", target="vban")
        auto = e.bus("B1").vban_name
        self.assertTrue(auto.endswith("-B1"))
        e.set_bus("B1", vban_name="MeuNome")
        self.assertEqual(e.bus("B1").vban_name, "MeuNome")      # editável: não é sobrescrito
        e.set_bus("B1", target="device")
        e.set_bus("B1", target="vban")
        self.assertEqual(e.bus("B1").vban_name, "MeuNome")

    def test_receiver_lists_streams_announced_by_sender_before_choosing(self):
        port, dport = free_udp_port(), free_udp_port()
        tx, rx = self.mk(port, dport), self.mk(port, dport)
        tx.set_strip("HW1", routes=["B1"])
        tx.set_bus("B1", target="vban", vban_port=port)             # nome automático
        name = tx.bus("B1").vban_name
        rx.set_strip("V1", source="vban", routes=["A1"])            # sem nome ainda
        rx.start()
        tx.start()
        try:
            t0 = time.time()
            while not rx.net.streams() and time.time() - t0 < 4:
                time.sleep(0.1)
            lst = rx.net.streams()
            self.assertEqual([x["name"] for x in lst], [name])
            self.assertEqual(lst[0]["state"], "anunciado")
            self.assertEqual(rx.state()["strips"][7]["status"], "escolha o stream na lista")
            rx.set_strip("V1", vban_name=name)                      # escolhe da lista: o remetente acha o receptor
            t0 = time.time()
            while time.time() - t0 < 5 and tx.net.senders["B1"].status.startswith("procurando"):
                time.sleep(0.1)
            self.assertTrue(tx.net.senders["B1"].status.startswith("ok → "))   # achou o receptor pelo nome escolhido
        finally:
            tx.stop()
            rx.stop()

    def test_incoming_packets_are_listed_even_without_discovery(self):
        port = free_udp_port()
        rx = Engine(sample_rate=FS, block=BLK, net_options={"vban_port": port, "enable_discovery": False})
        rx.set_strip("V1", source="vban", routes=["A1"])
        rx.start()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            pkt = encode_packet("Externo", FS, 0, np.zeros((256, 2), np.float32))
            for _ in range(3):
                s.sendto(pkt, ("127.0.0.1", rx.net.rx.port))
                time.sleep(0.05)
            t0 = time.time()
            while not rx.net.streams() and time.time() - t0 < 2:
                time.sleep(0.05)
            self.assertEqual([(x["name"], x["state"]) for x in rx.net.streams()], [("Externo", "recebendo")])
        finally:
            s.close()
            rx.stop()


class ListenModeTests(unittest.TestCase):
    def test_receiver_lists_streams_without_any_vban_strip_and_without_audio_running(self):
        port = free_udp_port()
        eng = Engine(sample_rate=FS, block=BLK, net_options={"vban_port": port, "enable_discovery": False})
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.assertIsNone(eng.net.rx)
            eng.net.listen(0.6)                       # nenhuma entrada em modo VBAN, áudio desligado
            self.assertIsNotNone(eng.net.rx)
            pkt = encode_packet("MIC-PC2", FS, 0, np.zeros((256, 2), np.float32))
            for _ in range(3):
                s.sendto(pkt, ("127.0.0.1", eng.net.rx.port))
                time.sleep(0.05)
            t0 = time.time()
            while not eng.net.streams() and time.time() - t0 < 2:
                time.sleep(0.05)
            self.assertEqual([x["name"] for x in eng.net.streams()], ["MIC-PC2"])
            t0 = time.time()
            while eng.net.rx is not None and time.time() - t0 < 3:   # sem renovar, desliga sozinho
                time.sleep(0.1)
            self.assertIsNone(eng.net.rx)
        finally:
            s.close()
            eng.stop()

    def test_reset_config_restores_factory_defaults(self):
        eng = Engine(sample_rate=FS, block=BLK, net_options={"enable_discovery": False})
        eng.set_strip("HW1", gain_db=5.0, source="both", label="Meu mic")
        eng.set_bus("A1", device="x", gain_db=-3.0)
        eng.reset_config()
        self.assertEqual(eng.strip("HW1").gain_db, 0.0)
        self.assertEqual(eng.strip("HW1").source, "device")
        self.assertEqual(eng.strip("HW1").label, "Hardware 1")
        self.assertIsNone(eng.bus("A1").device)
        self.assertFalse(eng.running)


class DeviceAndVbanTests(unittest.TestCase):
    def test_bus_with_both_targets_feeds_card_and_network_with_full_audio(self):
        port = free_udp_port()
        eng = Engine(sample_rate=FS, block=BLK, net_options={"vban_port": port, "enable_discovery": False})
        eng.set_strip("HW1", routes=["B1"])
        eng.set_bus("B1", target="both", vban_name="Dupla", vban_host="127.0.0.1", vban_port=port)
        rxsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rxsock.bind(("127.0.0.1", port))
        rxsock.settimeout(2)
        eng.start()
        try:
            got_net = 0
            got_dev = 0.0
            t0 = time.time()
            while time.time() - t0 < 1.5:
                eng.process_strip("HW1", tone(BLK))
                dev = eng.render_bus("B1", BLK)        # o que a placa de som leria
                got_dev = max(got_dev, float(np.abs(dev).max()))
                time.sleep(BLK / FS * 0.5)
            rxsock.settimeout(0.05)
            t1 = time.time()
            try:
                while time.time() - t1 < 0.5:
                    pkt, _ = rxsock.recvfrom(2048)
                    if decode_packet(pkt):
                        got_net += 1
            except socket.timeout:
                pass
            self.assertGreater(got_dev, 0.2)
            self.assertGreater(got_net, 10)             # a rede também recebeu pacotes
            st = eng.state()["buses"][7]["status"]
            self.assertIn("VBAN ok → 127.0.0.1:", st)   # IP e porta aparecem no status
            with self.assertRaises(ValueError):
                eng.set_bus("B1", target="nada")
        finally:
            eng.stop()
            rxsock.close()

    def test_info_reports_ip_and_ports(self):
        port = free_udp_port()
        eng = Engine(sample_rate=FS, block=BLK, net_options={"vban_port": port, "enable_discovery": False})
        eng.set_strip("V1", source="vban", routes=["A1"])
        eng.start()
        try:
            info = eng.net.info()
            self.assertEqual(info["rx_port"], port)
            self.assertIn("host", info)
        finally:
            eng.stop()


class NetworkIntegrationTests(unittest.TestCase):
    def mk(self, vban_port):
        return Engine(sample_rate=FS, block=BLK, net_options={"vban_port": vban_port, "enable_discovery": False})

    def pump(self, tx, rx, seconds=2.5):
        """Alimenta o PC que envia e lê a saída do que recebe, em tempo real. -> RMS da parte final."""
        t0 = time.perf_counter()
        n = 0
        tail = []
        while time.perf_counter() - t0 < seconds:
            due = t0 + n * BLK / FS
            if time.perf_counter() >= due:
                tx.process_strip("HW1", tone(BLK, start=n * BLK))
                out = rx.render_bus("A1", BLK)
                if time.perf_counter() - t0 > seconds - 0.8:
                    tail.append(out)
                n += 1
            else:
                time.sleep(0.0005)
        return rms(np.concatenate(tail))

    def test_two_mixers_stream_with_explicit_host(self):
        port = free_udp_port()
        tx, rx = self.mk(port), self.mk(port)
        tx.set_strip("HW1", routes=["B1"])
        tx.set_bus("B1", target="vban", vban_name="Jogo", vban_host="127.0.0.1", vban_port=port)
        rx.set_strip("V1", source="vban", vban_name="Jogo", routes=["A1"])
        rx.start()
        tx.start()
        try:
            level = self.pump(tx, rx)
            self.assertGreater(level, 0.2)      # 0.4*0.707 ≈ 0.28
            self.assertLess(level, 0.4)
            self.assertTrue(rx.state()["strips"][7 + 0]["status"].startswith("ok · porta UDP "))
            st = rx.buffer_stats()
            self.assertLessEqual(st["underruns"], 3)
            self.assertIn("Jogo", st["vban"])
            self.assertEqual(st["vban"]["Jogo"]["late"], 0)
        finally:
            tx.stop()
            rx.stop()

    def test_sender_finds_receiver_by_stream_name_only(self):
        port, dport = free_udp_port(), free_udp_port()
        opts = lambda: {"vban_port": port, "discovery_port": dport, "broadcast": "127.0.0.1"}
        tx = Engine(sample_rate=FS, block=BLK, net_options=opts())
        rx = Engine(sample_rate=FS, block=BLK, net_options=opts())
        tx.set_strip("HW1", routes=["B1"])
        tx.set_bus("B1", target="vban", vban_name="Voz", vban_port=port)   # sem IP
        rx.set_strip("V1", source="vban", vban_name="Voz", routes=["A1"])
        rx.start()
        tx.start()
        try:
            time.sleep(0.2)
            level = self.pump(tx, rx, seconds=4.0)
            self.assertGreater(level, 0.2)
            self.assertTrue(tx.state()["buses"][7]["status"].startswith("ok → "))
            self.assertEqual(tx.net.peers()[0]["streams"], ["Voz"]) if tx.net.peers() else None
        finally:
            tx.stop()
            rx.stop()

    def test_unknown_name_reports_searching(self):
        port, dport = free_udp_port(), free_udp_port()
        tx = Engine(sample_rate=FS, block=BLK, net_options={"vban_port": port, "discovery_port": dport,
                                                          "broadcast": "127.0.0.1"})
        tx.set_bus("B1", target="vban", vban_name="Ninguem")
        tx.start()
        try:
            time.sleep(0.6)
            self.assertIn("procurando", tx.state()["buses"][7]["status"])
        finally:
            tx.stop()

    def test_port_in_use_falls_back_and_is_reported(self):
        port = free_udp_port()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("0.0.0.0", port))
        rx = self.mk(port)
        rx.set_strip("V1", source="vban", vban_name="X", routes=["A1"])
        rx.start()
        try:
            st = rx.state()["strips"][7]["status"]
            self.assertFalse(st.startswith("erro"))
            self.assertIn("ocupada", st)
        finally:
            rx.stop()
            s.close()


if __name__ == "__main__":
    unittest.main()
