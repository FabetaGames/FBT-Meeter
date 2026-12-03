"""Supressão de ruído por canal (filtro de Wiener no domínio da frequência).

Não usa o Krisp (proprietário; o SDK só é liberado por contrato). É um supressor próprio, em tempo real,
para ruído estacionário de fundo: ventilador, ar-condicionado, chiado de microfone/placa, zumbido. Voz,
música e sons que mudam rápido passam. NÃO separa a sua voz de outra pessoa falando ao fundo nem remove
ruídos súbitos (teclado, porta) como o Krisp, que usa redes neurais.

A cada quadro de 320 amostras (avanço de 160):
  1. estima o piso de ruído por frequência (desce rápido, sobe devagar: ≈ 3 dB/s);
  2. estima a relação sinal/ruído a priori (decision-directed);
  3. aplica o ganho de Wiener com um piso, suavizado no tempo e na frequência (evita "ruído musical").

v2: um detector de voz (energia na faixa 100 Hz–4 kHz contra o ruído estimado, com 20 quadros de "sobra")
separa fala de não-fala. Sem fala o ganho vai direto ao piso (todo o espectro cai, não só as bandas "mais
ruidosas") e o ruído é estimado pela média, que acompanha bem mais rápido que o mínimo.

Níveis: 1 leve (até -12 dB), 2 médio (até -24 dB), 3 forte (até -36 dB).
Latência: 319 amostras (≈ 6,6 ms a 48 kHz). O ganho vem do par L+R e vale para os dois lados (preserva o estéreo).
"""

from __future__ import annotations

import numpy as np

N = 320
HOP = N // 2
LATENCY = N - 1
BIAS = 1.8  # o mínimo rastreado subestima a média do ruído; compensa
_LEVELS = {1: (-12.0, 1.0), 2: (-24.0, 1.6), 3: (-36.0, 2.4)}  # (atenuação máxima dB, super-subtração)
VAD_RATIO = 4.0   # energia na faixa de voz / ruído estimado acima disto = fala
TRACK_RATIO = 2.0  # abaixo disto o quadro é ruído de fundo e entra na média do ruído
HANGOVER = 20     # quadros (~67 ms a 48 kHz) mantidos como "fala" depois que a energia cai


class Denoiser:
    def __init__(self, fs: int = 48000) -> None:
        self.fs = fs
        self._win = np.sqrt(np.hanning(N + 1)[:-1]).astype(np.float32)
        self._nb = N // 2 + 1
        self._rise = 10.0 ** (3.0 / 10.0 / (fs / HOP))
        self.active = False
        self.reset()

    def reset(self) -> None:
        self._in = np.zeros((0, 2), dtype=np.float32)
        self._acc = np.zeros((N, 2), dtype=np.float32)
        self._out = np.zeros((LATENCY, 2), dtype=np.float32)
        self._noise = None
        self._ps = None
        self._prev_post = np.zeros(self._nb, dtype=np.float64)
        self._prev_gain = np.ones(self._nb, dtype=np.float64)
        self._frames = 0
        self._hang = 0
        self.speech = False
        self.active = False

    def _gain(self, spec: np.ndarray, level: int) -> np.ndarray:
        floor_db, beta = _LEVELS[level]
        floor = 10.0 ** (floor_db / 20.0)
        p = (np.abs(spec) ** 2).mean(axis=1).astype(np.float64) + 1e-12
        pf = np.pad(p, 1, mode="edge")
        pf = 0.25 * pf[:-2] + 0.5 * pf[1:-1] + 0.25 * pf[2:]
        self._ps = pf if self._ps is None else 0.7 * self._ps + 0.3 * pf
        ps = self._ps
        if self._noise is None:
            self._noise = ps.copy()
        lo, hi = int(100 * N / self.fs), int(4000 * N / self.fs) + 1
        ratio = float(ps[lo:hi].sum() / self._noise[lo:hi].sum())
        if ratio > VAD_RATIO:
            self._hang = HANGOVER
        elif self._hang > 0:
            self._hang -= 1
        self.speech = self._hang > 0
        self._frames += 1
        if self._frames < 30:
            self._noise = 0.9 * self._noise + 0.1 * ps
        elif not self.speech and ratio < TRACK_RATIO:
            self._noise = 0.8 * self._noise + 0.2 * ps  # só ruído: média, acompanha o ruído rapidamente
        else:
            self._noise = np.where(ps < self._noise, 0.7 * self._noise + 0.3 * ps, self._noise * self._rise)
        noise = self._noise * beta * BIAS
        post = p / noise
        snr = 0.97 * (self._prev_gain ** 2) * self._prev_post + 0.03 * np.maximum(post - 1.0, 0.0)
        g = snr / (1.0 + snr)
        gp = np.pad(g, 1, mode="edge")
        g = 0.25 * gp[:-2] + 0.5 * gp[1:-1] + 0.25 * gp[2:]
        g = np.maximum(g, self._prev_gain * 0.6)
        if not self.speech and self._frames >= 30:
            g = np.full_like(g, floor)  # sem fala: atenua tudo até o piso
        g = np.clip(g, floor, 1.0)
        self._prev_gain = g
        self._prev_post = post
        return g

    def process(self, x: np.ndarray, level: int = 2) -> np.ndarray:
        """x: (n, 2) float32 -> (n, 2) float32 do mesmo tamanho, atrasado de LATENCY amostras."""
        n = len(x)
        if n == 0:
            return x
        level = int(min(3, max(1, level)))
        self.active = True
        self._in = np.concatenate((self._in, x.astype(np.float32, copy=False)))
        outs = [self._out]
        pos = 0
        while len(self._in) - pos >= N:
            frame = self._in[pos:pos + N] * self._win[:, None]
            spec = np.fft.rfft(frame, axis=0)
            g = self._gain(spec, level)
            y = np.fft.irfft(spec * g[:, None], n=N, axis=0).astype(np.float32) * self._win[:, None]
            self._acc += y
            outs.append(self._acc[:HOP].copy())
            self._acc = np.concatenate((self._acc[HOP:], np.zeros((HOP, 2), dtype=np.float32)))
            pos += HOP
        self._in = self._in[pos:]
        fifo = np.concatenate(outs)
        if len(fifo) < n:
            fifo = np.concatenate((fifo, np.zeros((n - len(fifo), 2), dtype=np.float32)))
        self._out = fifo[n:]
        return fifo[:n]
