import math
import unittest

import numpy as np

from fbtmeeter.dsp import ThreeBandEQ, apply_balance, db_to_lin, lin_to_db, ramp_gain, to_mono
from fbtmeeter.engine import Engine
from fbtmeeter.model import Bus, Strip, default_buses, default_strips
from fbtmeeter.ring import FrameRing

FS, BLK = 48000, 256


def sine(f, n=FS, amp=0.5):
    return np.repeat((amp * np.sin(2 * math.pi * f * np.arange(n) / FS)).astype(np.float32)[:, None], 2, axis=1)


def rms(x):
    return float(np.sqrt(np.mean(np.square(x))))


def mk():
    return Engine(sample_rate=FS, block=BLK, net_options={"enable_discovery": False})


class RingTests(unittest.TestCase):
    def _sim(self, drift_ppm=0, jitter=0, seconds=40, B=256, fs=48000, seed=1):
        rng = np.random.default_rng(seed)
        ring = FrameRing(B * 32)
        rd = ring.reader(block=B, decay_frames=fs * 5)
        dw, dr = B / fs * (1 - drift_ppm * 1e-6), B / fs
        t = t_w = t_r = last = 0.0
        n_w, pend, outs = 0, [], []
        while t < seconds:
            if t >= t_w:
                x = np.sin(2 * math.pi * 440 * (np.arange(B) + n_w * B) / fs).astype(np.float32)
                n_w += 1
                d = t + (rng.uniform(0, jitter * B / fs) if jitter else 0.0)
                last = max(last, d)
                pend.append((last, np.stack([x, x], 1)))
                t_w += dw
            while pend and pend[0][0] <= t:
                ring.write(pend.pop(0)[1])
            if t >= t_r:
                outs.append(rd.read(B))
                t_r += dr
            t += 0.0005
        return rd, np.abs(np.diff(np.concatenate(outs)[:, 0]))[fs * 10:]

    def test_continuous_when_clocks_match(self):
        ring = FrameRing(1024)
        r = ring.reader(block=64)
        seq = np.arange(64 * 40, dtype=np.float32)
        got = []
        for i in range(0, len(seq), 64):
            ring.write(np.stack([seq[i:i + 64]] * 2, axis=1))
            got.append(r.read(64)[:, 0])
        tail = np.concatenate(got)[64 * 6:]
        np.testing.assert_allclose(np.diff(tail), 1.0, atol=1e-3)
        self.assertEqual(r.underruns, 0)

    def test_underrun_fades_and_waits_to_refill(self):
        ring = FrameRing(1024)
        r = ring.reader(block=64)
        self.assertEqual(float(np.abs(r.read(64)).sum()), 0.0)
        ring.write(np.ones((64 * 4, 2), np.float32))
        r.read(64)
        self.assertTrue(r.primed)
        for _ in range(8):
            r.read(64)
        self.assertEqual(r.underruns, 1)
        self.assertFalse(r.primed)
        ring.write(np.ones((64, 2), np.float32))
        self.assertEqual(float(np.abs(r.read(64)).sum()), 0.0)  # pouco dado: espera encher

    def test_burst_realigns_to_target(self):
        ring = FrameRing(64 * 32)
        r = ring.reader(block=64)
        ring.write(np.ones((64 * 4, 2), np.float32))
        r.read(64)
        ring.write(np.ones((64 * 20, 2), np.float32))
        r.read(64)
        self.assertEqual(r.drops, 1)

    def test_two_readers_are_independent(self):
        ring = FrameRing(1024)
        a, b = ring.reader(block=16), ring.reader(block=16)
        ring.write(np.ones((200, 2), np.float32))
        self.assertGreater(float(a.read(16).sum()), 0.0)
        self.assertGreater(float(b.read(16).sum()), 0.0)
        self.assertEqual(a.fill, b.fill)

    def test_clock_drift_is_absorbed_without_clicks(self):
        for ppm in (+300, -300):
            rd, jumps = self._sim(drift_ppm=ppm)
            self.assertLessEqual(float(jumps.max()), 0.06, f"clique com deriva {ppm} ppm")
            self.assertLessEqual(rd.underruns, 4)

    def test_jitter_adapts_target_and_stays_clean(self):
        rd, jumps = self._sim(jitter=5)
        self.assertLessEqual(float(jumps.max()), 0.06)
        self.assertGreater(rd.target, rd.min_target)
        self.assertLessEqual(rd.underruns, 12)


