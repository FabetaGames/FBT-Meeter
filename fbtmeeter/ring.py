"""Ring buffer com leitores independentes e buffer de jitter adaptativo.

Cada entrada escreve num FrameRing (no callback do dispositivo ou ao chegar um pacote de rede). Cada
saída lê por um RingReader próprio, no relógio do seu dispositivo. Relógios diferentes e rede com jitter
causam o que soa como "áudio robótico" ou estalos: falta de dados (underrun) e deriva (um relógio um pouco
mais rápido que o outro). O RingReader resolve os dois sozinho:

* mantém o buffer perto de um nível alvo mudando a velocidade de leitura em frações de ponto percentual
  (reamostragem linear suave, inaudível), em vez de descartar amostras;
* ao faltar dado: fade-out curto, espera reencher até o alvo (sem gaguejar a cada bloco) e aumenta o alvo;
  depois de um bom tempo sem problemas o alvo diminui de novo, voltando à menor latência possível.
"""

from __future__ import annotations

import threading

import numpy as np


class FrameRing:
    def __init__(self, capacity: int, channels: int = 2) -> None:
        if capacity <= 0:
            raise ValueError("capacity deve ser > 0")
        self.capacity = capacity
        self.channels = channels
        self._buf = np.zeros((capacity, channels), dtype=np.float32)
        self._wpos = 0
        self._lock = threading.Lock()

    @property
    def written(self) -> int:
        return self._wpos

    def write(self, block: np.ndarray) -> None:
        n = len(block)
        if n == 0:
            return
        with self._lock:
            if n >= self.capacity:
                self._buf[:] = block[-self.capacity:]
            else:
                i = self._wpos % self.capacity
                first = min(n, self.capacity - i)
                self._buf[i:i + first] = block[:first]
                if first < n:
                    self._buf[:n - first] = block[first:]
            self._wpos += n

    def reader(self, block: int, min_target: int | None = None, max_target: int | None = None,
               decay_frames: int = 48000 * 20) -> "RingReader":
        return RingReader(self, block=block, min_target=min_target, max_target=max_target,
                          decay_frames=decay_frames)

    def _copy_out(self, start: int, n: int) -> np.ndarray:
        i = start % self.capacity
        first = min(n, self.capacity - i)
        if first == n:
            return self._buf[i:i + n].copy()
        return np.concatenate((self._buf[i:], self._buf[:n - first]))


class RingReader:
    DEADBAND_BLOCKS = 0.5   # dentro de ±0,5 bloco do alvo a cópia é exata (sem reamostragem)
    MAX_ADJUST = 0.004      # no máximo ±0,4% de mudança de velocidade
    GAIN = 1.0e-5           # ajuste de velocidade por frame de erro fora da zona morta

    def __init__(self, ring: FrameRing, block: int, min_target: int | None = None,
                 max_target: int | None = None, decay_frames: int = 48000 * 20) -> None:
        self._ring = ring
        self.block = max(1, int(block))
        self.min_target = int(min_target if min_target is not None else round(self.block * 1.5))
        cap_limit = ring.capacity // 2 - self.block
        self.max_target = int(min(max_target if max_target is not None else self.block * 12, cap_limit))
        if not (0 < self.min_target <= self.max_target):
            raise ValueError("exige 0 < min_target <= max_target <= capacidade/2")
        self.target = min(self.max_target, max(self.min_target, self.block * 2))
        self.decay_frames = decay_frames
        self._cursor = float(ring._wpos)
        self._primed = False
        self._stable = 0
        self._safe = self.min_target       # menor alvo que já se mostrou seguro (aprendido; ver o decaimento em read)
        self._pre_decay = None             # alvo antes do último encolhimento (para desfazer se ele causar falha)
        self._since_decay = 1 << 60
        self._last = np.zeros(ring.channels, dtype=np.float32)
        self.underruns = 0
        self.drops = 0
        self.ratio = 1.0

    @property
    def fill(self) -> int:
        return int(self._ring._wpos - self._cursor)

    @property
    def primed(self) -> bool:
        return self._primed

    def read(self, n: int) -> np.ndarray:
        ring = self._ring
        ch = ring.channels
        with ring._lock:
            wpos = ring._wpos
            avail = wpos - self._cursor

            fade_in = False
            if not self._primed:
                if avail < self.target + n:
                    return np.zeros((n, ch), dtype=np.float32)
                self._cursor = float(wpos - self.target)
                self._primed = True
                self._stable = 0
                avail = self.target
                fade_in = True

            if avail > self.target + self.block * 8 + n:  # rajada de pacotes: volta ao alvo
                self._cursor = float(wpos - self.target)
                self.drops += 1
                avail = self.target

            err = avail - self.target
            dead = self.DEADBAND_BLOCKS * self.block
            if abs(err) <= dead:
                ratio = 1.0
            else:
                adj = (abs(err) - dead) * self.GAIN
                ratio = 1.0 + min(self.MAX_ADJUST, adj) * (1.0 if err > 0 else -1.0)
            self.ratio = ratio

            if avail < n * ratio + 1.0:
                return self._underrun(n)

            if ratio == 1.0 and self._cursor == int(self._cursor):
                out = ring._copy_out(int(self._cursor), n)
                self._cursor += n
            else:
                pos = self._cursor + np.arange(n, dtype=np.float64) * ratio
                i0 = np.floor(pos).astype(np.int64)
                frac = (pos - i0).astype(np.float32)[:, None]
                base = int(i0[0])
                seg = ring._copy_out(base, int(i0[-1]) - base + 2)
                out = seg[i0 - base] * (1.0 - frac) + seg[i0 - base + 1] * frac
                self._cursor += n * ratio

            self._stable += n
            self._since_decay += n
            floor = max(self.min_target, self._safe)
            if self._stable >= self.decay_frames and self.target > floor:
                # encolher a folga de tempos em tempos economiza latência, mas se o novo alvo causar uma falha logo em
                # seguida, _underrun aprende esse limite e para de repetir o erro (antes: uma falha a cada ~40 s)
                self._pre_decay = self.target
                self.target = max(floor, self.target - max(1, self.block // 2))
                self._since_decay = 0
                self._stable = 0

        if fade_in:
            out = out * np.linspace(0.0, 1.0, n, endpoint=False, dtype=np.float32)[:, None]
        self._last = out[-1].copy()
        return out.astype(np.float32, copy=False)

    def _underrun(self, n: int) -> np.ndarray:
        self.underruns += 1
        if self._pre_decay is not None and self._since_decay < self.decay_frames // 2:
            self._safe = max(self._safe, self._pre_decay)    # o encolhimento recente foi longe demais
        self._primed = False
        self._stable = 0
        self.target = min(self.max_target, self.target + self.block)
        fade = np.linspace(1.0, 0.0, n, endpoint=False, dtype=np.float32)[:, None]
        out = self._last[None, :] * fade
        self._last = np.zeros_like(self._last)
        return out.astype(np.float32, copy=False)
