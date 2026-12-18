"""Dispositivos de áudio e abertura de streams (PortAudio via sounddevice).

Sem PortAudio o mixer continua funcionando "offline" (útil para testes), apenas sem dispositivos.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Callable

# No Windows o sounddevice traz duas DLLs do PortAudio: a padrão (sem ASIO) e outra com ASIO. A com ASIO só
# é carregada se SD_ENABLE_ASIO estiver definida ANTES de importar sounddevice.
if sys.platform == "win32" and not os.environ.get("FBT_NO_ASIO"):
    os.environ.setdefault("SD_ENABLE_ASIO", "1")

try:
    import sounddevice as sd
except Exception as exc:  # noqa: BLE001
    sd = None
    IMPORT_ERROR: str | None = str(exc)
else:
    IMPORT_ERROR = None

_HOSTAPI_RANK = {"Windows WASAPI": 0, "ASIO": 1, "Windows DirectSound": 2, "MME": 3, "Windows WDM-KS": 4}

# WDM-KS fala direto com o driver e falha com vários dispositivos USB ("-9999 ... usbTerminalGUID").
_HIDDEN_APIS = {"Windows WDM-KS"}


ASIO_HINT = ("o driver ASIO não abriu. Drivers como o ASIO4ALL atendem UM programa por vez: feche o Voicemeeter "
             "(ou qualquer outro programa usando o mesmo driver) e tente de novo. Se persistir, a taxa/buffer do "
             "painel do driver não bate com o do FBT Meeter (veja 'Taxa' no topo)")


def _bits_hint() -> str:
    import struct
    return f"{struct.calcsize('P') * 8} bits"


def friendly_error(exc, asio: bool = False, api: str | None = None) -> str:
    """Explica o erro em português. api = API do dispositivo que falhou: o PortAudio anexa o ÚLTIMO erro de driver
    que guardou (que pode ser de outro dispositivo/API), então dicas de WDM-KS só valem para dispositivos WDM-KS."""
    msg = str(exc)
    low = msg.lower()
    hint = None
    if api and api != "Windows WDM-KS" and ("wdm-ks" in low or "usbterminalguid" in low or "wdmsyncioctl" in low):
        msg = "o PortAudio devolveu um erro genérico de driver (o texto de WDM-KS que ele anexa é de outra tentativa antiga)"
        low = msg.lower()
        if api == "Windows WASAPI":
            hint = ("o WASAPI não abriu este dispositivo: ele pode estar em uso exclusivo por outro programa "
                    "(ex.: Voicemeeter) ou não aceitar o formato. Tente a versão [MME] ou [Windows DirectSound] dele, "
                    "ou feche o programa que o usa")
        return f"{hint} ({msg})" if hint else msg
    if asio and "failed to load" in low:
        hint = ("o driver ASIO não carregou. Causas: o driver já está aberto por outro programa ou por uma janela "
                f"anterior do FBT Meeter (feche tudo, inclusive o ASIO4ALL na bandeja); ou o driver não tem a mesma "
                f"versão de bits deste Python ({_bits_hint()})")
    elif asio and ("unanticipated host error" in low or "-9999" in msg or "-9985" in msg or "-9997" in msg
                 or "device unavailable" in low or "invalid sample rate" in low):
        hint = ASIO_HINT
    elif "wdm-ks" in low or "usbterminalguid" in low:
        hint = "este dispositivo não funciona pela API WDM-KS; use a versão [Windows WASAPI], [ASIO] ou [MME]"
    elif "-9985" in msg or "device unavailable" in low:
        hint = "dispositivo ocupado (outro programa em modo exclusivo ou outra entrada/saída do FBT Meeter)"
    elif "-9997" in msg or "invalid sample rate" in low:
        hint = "o dispositivo não aceita esta taxa de amostragem; tente a versão WASAPI dele"
    elif "-9998" in msg or "invalid number of channels" in low:
        hint = "número de canais não suportado por este dispositivo"
    elif "-9996" in msg or "invalid device" in low:
        hint = "dispositivo inválido ou desconectado"
    return f"{hint} ({msg[:300]})" if hint else msg


def reset_portaudio() -> None:
    """Reinicia o PortAudio (descarrega drivers ASIO presos). Só chamar com TODOS os streams fechados.

    Os índices dos dispositivos podem mudar, então quem chama precisa resolver os dispositivos de novo.
    """
    if sd is None:
        return
    try:
        sd._terminate()
    except Exception:  # noqa: BLE001
        pass
    time.sleep(0.4)
    try:
        sd._initialize()
    except Exception:  # noqa: BLE001
        pass


def available() -> bool:
    return sd is not None


def _ver(v: str) -> tuple[int, ...]:
    import re
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3])


def diagnose() -> dict:
    """Retrato do áudio deste computador, com os problemas mais prováveis já explicados em português."""
    import struct
    d: dict = {"python": sys.version.split()[0], "python_bits": struct.calcsize("P") * 8, "platform": sys.platform,
               "sounddevice": getattr(sd, "__version__", None), "portaudio": None, "hostapis": [],
               "asio_requested": bool(os.environ.get("SD_ENABLE_ASIO")), "devices": [], "problems": []}
    pr = d["problems"]
    if sd is None:
        pr.append({"code": "portaudio", "msg": f"O PortAudio/sounddevice não carregou: {IMPORT_ERROR}. "
                   "Instale as bibliotecas: python -m pip install -r requirements.txt"})
        return d
    try:
        d["portaudio"] = sd.get_portaudio_version()[1]
    except Exception:  # noqa: BLE001
        pass
    try:
        apis = [a["name"] for a in sd.query_hostapis()]
        d["hostapis"] = apis
        for i, dev in enumerate(sd.query_devices()):
            d["devices"].append({"index": i, "name": dev["name"], "api": apis[dev["hostapi"]],
                                 "in": dev["max_input_channels"], "out": dev["max_output_channels"]})
    except Exception as exc:  # noqa: BLE001
        pr.append({"code": "portaudio", "msg": f"Não consegui listar os dispositivos: {exc}"})
        return d
    if sys.platform == "win32" and "ASIO" not in d["hostapis"]:
        ver = d["sounddevice"] or ""
        if os.environ.get("FBT_NO_ASIO"):
            msg = "O ASIO está desligado (opção --no-asio)."
        elif _ver(ver) < (0, 5, 1):
            msg = (f"O ASIO não está disponível: o sounddevice instalado é o {ver or '?'} e o ASIO só existe a partir da "
                   "0.5.1. Feche o programa e rode: python -m pip install -U sounddevice")
        else:
            msg = (f"Nenhum driver ASIO foi encontrado por este Python de {d['python_bits']} bits. Instale o driver "
                   f"(ex.: ASIO4ALL v2) numa versão de {d['python_bits']} bits, abra o painel dele ao menos uma vez e "
                   "reinicie o FBT Meeter. Se o driver for só de 32 bits, ele não aparece para um Python de 64 bits.")
        pr.append({"code": "asio", "msg": msg})
    if not d["devices"]:
        pr.append({"code": "nodevices", "msg": "O Windows não listou nenhum dispositivo de áudio."})
    return d


def device_key(name: str, hostapi: str) -> str:
    return f"{name} [{hostapi}]"


def list_devices() -> dict:
    """{'inputs': [...], 'outputs': [...], 'error': str|None}."""
    if sd is None:
        return {"inputs": [], "outputs": [], "error": IMPORT_ERROR}
    try:
        hostapis = sd.query_hostapis()
        out = {"inputs": [], "outputs": [], "error": None}
        for idx, d in enumerate(sd.query_devices()):
            api = hostapis[d["hostapi"]]["name"]
            if api in _HIDDEN_APIS and os.environ.get("FBT_SHOW_WDMKS") != "1":
                continue
            entry = {"key": device_key(d["name"], api), "name": d["name"], "hostapi": api, "index": idx,
                     "rate": int(d.get("default_samplerate") or 0)}
            if d["max_input_channels"] > 0:
                out["inputs"].append({**entry, "channels": d["max_input_channels"]})
            if d["max_output_channels"] > 0:
                out["outputs"].append({**entry, "channels": d["max_output_channels"]})
        for k in ("inputs", "outputs"):
            out[k].sort(key=lambda e: (_HOSTAPI_RANK.get(e["hostapi"], 9), e["name"].lower()))
        return out
    except Exception as exc:  # noqa: BLE001
        return {"inputs": [], "outputs": [], "error": str(exc)}


DEFAULT_KEY = "@default"   # "padrão do Windows": entrada/saída que o Windows escolheu como padrão


def default_entry(kind: str) -> dict:
    """Item extra para as listas da interface (não faz parte de list_devices())."""
    return {"key": DEFAULT_KEY, "name": "Padrão do Windows", "hostapi": "", "index": -1, "channels": 2, "rate": 0}


def _default_device(kind: str) -> dict | None:
    if sd is None:
        return None
    try:
        name = sd.query_devices(kind="input" if kind == "inputs" else "output")["name"]
    except Exception:  # noqa: BLE001
        return None
    devs = list_devices()[kind]  # já ordenada: WASAPI primeiro
    pre = name[:28].lower()
    for d in devs:
        if d["name"] == name:
            return d
    for d in devs:
        if pre and (d["name"].lower().startswith(pre) or name.lower().startswith(d["name"][:28].lower())):
            return d
    return None


def resolve(key: str, kind: str) -> dict | None:
    """Procura um dispositivo pela chave salva ('inputs' ou 'outputs').

    Se a API da chave não é mais oferecida (ex.: WDM-KS), usa o mesmo dispositivo pela melhor API. O MME
    corta nomes em ~31 caracteres, então compara também o prefixo.
    """
    if key == DEFAULT_KEY:
        return _default_device(kind)
    devs = list_devices()[kind]
    for d in devs:
        if d["key"] == key:
            return d
    name = key.rsplit(" [", 1)[0]
    for d in devs:
        if d["name"] == name:
            return d
    pre = name[:28].lower()
    for d in devs:
        if pre and (d["name"].lower().startswith(pre) or name.lower().startswith(d["name"][:28].lower())):
            return d
    return None


def channel_pair(l: int, r: int, channels: int) -> tuple[int, int]:
    """Canais (1-based) usados como esquerdo/direito. 0 = padrão (1 e 2; mono se o dispositivo só tem 1)."""
    if l > channels or r > channels:
        raise ValueError(f"o dispositivo tem {channels} canal(is); o canal {max(l, r)} não existe")
    l = l or 1
    r = r or (2 if channels >= 2 else l)
    return l, r


def _is_asio(dev: dict) -> bool:
    return dev["hostapi"] == "ASIO"


def stream_layout(dev: dict, cols: list[int]) -> tuple[int, list[int]]:
    """(canais a abrir, posição de cada canal pedido no bloco de áudio).

    ASIO abre só os canais escolhidos (channel_selectors); as demais APIs abrem do 1 até o maior.
    """
    cols = sorted(set(cols))
    if _is_asio(dev):
        return len(cols), list(range(len(cols)))
    return max(cols), [c - 1 for c in cols]


def _extra_settings(dev: dict, cols: list[int], exclusive: bool = False):
    if sd is None:
        return None
    try:
        if _is_asio(dev):
            return sd.AsioSettings(channel_selectors=[c - 1 for c in sorted(set(cols))])
        if dev["hostapi"] == "Windows WASAPI":
            if exclusive:
                return sd.WasapiSettings(exclusive=True)
            return sd.WasapiSettings(auto_convert=True)
    except Exception:  # noqa: BLE001
        return None
    return None


# ASIO: o driver manda no tamanho do buffer. Tenta o do painel dele e, se recusar, valores comuns.
ASIO_ATTEMPTS = ((0, "low"), (0, "high"), (512, "high"), (1024, "high"))


def _attempts(dev: dict, block: int) -> tuple:
    return ASIO_ATTEMPTS if _is_asio(dev) else ((block, "low"),)


def _kw(dev: dict, sample_rate: int, block: int, cols: list[int], exclusive: bool,
        attempt: tuple | None = None, buf_ms: int = 0) -> dict:
    bs, lat = attempt or (0 if _is_asio(dev) else block, "low")
    if buf_ms and not _is_asio(dev):
        lat = max(buf_ms / 1000.0, block / sample_rate)   # buffer pedido pelo usuário (mais folga = menos picotes)
    return dict(samplerate=sample_rate, blocksize=bs, dtype="float32", latency=lat,
                extra_settings=_extra_settings(dev, cols, exclusive))


def _retry(dev: dict, block: int, make: Callable[[tuple | None], object]):
    first: Exception | None = None
    for n, att in enumerate(_attempts(dev, block)):
        if n:
            time.sleep(0.4)  # ASIO4ALL precisa de um instante para descarregar antes de uma nova tentativa
        try:
            return make(att)
        except Exception as exc:  # noqa: BLE001
            # o erro REAL é o da primeira tentativa; as seguintes costumam falhar só porque o driver ficou carregado
            first = first or exc
    raise first  # type: ignore[misc]


def _try_exclusive(dev: dict, exclusive: bool, make: Callable[[bool], object]):
    """Abre em modo exclusivo (menor latência); se falhar, cai para o compartilhado. -> (stream, modo)."""
    if exclusive and dev["hostapi"] == "Windows WASAPI":
        try:
            return make(True), "exclusivo"
        except Exception:  # noqa: BLE001
            pass
    return make(False), ""


def open_input(dev, sample_rate, block, callback, cols=None, exclusive=False):
    cols = cols or [1, 2][: max(1, min(2, dev["channels"]))]
    n, _ = stream_layout(dev, cols)
    return _try_exclusive(dev, exclusive, lambda ex: _retry(dev, block, lambda att: sd.InputStream(
        device=dev["index"], channels=n, callback=callback, **_kw(dev, sample_rate, block, cols, ex, att))))


def open_output(dev, sample_rate, block, callback, cols=None, exclusive=False, buf_ms=0):
    cols = cols or [1, 2][: max(1, min(2, dev["channels"]))]
    n, _ = stream_layout(dev, cols)
    return _try_exclusive(dev, exclusive, lambda ex: _retry(dev, block, lambda att: sd.OutputStream(
        device=dev["index"], channels=n, callback=callback, **_kw(dev, sample_rate, block, cols, ex, att, buf_ms))))


def open_duplex(din, dout, sample_rate, block, callback, in_cols, out_cols, exclusive=False):
    """Um stream só de entrada+saída (drivers ASIO normalmente não aceitam dois streams na mesma placa)."""
    ni, _ = stream_layout(din, in_cols)
    no, _ = stream_layout(dout, out_cols)
    extra = (_extra_settings(din, in_cols, exclusive), _extra_settings(dout, out_cols, exclusive))
    stream = _retry(din, block, lambda att: sd.Stream(
        device=(din["index"], dout["index"]), channels=(ni, no), callback=callback, extra_settings=extra,
        samplerate=sample_rate, blocksize=att[0], dtype="float32", latency=att[1]))
    return stream, ""
