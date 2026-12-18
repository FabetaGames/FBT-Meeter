"""Estado configurável do mixer (serializável em JSON)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .dsp import MIN_DB

GAIN_MAX_DB = 12.0
EQ_RANGE_DB = 12.0
MAX_CHANNEL = 64
NOISE_LEVELS = 3  # 0 desligado, 1 leve, 2 médio, 3 forte


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(x)))


def valid_stream_name(name: str) -> bool:
    """Nome de stream VBAN: 1 a 16 caracteres ASCII imprimíveis."""
    return isinstance(name, str) and 1 <= len(name) <= 16 and all(32 <= ord(c) <= 126 for c in name)


def _stream_name(v) -> str | None:
    v = (v or "").strip() if isinstance(v, str) or v is None else str(v).strip()
    if not v:
        return None
    if not valid_stream_name(v):
        raise ValueError("nome do stream: 1 a 16 caracteres ASCII")
    return v


def auto_stream_name(bus_id: str) -> str:
    """Nome automático de stream: nome do PC + saída (ex.: 'FABETA-A2'), no máximo 16 caracteres ASCII."""
    import socket
    host = re.sub(r"[^A-Za-z0-9]", "", socket.gethostname()) or "FBT"
    room = 16 - len(bus_id) - 1
    return f"{host[:max(1, room)]}-{bus_id}"


_HOST_RE = re.compile(r"^[A-Za-z0-9._\-]{1,253}$")


def _host(v) -> str | None:
    v = (v or "").strip() if isinstance(v, str) or v is None else str(v).strip()
    if not v:
        return None
    if not _HOST_RE.match(v):
        raise ValueError("IP ou nome do PC inválido (use letras, números, ponto e hífen)")
    return v


def _channel(v) -> int:
    """Canal físico do dispositivo (1 a 64); 0 = padrão (par 1/2)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v or not 0 <= int(v) <= MAX_CHANNEL:
        raise ValueError(f"canal inválido (0 a {MAX_CHANNEL}; 0 = padrão)")
    return int(v)


