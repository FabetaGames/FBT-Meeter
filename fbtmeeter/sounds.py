"""Tocar um arquivo de áudio do PC e misturá-lo numa saída (ex.: junto com o microfone)."""

from __future__ import annotations

import math
import os
import threading
from collections import OrderedDict

import numpy as np

MAX_FILE_BYTES = 300 * 1024 * 1024
_CACHE: "OrderedDict[tuple, np.ndarray]" = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _to_float(data: np.ndarray) -> np.ndarray:
    if data.dtype == np.uint8:
        return (data.astype(np.float32) - 128.0) / 128.0
    if data.dtype == np.int16:
        return data.astype(np.float32) / 32768.0
    if data.dtype == np.int32:
        return data.astype(np.float32) / 2147483648.0
    if np.issubdtype(data.dtype, np.floating):
        return data.astype(np.float32)
    raise ValueError("formato de áudio não suportado (use WAV 16/24/32 bits ou float)")


def _read_file(path: str) -> tuple[int, np.ndarray]:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".wav", ".wave"):
        from scipy.io import wavfile
        try:
            rate, data = wavfile.read(path)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"não consegui abrir o WAV: {exc}") from exc
        return int(rate), _to_float(data)
    errors = []
    try:  # MP3, OGG, FLAC… via soundfile (libsndfile 1.1+ lê MP3)
        import soundfile as sf
        data, rate = sf.read(path, dtype="float32", always_2d=True)
        return int(rate), data
    except ImportError:
        errors.append("biblioteca 'soundfile' ausente")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"soundfile: {exc}")
    try:  # alternativa: ffmpeg, se estiver instalado no PC
        return _read_ffmpeg(path)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"ffmpeg: {exc}")
    raise ValueError("não consegui abrir este áudio (" + "; ".join(errors) + "). "
                     "Instale com 'pip install soundfile' e reinicie, ou converta o arquivo para WAV.")


def _read_ffmpeg(path: str) -> tuple[int, np.ndarray]:
    import shutil
    import subprocess
    import sys
    exe = shutil.which("ffmpeg")
    if not exe:
        raise FileNotFoundError("não encontrado")
    flags = 0x08000000 if sys.platform == "win32" else 0   # sem janela de console
    out = subprocess.run([exe, "-v", "error", "-i", path, "-f", "f32le", "-ac", "2", "-ar", "48000", "-"],
                         capture_output=True, timeout=120, creationflags=flags)
    if out.returncode != 0 or not out.stdout:
        raise ValueError(out.stderr.decode("utf-8", "replace").strip()[:200] or "falhou")
    return 48000, np.frombuffer(out.stdout, dtype="<f4").reshape(-1, 2).copy()


def load_audio(path: str, rate: int) -> np.ndarray:
    """Arquivo -> (n, 2) float32 na taxa do mixer (com cache)."""
    if not path or not os.path.isfile(path):
        raise ValueError("arquivo de áudio não encontrado")
    st = os.stat(path)
    if st.st_size > MAX_FILE_BYTES:
        raise ValueError("arquivo muito grande (limite 300 MB)")
    key = (os.path.abspath(path), st.st_mtime_ns, rate)
    with _CACHE_LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    src_rate, data = _read_file(path)
    if data.ndim == 1:
        data = np.stack((data, data), axis=1)
    elif data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    else:
        data = data[:, :2]
    if src_rate != rate:
        from scipy.signal import resample_poly
        g = math.gcd(src_rate, rate)
        data = resample_poly(data, rate // g, src_rate // g, axis=0)
    data = np.ascontiguousarray(np.clip(data, -1.0, 1.0), dtype=np.float32)
    with _CACHE_LOCK:
        _CACHE[key] = data
        while len(_CACHE) > 6:
            _CACHE.popitem(last=False)
    return data


class SoundPlayer:
    """Toca `data` em uma saída. Cada consumidor (placa de som / VBAN) tem a sua posição, ambos começam do zero."""

    def __init__(self, data: np.ndarray, bus_id: str, gain_db: float = 0.0, loop: bool = False) -> None:
        self.data, self.bus_id, self.loop = data, bus_id, bool(loop)
        self.gain = float(10.0 ** (max(-60.0, min(12.0, gain_db)) / 20.0))
        self._pos: dict[str, int] = {}
        self._lock = threading.Lock()
        self.stopped = False

    @property
    def playing(self) -> bool:
        if self.stopped:
            return False
        if self.loop or not self._pos:
            return True
        return min(self._pos.values()) < len(self.data)

    def stop(self) -> None:
        self.stopped = True

    def read(self, n: int, tag: str) -> np.ndarray:
        out = np.zeros((n, 2), dtype=np.float32)
        if self.stopped:
            return out
        with self._lock:
            pos = self._pos.get(tag, 0)
            total = len(self.data)
            filled = 0
            while filled < n:
                if pos >= total:
                    if not self.loop:
                        break
                    pos = 0
                take = min(n - filled, total - pos)
                out[filled:filled + take] = self.data[pos:pos + take]
                filled += take
                pos += take
            self._pos[tag] = pos
        out *= self.gain
        return out