class DspTests(unittest.TestCase):
    def test_db_conversion(self):
        self.assertAlmostEqual(db_to_lin(0), 1.0)
        self.assertAlmostEqual(db_to_lin(-6.0206), 0.5, places=3)
        self.assertEqual(db_to_lin(-60), 0.0)
        self.assertAlmostEqual(lin_to_db(0.5), -6.02, places=1)

    def test_eq_boost_at_center_and_not_far(self):
        eq = ThreeBandEQ(FS)
        eq.set_gains(0, 12, 0)
        x = sine(1000)
        g = 20 * math.log10(rms(eq.process(x)[BLK * 10:]) / rms(x[BLK * 10:]))
        self.assertAlmostEqual(g, 12.0, delta=0.5)
        eq2 = ThreeBandEQ(FS)
        eq2.set_gains(0, 12, 0)
        y = eq2.process(sine(100))[BLK * 10:]
        self.assertLess(abs(20 * math.log10(rms(y) / rms(sine(100)[BLK * 10:]))), 3.5)

    def test_eq_bypass_is_identity(self):
        eq = ThreeBandEQ(FS)
        x = sine(440, n=BLK)
        np.testing.assert_array_equal(eq.process(x), x)

    def test_balance_and_mono(self):
        x = np.ones((8, 2), np.float32)
        y = apply_balance(x, -1.0)
        self.assertEqual((float(y[0, 0]), float(y[0, 1])), (1.0, 0.0))
        m = to_mono(np.stack([np.ones(4), -np.ones(4)], 1).astype(np.float32))
        self.assertEqual(float(np.abs(m).max()), 0.0)

    def test_ramp_has_no_step(self):
        y = ramp_gain(np.ones((100, 2), np.float32), 0.0, 1.0)
        self.assertLess(float(np.abs(np.diff(y[:, 0])).max()), 0.02)


class ModelTests(unittest.TestCase):
    def test_default_counts(self):
        self.assertEqual(len(default_strips()), 10)   # 7 físicas + 3 virtuais
        ids = [b.id for b in default_buses()]
        self.assertEqual(ids[:7], [f"A{i}" for i in range(1, 8)])
        self.assertEqual(ids[7:], [f"B{i}" for i in range(1, 6)])

    def test_validation(self):
        s = Strip("a", "a", "hw")
        s.update(gain_db=99, pan=5, eq=[20, -20, 0])
        self.assertEqual((s.gain_db, s.pan, s.eq), (12.0, 1.0, [12.0, -12.0, 0.0]))
        for bad in (dict(ch_l=65), dict(noise=4), dict(ch_l=1.5), dict(eq=[1]), dict(source="x"),
                    dict(vban_name="x" * 17), dict(nope=1)):
            with self.assertRaises((ValueError, KeyError)):
                s.update(**bad)
        b = Bus("A1", "A1", "hw")
        with self.assertRaises(ValueError):
            b.update(vban_port=70000)
        with self.assertRaises(ValueError):
            b.update(vban_host="a b;rm")


class EngineTests(unittest.TestCase):
    def test_routing_sums_into_bus_and_isolates_others(self):
        e = mk()
        e.set_strip("HW1", routes=["A1"])
        e.set_strip("HW2", routes=["A1", "B1"])
        for _ in range(12):
            e.process_strip("HW1", sine(440, BLK, 0.2))
            e.process_strip("HW2", sine(440, BLK, 0.2))
            a = e.render_bus("A1", BLK)
            b = e.render_bus("B1", BLK)
        self.assertGreater(rms(a), rms(b) * 1.8)

    def test_mute_solo_and_clipping_flag(self):
        e = mk()
        e.set_strip("HW1", routes=["A1"], gain_db=12)
        e.set_strip("HW2", routes=["A1"], solo=True)
        for _ in range(12):
            e.process_strip("HW1", sine(440, BLK, 0.9))
            e.process_strip("HW2", sine(440, BLK, 0.9))
            out = e.render_bus("A1", BLK)
        self.assertLessEqual(float(np.abs(out).max()), 1.0)
        self.assertTrue(e.meters()["muted"]["HW1"])  # sem solo: silenciado (a barra segue mostrando o sinal, opaca)

    def test_route_validation(self):
        with self.assertRaises(ValueError):
            mk().set_strip("HW1", routes=["Z9"])

    def test_config_roundtrip(self):
        e = mk()
        e.set_strip("HW6", device="X [MME]", gain_db=-6, routes=["A7", "B5"], ch_l=3, ch_r=4, noise=2)
        e.set_bus("A7", ch_l=5, ch_r=6)
        e2 = mk()
        e2.load_config(e.to_config())
        self.assertEqual(e2.strip("HW6").to_dict(), e.strip("HW6").to_dict())
        self.assertEqual(e2.bus("A7").ch_r, 6)
        with self.assertRaises(ValueError):
            e2.load_config({"version": 99})


if __name__ == "__main__":
    unittest.main()