@dataclass
class Strip:
    id: str
    label: str
    kind: str  # "hw" (entrada física) ou "virtual" (vinda de um cabo virtual)
    device: str | None = None
    gain_db: float = 0.0
    mute: bool = False
    solo: bool = False
    mono: bool = False
    pan: float = 0.0
    eq: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    routes: list[str] = field(default_factory=lambda: ["A1"])
    source: str = "device"  # "device" (placa de som), "vban" (rede), "both" (placa + envio VBAN) ou "app" (áudio de um programa)
    app_name: str | None = None  # source == "app": nome do executável (ex.: "Discord.exe")
    vban_name: str | None = None
    ch_l: int = 0  # canal do dispositivo usado como esquerdo (0 = padrão = 1)
    ch_r: int = 0  # canal usado como direito (0 = padrão = 2); igual a ch_l = fonte mono
    noise: int = 0  # supressão de ruído: 0 desligado, 1 leve, 2 médio, 3 forte
    comp: float = 0.0  # compressor 0 (desligado) a 10
    gate: float = 0.0  # noise gate 0 (desligado) a 10
    # source == "both": entrada da placa de som que TAMBÉM é enviada por VBAN (áudio já processado pelo strip)
    send_name: str | None = None
    send_host: str | None = None
    send_port: int = 0  # 0 = automático (porta informada pelo receptor)

    EDITABLE = ("label", "device", "gain_db", "mute", "solo", "mono", "pan", "eq", "routes", "source",
                "vban_name", "ch_l", "ch_r", "noise", "comp", "gate", "send_name", "send_host", "send_port", "app_name")

    def update(self, **kw: Any) -> None:
        for k, v in kw.items():
            if k not in self.EDITABLE:
                raise KeyError(f"campo desconhecido para strip: {k}")
            if k == "gain_db":
                v = _clamp(v, MIN_DB, GAIN_MAX_DB)
            elif k == "pan":
                v = _clamp(v, -1.0, 1.0)
            elif k in ("mute", "solo", "mono"):
                v = bool(v)
            elif k == "eq":
                if len(v) != 3:
                    raise ValueError("eq precisa de 3 valores (low, mid, high)")
                v = [_clamp(x, -EQ_RANGE_DB, EQ_RANGE_DB) for x in v]
            elif k == "routes":
                v = sorted(set(str(x) for x in v))
            elif k == "device":
                v = v or None
            elif k == "source":
                if v not in ("device", "vban", "both", "app"):
                    raise ValueError("source deve ser 'device', 'vban', 'both' (placa de som + VBAN) ou 'app' (programa)")
            elif k == "app_name":
                v = (str(v).strip() if v is not None else "") or None
                if v is not None and (len(v) > 128 or any(ord(c) < 32 for c in v) or any(c in v for c in '\\/:*?"<>|')):
                    raise ValueError("nome do programa inválido (use o nome do executável, ex.: Discord.exe)")
            elif k in ("vban_name", "send_name"):
                v = _stream_name(v)
            elif k == "send_host":
                v = _host(v)
            elif k == "send_port":
                if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 65535:
                    raise ValueError("porta inválida (0 = automática, ou 1 a 65535)")
            elif k in ("ch_l", "ch_r"):
                v = _channel(v)
            elif k == "noise":
                if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= NOISE_LEVELS:
                    raise ValueError(f"noise deve ser inteiro de 0 a {NOISE_LEVELS}")
            elif k in ("comp", "gate"):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError(f"{k} deve ser um número de 0 a 10")
                v = _clamp(v, 0.0, 10.0)
            elif k == "label":
                v = str(v)[:24]
            setattr(self, k, v)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Bus:
    id: str
    label: str
    kind: str  # "hw" (saída física A) ou "virtual" (saída B, para cabo virtual)
    device: str | None = None
    gain_db: float = 0.0
    mute: bool = False
    target: str = "device"  # "device" (placa de som) ou "vban" (rede)
    vban_name: str | None = None
    vban_host: str | None = None  # IP ou nome do PC; vazio = descobrir pelo nome do stream
    vban_port: int = 0  # 0 = automático (porta informada pelo receptor)
    buf_ms: int = 0  # buffer da placa de saída em ms (0 = automático/menor possível); mais folga = menos picotes
    ch_l: int = 0  # canal do dispositivo que recebe o lado esquerdo
    ch_r: int = 0  # canal que recebe o direito; igual a ch_l = soma mono

    EDITABLE = ("label", "device", "gain_db", "mute", "target", "vban_name", "vban_host", "vban_port", "buf_ms",
                "ch_l", "ch_r")

    def update(self, **kw: Any) -> None:
        for k, v in kw.items():
            if k not in self.EDITABLE:
                raise KeyError(f"campo desconhecido para bus: {k}")
            if k == "gain_db":
                v = _clamp(v, MIN_DB, GAIN_MAX_DB)
            elif k == "mute":
                v = bool(v)
            elif k == "device":
                v = v or None
            elif k == "target":
                if v not in ("device", "vban", "both"):
                    raise ValueError("target deve ser 'device', 'vban' ou 'both' (placa de som + VBAN)")
            elif k == "vban_name":
                v = _stream_name(v)
            elif k == "buf_ms":
                if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 200:
                    raise ValueError("buffer deve ser um número de 0 a 200 ms (0 = automático)")
            elif k == "vban_host":
                v = _host(v)
            elif k == "vban_port":
                if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 65535:
                    raise ValueError("porta inválida (0 = automática, ou 1 a 65535)")
            elif k in ("ch_l", "ch_r"):
                v = _channel(v)
            elif k == "label":
                v = str(v)[:24]
            setattr(self, k, v)

    def to_dict(self) -> dict:
        return asdict(self)


def default_strips(n_hw: int = 7, n_virtual: int = 3) -> list[Strip]:
    strips = [Strip(id=f"HW{i}", label=f"Hardware {i}", kind="hw") for i in range(1, n_hw + 1)]
    strips += [Strip(id=f"V{i}", label=f"Virtual {i}", kind="virtual") for i in range(1, n_virtual + 1)]
    return strips


def default_buses(n_a: int = 7, n_b: int = 5) -> list[Bus]:
    buses = [Bus(id=f"A{i}", label=f"A{i}", kind="hw") for i in range(1, n_a + 1)]
    buses += [Bus(id=f"B{i}", label=f"B{i}", kind="virtual") for i in range(1, n_b + 1)]
    return buses
