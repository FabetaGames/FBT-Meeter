"""Processamento de sinal: ganho, balanço, mono, EQ de 3 bandas e medidor."""

from __future__ import annotations

import math

import numpy as np
from scipy.signal import sosfilt

MIN_DB = -60.0


def db_to_lin(db: float) -> float:
    return 0.0 if db <= MIN_DB else 10.0 ** (db / 20.0)


def lin_to_db(x: float) -> float:
    return MIN_DB if x <= 1e-6 else max(MIN_DB, 20.0 * math.log10(x))


def apply_balance(x: np.ndarray, pan: float) -> np.ndarray:
    """pan de -1 (só esquerda) a +1 (só direita); 0 não altera."""
    if pan == 0.0:
        return x
    left = 1.0 if pan <= 0 else 1.0 - pan
    right = 1.0 if pan >= 0 else 1.0 + pan
    return x * np.array([left, right], dtype=np.float32)


def to_mono(x: np.ndarray) -> np.ndarray:
    m = x.mean(axis=1, keepdims=True)
    return np.repeat(m, 2, axis=1).astype(np.float32, copy=False)


def ramp_gain(x: np.ndarray, g0: float, g1: float) -> np.ndarray:
    """Aplica ganho com rampa linear entre g0 e g1 ao longo do bloco (sem estalos)."""
    if g0 == g1:
        return x if g1 == 1.0 else x * np.float32(g1)
    ramp = np.linspace(g0, g1, len(x), endpoint=False, dtype=np.float32)[:, None]
    return x * ramp


def _peaking(fs: float, f0: float, gain_db: float, q: float = 0.9) -> np.ndarray:
    a = 10.0 ** (gain_db / 40.0)
    w0 = 2 * math.pi * f0 / fs
    alpha = math.sin(w0) / (2 * q)
    cw = math.cos(w0)
    b = [1 + alpha * a, -2 * cw, 1 - alpha * a]
    d = [1 + alpha / a, -2 * cw, 1 - alpha / a]
    return np.array([b[0] / d[0], b[1] / d[0], b[2] / d[0], 1.0, d[1] / d[0], d[2] / d[0]])


class ThreeBandEQ:
    """Graves 100 Hz, médios 1 kHz, agudos 8 kHz (±12 dB), biquads peaking em cascata."""

    FREQS = (100.0, 1000.0, 8000.0)

    def __init__(self, fs: int) -> None:
        self.fs = fs
        self.gains = [0.0, 0.0, 0.0]
        self._sos = None
        self._zi = None

    @property
    def bypassed(self) -> bool:
        return not any(self.gains)

    def set_gains(self, low: float, mid: float, high: float) -> None:
        g = [float(low), float(mid), float(high)]
        if g == self.gains and (self._sos is not None or not any(g)):
            return
        was = self.gains
        self.gains = g
        if not any(g):
            self._sos = self._zi = None
            return
        self._sos = np.array([_peaking(self.fs, f, gd) for f, gd in zip(self.FREQS, g)])
        if self._zi is None or not any(was):
            self._zi = np.zeros((len(self._sos), 2, 2))

    def process(self, x: np.ndarray) -> np.ndarray:
        if self._sos is None:
            return x
        y, self._zi = sosfilt(self._sos, x.astype(np.float64), axis=0, zi=self._zi)
        return y.astype(np.float32)


class PeakMeter:
    def __init__(self) -> None:
        self.level = [0.0, 0.0]

    def update(self, x: np.ndarray) -> None:
        if len(x) == 0:
            return
        pk = np.abs(x).max(axis=0)
        for i in range(2):
            self.level[i] = max(float(pk[i]), self.level[i])

    def reset(self) -> None:
        self.level = [0.0, 0.0]


_SUB = 32  # tamanho do sub-bloco dos detectores de nível (≈0,7 ms a 48 kHz)


