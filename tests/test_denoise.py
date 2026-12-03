import math
import unittest

import numpy as np

from fbtmeeter.denoise import LATENCY, Denoiser
from fbtmeeter.engine import Engine

FS = 48000


def rms(x):
    return float(np.sqrt(np.mean(np.square(x))))


def run(d, x, level, block=256):
    return np.concatenate([d.process(x[i:i + block], level) for i in range(0, len(x), block)])


class DenoiseTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(0)
        self.t = np.arange(FS * 6) / FS
        self.noise = (rng.normal(0, 0.02, len(self.t)) + 0.01 * np.sin(2 * math.pi * 120 * self.t)).astype(np.float32)
        self.env = (0.5 + 0.5 * np.sin(2 * math.pi * 3 * self.t)) ** 2
        self.voice = (sum(np.sin(2 * math.pi * 150 * k * self.t) / k for k in range(1, 12)) * self.env * 0.15).astype(np.float32)

    @staticmethod
    def st(x):
        return np.stack([x, x], 1).astype(np.float32)

    def test_levels_reduce_stationary_noise_progressively(self):
        got = []
        for lvl in (1, 2, 3):
            y = run(Denoiser(FS), self.st(self.noise), lvl)
            got.append(20 * math.log10(rms(self.noise[FS * 3:]) / rms(y[FS * 3:, 0])))
        self.assertGreater(got[0], 10)
        self.assertGreater(got[1], 20)
        self.assertGreater(got[2], 30)
        self.assertTrue(got[0] < got[1] < got[2])

    def test_voice_passes_while_pauses_are_silenced(self):
        m = self.voice + self.noise
        y = run(Denoiser(FS), self.st(m), 2)[:, 0][LATENCY:]
        idx = np.arange(len(y))
        strong = (self.env[:len(y)] > 0.85) & (idx > FS * 3)
        gap = (self.env[:len(y)] < 0.01) & (idx > FS * 3)
        self.assertGreater(20 * math.log10(rms(y[strong]) / rms(m[:len(y)][strong])), -4.0)
        self.assertLess(20 * math.log10(rms(y[gap]) / rms(m[:len(y)][gap])), -20.0)

    def test_output_length_matches_for_any_block_size(self):
        x = self.st(self.noise[:5000])
        for block in (1, 7, 64, 333, 1024, 5000):
            self.assertEqual(len(run(Denoiser(FS), x, 2, block)), len(x), block)

    def test_result_does_not_depend_on_block_size(self):
        x = self.st(self.voice[:FS] + self.noise[:FS])
        np.testing.assert_allclose(run(Denoiser(FS), x, 2, 256), run(Denoiser(FS), x, 2, 1000), atol=1e-5)

    def test_stereo_image_is_preserved(self):
        v = self.voice[:FS] + self.noise[:FS]
        y = run(Denoiser(FS), np.stack([v, 0.5 * v], 1), 2)
        self.assertAlmostEqual(rms(y[FS // 2:, 1]) / rms(y[FS // 2:, 0]), 0.5, delta=0.05)

    def test_silence_and_extremes_are_finite(self):
        d = Denoiser(FS)
        for x in (np.zeros((2048, 2), np.float32), np.ones((2048, 2), np.float32),
                  np.random.default_rng(1).uniform(-1, 1, (2048, 2)).astype(np.float32)):
            y = run(d, x, 3)
            self.assertTrue(np.isfinite(y).all())
            self.assertLessEqual(float(np.abs(y).max()), 1.5)

    def test_engine_applies_noise_level_per_strip_only(self):
        e = Engine(sample_rate=FS, block=256, net_options={"enable_discovery": False})
        e.set_strip("HW1", routes=["A1"], noise=3)
        e.set_strip("HW2", routes=["A2"], noise=0)
        y1, y2 = [], []
        for i in range(0, FS * 4, 256):
            blk = self.st(self.noise[i:i + 256])
            y1.append(e.process_strip("HW1", blk))
            y2.append(e.process_strip("HW2", blk))
        r1, r2 = rms(np.concatenate(y1)[FS * 3:]), rms(np.concatenate(y2)[FS * 3:])
        self.assertLess(20 * math.log10(r1 / r2), -25)   # só o strip com ruído ligado foi atenuado
        with self.assertRaises(ValueError):
            e.set_strip("HW1", noise=7)


class GateCompTests(unittest.TestCase):
    def tone(self, amp, n=FS, f=300):
        x = (amp * np.sin(2 * math.pi * f * np.arange(n) / FS)).astype(np.float32)
        return np.stack([x, x], 1)

    @staticmethod
    def feed(proc, x, knob, block=256):
        return np.concatenate([proc.process(x[i:i + block], knob) for i in range(0, len(x), block)])

    def test_gate_closes_on_quiet_and_opens_on_loud(self):
        from fbtmeeter.dsp import NoiseGate
        g = NoiseGate(FS)
        quiet = self.feed(g, self.tone(0.003, FS * 2), 5)        # limiar de knob 5 ≈ -47 dB; 0,003 ≈ -50 dB
        self.assertLess(rms(quiet[-FS:]) / 0.003 * math.sqrt(2), 0.05)
        loud = self.feed(g, self.tone(0.3, FS // 2), 5)
        self.assertGreater(rms(loud[-FS // 4:]) * math.sqrt(2) / 0.3, 0.95)

    def test_gate_holds_open_briefly_after_speech(self):
        from fbtmeeter.dsp import NoiseGate
        g = NoiseGate(FS)
        self.feed(g, self.tone(0.3, FS // 2), 5)
        y = self.feed(g, self.tone(0.003, FS // 10), 5)           # 100 ms depois: ainda dentro do hold de 200 ms
        self.assertGreater(rms(y) * math.sqrt(2) / 0.003, 0.9)

    def test_compressor_reduces_dynamic_range(self):
        from fbtmeeter.dsp import Compressor
        c = Compressor(FS)
        loud = self.feed(c, self.tone(0.5, FS), 8)
        c2 = Compressor(FS)
        soft = self.feed(c2, self.tone(0.05, FS), 8)
        before = 20 * math.log10(0.5 / 0.05)
        after = 20 * math.log10(rms(loud[-FS // 2:]) / rms(soft[-FS // 2:]))
        self.assertLess(after, before - 8)
        self.assertTrue(np.isfinite(loud).all())

    def test_block_size_independence_and_lengths(self):
        from fbtmeeter.dsp import Compressor, NoiseGate
        x = self.tone(0.2, 5000)
        for cls in (NoiseGate, Compressor):
            for b in (1, 31, 33, 256, 5000):
                self.assertEqual(len(self.feed(cls(FS), x, 5, b)), 5000)

    def test_engine_fields_validated_and_applied(self):
        e = Engine(sample_rate=FS, block=256, net_options={"enable_discovery": False})
        e.set_strip("HW1", gate=10, comp=0)
        with self.assertRaises(ValueError):
            e.set_strip("HW1", gate="x")
        e.set_strip("HW1", comp=99)
        self.assertEqual(e.strip("HW1").comp, 10.0)
        y = np.concatenate([e.process_strip("HW1", self.tone(0.003, 256)) for _ in range(300)])
        self.assertLess(float(np.abs(y[-2048:]).max()), 0.001)


if __name__ == "__main__":
    unittest.main()