def _curve(n: int, prev: float, vals: list[float], sizes: list[int]) -> np.ndarray:
    """Curva de ganho por amostra: interpola entre o ganho anterior e o de cada sub-bloco."""
    ends = np.cumsum(sizes).astype(np.float64)
    xs = np.concatenate(([0.0], ends))
    return np.interp(np.arange(n), xs, np.concatenate(([prev], vals))).astype(np.float32)


def _coef(n: int, fs: int, tau: float) -> float:
    return 1.0 - math.exp(-n / (tau * fs))


class NoiseGate:
    """Noise gate: knob de 0 (desligado) a 10. Mais alto = abre só com sinais mais fortes.

    Limiar de -75 dB (knob 0+) a -20 dB (knob 10); segura aberto 200 ms; ataque 5 ms; fecha em ~300 ms até -40 dB.
    """

    HOLD, ATTACK, RELEASE, DAMP_DB = 0.2, 0.005, 0.3, -40.0

    def __init__(self, fs: int) -> None:
        self.fs = fs
        self.gain = 1.0
        self.hold = 0.0
        self.open = True

    @staticmethod
    def threshold_db(knob: float) -> float:
        return -75.0 + 5.5 * knob

    def reset(self) -> None:
        self.gain, self.hold, self.open = 1.0, 0.0, True

    def process(self, x: np.ndarray, knob: float) -> np.ndarray:
        n = len(x)
        if n == 0:
            return x
        thr = 10.0 ** (self.threshold_db(knob) / 20.0)
        floor = 10.0 ** (self.DAMP_DB / 20.0)
        peaks = np.abs(x).max(axis=1)
        vals, sizes = [], []
        g = self.gain
        for i in range(0, n, _SUB):
            seg = peaks[i:i + _SUB]
            m = len(seg)
            if float(seg.max()) > thr:
                self.hold = self.HOLD
            else:
                self.hold = max(0.0, self.hold - m / self.fs)
            self.open = self.hold > 0.0
            if self.open:
                g += (1.0 - g) * _coef(m, self.fs, self.ATTACK)
            else:
                g += (floor - g) * _coef(m, self.fs, self.RELEASE)
            vals.append(g)
            sizes.append(m)
        curve = _curve(n, self.gain, vals, sizes)
        self.gain = g
        return x * curve[:, None]


class Compressor:
    """Compressor: knob de 0 (desligado) a 10. Limiar de -4 dB por ponto (10 = -40 dB), razão 4:1, ataque 5 ms,
    liberação 120 ms e ganho de compensação automático (metade da redução no limiar)."""

    RATIO, ATTACK, RELEASE = 4.0, 0.005, 0.12

    def __init__(self, fs: int) -> None:
        self.fs = fs
        self.env_db = -90.0
        self.gain_db = 0.0

    @staticmethod
    def threshold_db(knob: float) -> float:
        return -4.0 * knob

    @classmethod
    def makeup_db(cls, knob: float) -> float:
        return -cls.threshold_db(knob) * (1.0 - 1.0 / cls.RATIO) * 0.5

    def reset(self) -> None:
        self.env_db, self.gain_db = -90.0, 0.0

    def process(self, x: np.ndarray, knob: float) -> np.ndarray:
        n = len(x)
        if n == 0:
            return x
        thr, mk = self.threshold_db(knob), self.makeup_db(knob)
        peaks = np.abs(x).max(axis=1)
        vals, sizes = [], []
        env = self.env_db
        for i in range(0, n, _SUB):
            seg = peaks[i:i + _SUB]
            m = len(seg)
            lvl = 20.0 * math.log10(max(float(seg.max()), 1e-5))
            env += (lvl - env) * _coef(m, self.fs, self.ATTACK if lvl > env else self.RELEASE)
            red = (env - thr) * (1.0 - 1.0 / self.RATIO) if env > thr else 0.0
            vals.append(10.0 ** ((mk - red) / 20.0))
            sizes.append(m)
        prev = 10.0 ** (self.gain_db / 20.0)
        curve = _curve(n, prev, vals, sizes)
        self.env_db = env
        self.gain_db = 20.0 * math.log10(max(vals[-1], 1e-6))
        return x * curve[:, None]
