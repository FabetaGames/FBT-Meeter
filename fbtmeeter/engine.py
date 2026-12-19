"""Motor do mixer.

Fluxo:
    dispositivo de entrada --callback--> process_strip() --> FrameRing do strip
    FrameRing do strip --RingReader (um por bus)--> render_bus() --callback--> dispositivo de saída

O processamento por strip (ruído, mono, balanço, EQ, ganho, mute/solo, medidor) é feito uma vez, no callback
de entrada. Cada bus soma os strips roteados a ele, aplica o ganho e limita o resultado em [-1, 1].
Entradas/saídas que usam o mesmo dispositivo compartilham um stream; em ASIO, entrada e saída da mesma placa
viram um único stream duplex.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import numpy as np

from . import devices as dev_backend
from .denoise import Denoiser
from .dsp import Compressor, NoiseGate, PeakMeter, ThreeBandEQ, apply_balance, db_to_lin, lin_to_db, ramp_gain, to_mono
from .model import Bus, Strip, auto_stream_name, default_buses, default_strips
from .ring import FrameRing
from .sounds import SoundPlayer, load_audio
from .realtime import boost_thread
from .appaudio import AppManager
from .vban import NetManager

CONFIG_VERSION = 1
LATENCY_BLOCKS = (64, 128, 256, 512, 1024)  # frames por bloco: menor = menos latência, mais risco de falhas
RATES = (44100, 48000, 88200, 96000)
DEFAULT_RATE = 48000


class _StripRT:
    def __init__(self, fs: int, block: int) -> None:
        self.ring = FrameRing(max(block * 16, 8192))
        self.eq = ThreeBandEQ(fs)
        self.dn = Denoiser(fs)
        self.gate = NoiseGate(fs)
        self.comp = Compressor(fs)
        self.meter = PeakMeter()
        self.last_gain = 0.0
        self.status = "idle"
        self.readers: dict[str, object] = {}
        self.used = ""            # dispositivo/API/índice realmente abertos
        self.calls = 0            # quantas vezes o dispositivo entregou áudio
        self.scan_ch = 0          # ASIO "auto": canal detectado com sinal (0 = par padrão)
        self.last_signal = 0.0    # última vez que chegou alguma amostra diferente de zero
        self.opened_at = 0.0
        self.xruns = 0            # avisos do Windows/driver: a placa perdeu amostras de entrada


class _BusRT:
    def __init__(self) -> None:
        self.meter = PeakMeter()
        self.last_gain = 1.0
        self.status = "idle"
        self.used = ""
        self.gains: dict[str, float] = {}   # último ganho por consumidor ("dev" = placa, "net" = VBAN)
        self.clipped = False
        self.calls = 0
        self.opened_at = 0.0
        self.xruns = 0            # avisos do Windows/driver: a placa ficou sem áudio nosso a tempo (picote)


class _Group:
    """Um stream de áudio aberto, compartilhado por todas as entradas/saídas do mesmo dispositivo."""

    def __init__(self, sig: tuple, spec: dict) -> None:
        self.sig, self.spec = sig, spec
        self.stream = None
        self.mode = ""

    def close(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:  # noqa: BLE001
                pass
            self.stream = None


WARMUP_S = 1.0   # janela inicial em que avisos de falta/sobra de áudio da placa não são contados


class Engine:
    def __init__(self, sample_rate: int = 48000, block: int = 256, n_hw: int = 7, n_virtual: int = 3,
                 n_a: int = 7, n_b: int = 5, net_options: dict | None = None, exclusive: bool = False,
                 rate_mode: str | int | None = None) -> None:
        # rate_mode: "auto" = acompanha o driver ASIO (ex.: 44100 do ASIO4ALL); número = taxa fixa
        self._factory = dict(sample_rate=sample_rate, block=block, n_hw=n_hw, n_virtual=n_virtual, n_a=n_a, n_b=n_b)
        self._sounds: dict[str, SoundPlayer] = {}
        self._asio_retry_at = 0.0
        self._sup_thread = None
        self._sup_stop = threading.Event()
        self.rate_mode: str | int = rate_mode if rate_mode is not None else "auto"
        self.sample_rate = sample_rate
        self.block = block
        self.exclusive = exclusive  # WASAPI exclusivo: menor latência; o dispositivo fica só do programa
        self.strips: list[Strip] = default_strips(n_hw, n_virtual)
        self.buses: list[Bus] = default_buses(n_a, n_b)
        self._lock = threading.RLock()
        self.running = False
        self._groups: dict[tuple, _Group] = {}
        self._ghost_stop = threading.Event()
        self._ghost_thread: threading.Thread | None = None
        self._asio_dirty = False  # uma abertura ASIO falhou: o driver pode estar preso até reiniciar o PortAudio
        self._srt: dict[str, _StripRT] = {}
        self._brt: dict[str, _BusRT] = {}
        self._rebuild_runtime()
        self.net = NetManager(self, **(net_options or {}))
        self.apps = AppManager(self)

    # ------------------------------------------------------------ estrutura
    def _rebuild_runtime(self) -> None:
        self._srt = {s.id: _StripRT(self.sample_rate, self.block) for s in self.strips}
        self._brt = {b.id: _BusRT() for b in self.buses}

    def strip(self, sid: str) -> Strip:
        for s in self.strips:
            if s.id == sid:
                return s
        raise KeyError(f"strip inexistente: {sid}")

    def bus(self, bid: str) -> Bus:
        for b in self.buses:
            if b.id == bid:
                return b
        raise KeyError(f"bus inexistente: {bid}")

    # ------------------------------------------------------------ parâmetros
    def set_strip(self, sid: str, **kw) -> None:
        s = self.strip(sid)
        if "routes" in kw:
            bad = set(kw["routes"]) - {b.id for b in self.buses}
            if bad:
                raise ValueError(f"rotas inválidas: {sorted(bad)}")
        if kw.get("send_name") == "auto":
            kw["send_name"] = auto_stream_name(s.id)
        s.update(**kw)
        if s.source == "both" and not s.send_name:
            s.send_name = auto_stream_name(s.id)   # nome automático (editável) ao escolher placa + VBAN
        self._srt[sid].eq.set_gains(*s.eq)
        if self.running:
            if {"device", "source", "ch_l", "ch_r"} & kw.keys():
                self._reconcile()
            if {"source", "vban_name", "send_name", "send_host", "send_port"} & kw.keys():
                self.net.sync()
            if {"source", "app_name"} & kw.keys():
                self.apps.retry()
                self.apps.sync()

    def set_bus(self, bid: str, **kw) -> None:
        b = self.bus(bid)
        b.update(**kw)
        if b.target in ("vban", "both") and not b.vban_name:
            b.vban_name = auto_stream_name(b.id)   # nome automático (editável) ao escolher VBAN
        if self.running:
            if {"device", "target", "ch_l", "ch_r", "buf_ms"} & kw.keys():
                self._reconcile()
            if {"target", "vban_name", "vban_host", "vban_port"} & kw.keys():
                self.net.sync()

    # ------------------------------------------------------------ DSP (testável sem áudio)
    def _any_solo(self) -> bool:
        return any(s.solo for s in self.strips)

    def process_strip(self, sid: str, block: np.ndarray) -> np.ndarray:
        """Processa um bloco estéreo float32 (n, 2) do strip e o envia ao ring."""
        s, rt = self.strip(sid), self._srt[sid]
        x = block.astype(np.float32, copy=False)
        if s.noise:
            x = rt.dn.process(x, s.noise)
        elif rt.dn.active:
            rt.dn.reset()
        if s.gate:
            x = rt.gate.process(x, s.gate)
        else:
            rt.gate.reset()
        if s.comp:
            x = rt.comp.process(x, s.comp)
        else:
            rt.comp.reset()
        if s.mono:
            x = to_mono(x)
        x = apply_balance(x, s.pan)
        if not rt.eq.bypassed or any(s.eq):
            rt.eq.set_gains(*s.eq)
            x = rt.eq.process(x)
        silent = s.mute or (self._any_solo() and not s.solo)
        target = 0.0 if silent else db_to_lin(s.gain_db)
        pre = x
        x = ramp_gain(x, rt.last_gain, target)
        rt.last_gain = target
        # mutada: a barra continua mostrando o sinal (a tela a deixa opaca), em vez de apagar
        rt.meter.update(pre * np.float32(db_to_lin(s.gain_db)) if silent else x)
        rt.ring.write(x)
        return x

    # ------------------------------------------------------------ áudios dos macros
    def play_sound(self, key: str, path: str, bus: str, gain_db: float = 0.0, loop: bool = False) -> None:
        if not any(x.id == bus for x in self.strips):
            self.bus(bus)  # valida: saída (ex. B1) ou entrada (o áudio segue as saídas ligadas nela)
        data = load_audio(path, self.sample_rate)
        for k in [k for k, p in self._sounds.items() if not p.playing]:
            self._sounds.pop(k, None)
        old = self._sounds.get(key)
        if old is not None:
            old.stop()
        self._sounds[key] = SoundPlayer(data, bus, gain_db, loop)

    def stop_sound(self, key: str | None = None) -> None:
        for k in ([key] if key is not None else list(self._sounds)):
            p = self._sounds.pop(k, None)
            if p is not None:
                p.stop()

    def sound_playing(self, key: str) -> bool:
        p = self._sounds.get(key)
        return bool(p and p.playing)

    def _source_floor(self, s) -> int | None:
        """Folga mínima do leitor para fontes que chegam em pacotes: rede (256 frames) e programa (10 ms da captura).
        Sem ela, qualquer atraso de uma thread vira um corte no áudio."""
        if s.source == "vban":
            return max(int(self.block * 1.5), 320)
        if s.source == "app":
            return min(max(int(self.block * 1.5), int(self.sample_rate * 0.014)), self.block * 12)   # ~14 ms: um pacote de captura + folga
        return None

    def render_strip(self, sid: str, n: int, tag: str = "net") -> np.ndarray:
        """Áudio já processado de uma entrada (para enviar por VBAN), com leitor próprio de quem consome."""
        srt = self._srt[self.strip(sid).id]
        rkey = f"tx#{tag}"
        reader = srt.readers.get(rkey)
        if reader is None:
            reader = srt.readers[rkey] = srt.ring.reader(block=self.block, min_target=self._source_floor(self.strip(sid)))
        out = reader.read(n)
        for p in list(self._sounds.values()):   # áudio do macro tocado "nesta entrada" também vai junto no envio VBAN dela
            if p.bus_id == sid:
                blk = p.read(n, f"S:{sid}:{tag}")
                out = np.clip(out + blk, -1.0, 1.0)
        return out

    def render_bus(self, bid: str, n: int, tag: str = "dev") -> np.ndarray:
        """Soma os strips roteados ao bus e devolve (n, 2) float32.

        tag identifica quem consome (placa de som ou rede): cada um tem seus próprios leitores dos rings, para
        que uma saída ligada à placa E ao VBAN entregue o áudio inteiro aos dois."""
        b, rt = self.bus(bid), self._brt[bid]
        out = np.zeros((n, 2), dtype=np.float32)
        for s in self.strips:
            if bid not in s.routes:
                continue
            srt = self._srt[s.id]
            rkey = bid if tag == "dev" else f"{bid}#{tag}"
            reader = srt.readers.get(rkey)
            if reader is None:
                # fontes de rede chegam em pacotes de 256 frames: o piso de folga precisa comportar um pacote
                floor = self._source_floor(s)
                reader = srt.readers[rkey] = srt.ring.reader(block=self.block, min_target=floor)
            out += reader.read(n)
        target = 0.0 if b.mute else db_to_lin(b.gain_db)
        shown = out * np.float32(db_to_lin(b.gain_db)) if b.mute else None   # mutada: barra mostra o sinal, opaca
        out = ramp_gain(out, rt.gains.get(tag, target), target)
        rt.gains[tag] = target
        # áudios dos macros entram depois do fader da saída: sem ganho, EQ, denoiser etc. do programa (só o mute da saída vale)
        srt_routes = {s.id: s.routes for s in self.strips}
        if not b.mute:
            for p in list(self._sounds.values()):
                if p.bus_id == bid or (p.bus_id in srt_routes and bid in srt_routes[p.bus_id]):
                    blk = p.read(n, f"{bid}:{tag}")   # posição própria por saída: tocar em 2 saídas não acelera
                    out = out + blk
                    if p.bus_id in self._srt:
                        self._srt[p.bus_id].meter.update(blk)   # a barra da entrada mostra o áudio do macro
        rt.clipped = bool(np.abs(out).max(initial=0.0) > 1.0)
        np.clip(out, -1.0, 1.0, out=out)
        rt.meter.update(out if shown is None else np.clip(shown, -1.0, 1.0))
        return out

    # ------------------------------------------------------------ streams
    def _migrate_device(self, item, kind: str) -> None:
        """Dispositivo salvo numa API que não é mais oferecida (WDM-KS): passa para a equivalente."""
        if item.device and item.device != dev_backend.DEFAULT_KEY and dev_backend.available():
            found = dev_backend.resolve(item.device, kind)
            if found is not None and found["key"] != item.device:
                item.device = found["key"]

    def _plan(self) -> dict[tuple, dict]:
        """Quais streams precisam existir: {chave: especificação}."""
        ins: dict[int, dict] = {}
        outs: dict[int, dict] = {}
        for rt in (*self._srt.values(), *self._brt.values()):
            rt.status = "idle"

        def place(table, item, rt, kind):
            if (isinstance(item, Strip) and item.source not in ("device", "both")) or \
                    (isinstance(item, Bus) and item.target not in ("device", "both")):
                return
            self._migrate_device(item, kind)
            key = item.device
            if not key:
                return
            if not dev_backend.available():
                rt.status = f"erro: PortAudio indisponível ({dev_backend.IMPORT_ERROR})"
                return
            dev = dev_backend.resolve(key, kind)
            if dev is None:
                rt.status = "erro: dispositivo não encontrado"
                return
            try:
                pair = dev_backend.channel_pair(item.ch_l, item.ch_r, dev["channels"])
            except ValueError as exc:
                rt.status = f"erro: {exc}"
                return
            g = table.setdefault(dev["index"], {"dev": dev, "members": []})
            g["members"].append((item.id, pair))
            if (kind == "inputs" and isinstance(item, Strip) and item.ch_l == 0 and item.ch_r == 0
                    and dev["hostapi"] == "ASIO" and dev["channels"] > 2):
                # canais "auto" em ASIO com várias entradas (ex.: ASIO4ALL com vários dispositivos ligados):
                # abre todas e usa o que tiver sinal
                g.setdefault("scan", {})[item.id] = list(range(1, min(dev["channels"], 8) + 1))

        for s in self.strips:
            place(ins, s, self._srt[s.id], "inputs")
        for b in self.buses:
            place(outs, b, self._brt[b.id], "outputs")

        plan: dict[tuple, dict] = {}
        for idx, g in ins.items():
            dev = g["dev"]
            mate = next((o for o in outs.values() if dev["hostapi"] == "ASIO" and o["dev"]["hostapi"] == "ASIO"
                         and o["dev"]["name"] == dev["name"]), None)
            if mate is not None:  # ASIO: a mesma placa tem entrada e saída em uso -> duplex
                outs = {k: v for k, v in outs.items() if v is not mate}
                plan[("duplex", idx, mate["dev"]["index"])] = {
                    "kind": "duplex", "din": dev, "dout": mate["dev"], "ins": g["members"], "outs": mate["members"],
                    "scan": g.get("scan", {})}
            else:
                plan[("in", idx)] = {"kind": "in", "dev": dev, "ins": g["members"], "outs": [], "scan": g.get("scan", {})}
        for idx, g in outs.items():
            plan[("out", idx)] = {"kind": "out", "dev": g["dev"], "ins": [], "outs": g["members"],
                                  "buf_ms": max((self.bus(bid).buf_ms for bid, _ in g["members"]), default=0)}
        return plan

    @staticmethod
    def _signature(key: tuple, spec: dict, block: int, rate: int, exclusive: bool) -> tuple:
        return (key, tuple(spec["ins"]), tuple(spec["outs"]), block, rate, exclusive, spec.get("buf_ms", 0))

    def _make_callback(self, spec: dict):
        """Callback único do stream: distribui canais de entrada e soma as saídas."""
        din, dout = spec.get("din") or spec.get("dev"), spec.get("dout") or spec.get("dev")
        in_cols = sorted({c for _, p in spec["ins"] for c in p} | {c for v in spec.get("scan", {}).values() for c in v})
        out_cols = sorted({c for _, p in spec["outs"] for c in p})
        in_pos = dict(zip(in_cols, dev_backend.stream_layout(din, in_cols)[1])) if in_cols else {}
        out_pos = dict(zip(out_cols, dev_backend.stream_layout(dout, out_cols)[1])) if out_cols else {}
        ins = [(sid, in_pos[l], in_pos[r]) for sid, (l, r) in spec["ins"]]
        # microfone que só tem sinal num dos lados (ex.: ASIO4ALL canal 2): espelha no outro, se o canal é "padrão"
        auto = {sid for sid, _ in spec["ins"] if self.strip(sid).ch_l == 0 and self.strip(sid).ch_r == 0}
        outs = [(bid, out_pos[l], out_pos[r], l == r) for bid, (l, r) in spec["outs"]]
        scan = {sid: [(c, in_pos[c]) for c in cols] for sid, cols in spec.get("scan", {}).items()}
        scan_state: dict = {sid: {"cur": None, "t": 0.0} for sid in scan}

        def do_in(indata):
            x = np.asarray(indata, dtype=np.float32)
            now = time.monotonic()
            for sid, li, ri in ins:
                if sid in scan:
                    li, ri = self._scan_pick(sid, x, li, ri, scan[sid], scan_state[sid], now)
                blk = np.stack((x[:, li], x[:, ri]), axis=1)
                if sid in auto and li != ri:
                    pl, pr = float(np.abs(blk[:, 0]).max(initial=0.0)), float(np.abs(blk[:, 1]).max(initial=0.0))
                    if pl > 1e-6 and pr <= 1e-6:
                        blk[:, 1] = blk[:, 0]
                    elif pr > 1e-6 and pl <= 1e-6:
                        blk[:, 0] = blk[:, 1]
                rt = self._srt.get(sid)
                if rt is not None:
                    rt.calls += 1
                    if float(np.abs(blk).max(initial=0.0)) > 1e-6:  # microfone vivo nunca é zero absoluto
                        rt.last_signal = now
                self.process_strip(sid, blk)

        def do_out(outdata, frames):
            outdata[:] = 0.0
            for bid, li, ri, mono in outs:
                brt = self._brt.get(bid)
                if brt is not None:
                    brt.calls += 1
                y = self.render_bus(bid, frames)
                if mono:
                    outdata[:, li] += y.mean(axis=1)
                else:
                    outdata[:, li] += y[:, 0]
                    outdata[:, ri] += y[:, 1]
            np.clip(outdata, -1.0, 1.0, out=outdata)

        in_rts = [self._srt[sid] for sid, _ in spec["ins"]]
        out_rts = [self._brt[bid] for bid, _ in spec["outs"]]

        def count(status) -> None:
            """O Windows/driver avisa quando a placa perdeu amostras: é a prova de que o picote veio do nosso lado."""
            now = time.monotonic()
            # o primeiro segundo depois de abrir é ruído de partida do driver (HDMI/DirectSound marcam dezenas de
            # "faltou áudio" enquanto o fluxo estabiliza): só conta o que acontece depois
            if status.input_overflow:
                for rt in in_rts:
                    if now - rt.opened_at > WARMUP_S:
                        rt.xruns += 1
            if status.output_underflow:
                for rt in out_rts:
                    if now - rt.opened_at > WARMUP_S:
                        rt.xruns += 1

        if spec["kind"] == "in":
            def in_cb(indata, frames, t, status):  # noqa: ARG001
                boost_thread()
                if status:
                    count(status)
                do_in(indata)
            return in_cb
        if spec["kind"] == "out":
            def out_cb(outdata, frames, t, status):  # noqa: ARG001
                boost_thread()
                if status:
                    count(status)
                do_out(outdata, frames)
            return out_cb

        def duplex(indata, outdata, frames, t, status):  # noqa: ARG001
            boost_thread()
            if status:
                count(status)
            do_in(indata)
            do_out(outdata, frames)
        return duplex

    def _scan_pick(self, sid, x, li, ri, chans, st, now):
        """Entrada "auto" em ASIO: fica no par padrão (1/2) se ele tem sinal; senão usa o canal que tem."""
        def live(pos):
            return float(np.abs(x[:, pos]).max(initial=0.0)) > 1e-6
        if live(li) or live(ri):
            st["cur"], st["t"] = None, now
            self._srt[sid].scan_ch = 0
            return li, ri
        cur = st["cur"]
        if cur is not None and live(cur[1]):
            st["t"] = now
            return cur[1], cur[1]
        if cur is not None and now - st["t"] < 3.0:   # silêncio curto: mantém o canal escolhido
            return cur[1], cur[1]
        for ch, pos in chans:
            if live(pos):
                st["cur"], st["t"] = (ch, pos), now
                self._srt[sid].scan_ch = ch
                return pos, pos
        return li, ri

    def _set_status(self, spec: dict, status: str, opened: bool = False) -> None:
        now = time.monotonic()
        for sid, _ in spec["ins"]:
            rt = self._srt[sid]
            rt.status = status
            if opened:
                rt.calls, rt.last_signal, rt.opened_at, rt.xruns = 0, 0.0, now, 0
        for bid, _ in spec["outs"]:
            rt = self._brt[bid]
            rt.status = status
            if opened:
                rt.calls, rt.opened_at, rt.xruns = 0, now, 0

    def _alternates(self, dev: dict, kind: str) -> list[dict]:
        """Mesmo dispositivo (mesmo nome) em outras APIs, da melhor para a pior, para tentar se a escolhida falhar."""
        pre = dev["name"][:28].lower()
        return [d for d in dev_backend.list_devices()[kind]
                if d["index"] != dev["index"] and d["hostapi"] != "ASIO" and d["name"][:28].lower() == pre]

    def _open_group(self, g: _Group) -> None:
        spec = g.spec
        in_cols = sorted({c for _, p in spec["ins"] for c in p} | {c for v in spec.get("scan", {}).values() for c in v})
        out_cols = sorted({c for _, p in spec["outs"] for c in p})
        tried: list[str] = []
        first_exc: Exception | None = None
        cands = [spec.get("dev")]
        if spec["kind"] in ("in", "out") and spec["dev"]["hostapi"] != "ASIO":
            try:
                cands += self._alternates(spec["dev"], "inputs" if spec["kind"] == "in" else "outputs")
            except Exception:  # noqa: BLE001
                pass
        status = None
        for n, dev in enumerate(cands):
            try:
                if spec["kind"] == "duplex":
                    cb = self._make_callback(spec)
                    g.stream, g.mode = dev_backend.open_duplex(
                        spec["din"], spec["dout"], self.sample_rate, self.block, cb, in_cols, out_cols, self.exclusive)
                    used = spec["din"]
                else:
                    sp = dict(spec, dev=dev)
                    if n:   # outra API do mesmo dispositivo: os canais pedidos precisam existir nela
                        cols = in_cols if spec["kind"] == "in" else out_cols
                        if max(cols) > dev["channels"]:
                            continue
                    cb = self._make_callback(sp)
                    if spec["kind"] == "in":
                        g.stream, g.mode = dev_backend.open_input(dev, self.sample_rate, self.block, cb, in_cols, self.exclusive)
                    else:
                        g.stream, g.mode = dev_backend.open_output(dev, self.sample_rate, self.block, cb, out_cols,
                                                                   self.exclusive, spec.get("buf_ms", 0))
                    used = dev
                g.stream.start()
                note = g.mode
                if n:
                    note = (note + " · " if note else "") + f"usando {used['hostapi']} (a escolhida falhou)"
                status = "ok" + (f" · {note}" if note else "")
                self._used_label(spec, used)
                break
            except Exception as exc:  # noqa: BLE001
                g.close()
                first_exc = first_exc or exc
                tried.append(f"{dev['hostapi']} #{dev['index']}" if dev else "?")
        if status is None:
            if first_exc is None:
                first_exc = RuntimeError("nenhuma API do dispositivo aceitou os canais pedidos")
            is_asio = any(d is not None and d["hostapi"] == "ASIO"
                          for d in (spec.get("dev"), spec.get("din"), spec.get("dout")))
            if is_asio:
                self._asio_dirty = True
            status = f"erro: {dev_backend.friendly_error(first_exc, is_asio, (cands[0] or {}).get('hostapi'))}"
            if len(tried) > 1:
                status += f" [tentei: {', '.join(tried)}]"
        self._set_status(spec, status, opened=status.startswith("ok"))

    def _used_label(self, spec: dict, dev: dict) -> None:
        label = f"{dev['name']} [{dev['hostapi']}] #{dev['index']}"
        for sid, _ in spec["ins"]:
            self._srt[sid].used = label
        for bid, _ in spec["outs"]:
            self._brt[bid].used = label

    def _reconcile(self) -> None:
        """Abre/fecha só os streams que mudaram; os que continuam iguais não são interrompidos."""
        with self._lock:
            if self._asio_dirty:
                # falha anterior de ASIO: fecha tudo e reinicia o PortAudio para soltar o driver
                self._close_all()
                dev_backend.reset_portaudio()
                self._asio_dirty = False
            plan = self._plan()
            want = self._desired_rate(plan)
            if want != self.sample_rate:
                self._change_rate(want)
                plan = self._plan()
            wanted = {k: self._signature(k, v, self.block, self.sample_rate, self.exclusive)
                      for k, v in plan.items()}
            for k in list(self._groups):
                if k not in wanted or self._groups[k].sig != wanted[k]:
                    self._groups.pop(k).close()
            for k, spec in plan.items():
                g = self._groups.get(k)
                if g is not None and g.stream is not None:
                    self._set_status(spec, "ok" + (f" · {g.mode}" if g.mode else ""))
                    continue
                g = self._groups[k] = _Group(wanted[k], spec)
                self._open_group(g)

    def _desired_rate(self, plan: dict) -> int:
        if self.rate_mode != "auto":
            return int(self.rate_mode)
        for spec in plan.values():
            for d in (spec.get("dev"), spec.get("din"), spec.get("dout")):
                if d is not None and d["hostapi"] == "ASIO" and d.get("rate"):
                    return int(d["rate"])  # o driver ASIO manda na taxa (ASIO4ALL costuma estar em 44100)
        return DEFAULT_RATE

    def _change_rate(self, rate: int) -> None:
        for g in self._groups.values():
            g.close()
        self._groups.clear()
        self.sample_rate = rate
        self._rebuild_runtime()
        for s in self.strips:
            self._srt[s.id].eq.set_gains(*s.eq)

    def _supervise(self) -> bool:
        """Reabre sozinho (a cada ~5 s) o que falhou ou morreu, ex.: headset sem fio que desligou e voltou.

        ASIO fica de fora: reabrir o driver sem o usuário pedir pode derrubar o que está funcionando.
        """
        with self._lock:
            if not self.running:
                return False
            redo = False
            for k, g in list(self._groups.items()):
                devs = [d for d in (g.spec.get("dev"), g.spec.get("din"), g.spec.get("dout")) if d is not None]
                if any(d["hostapi"] == "ASIO" for d in devs):
                    # ASIO funcionando fica quieto; só tenta de novo o que falhou, e com calma (a cada ~15 s)
                    if g.stream is None and time.monotonic() >= self._asio_retry_at:
                        self._asio_retry_at = time.monotonic() + 15.0
                        redo = True
                    continue
                if g.stream is None:
                    redo = True
                elif getattr(g.stream, "active", True) is False:
                    self._groups.pop(k).close()
                    redo = True
            if redo:
                self._reconcile()
            return redo

    def _supervise_loop(self) -> None:
        while not self._sup_stop.wait(5.0):
            try:
                self._supervise()
            except Exception:  # noqa: BLE001
                pass

    def _ghost_loop(self) -> None:
        """Saídas sem dispositivo: o áudio chega nelas (medidor, mute, fader) mas não vai para o Windows.

        Um relógio próprio puxa o áudio dos strips ativos roteados a elas e descarta o resultado.
        """
        boost_thread()
        # Estas saídas só alimentam medidor/mute: não precisam responder a cada bloco (2,7 ms). Processa ~10 ms de uma vez,
        # o que corta as contas de roteamento e a troca de threads por 4x sem mudar o áudio que o usuário ouve.
        chunk = self.block * max(1, -(-int(self.sample_rate * 0.010) // self.block))
        period = chunk / self.sample_rate
        nxt = time.perf_counter()
        while not self._ghost_stop.wait(max(0.0, nxt - time.perf_counter())):
            nxt += period
            if nxt < time.perf_counter() - 0.5:
                nxt = time.perf_counter()
            try:
                strips = self.strips
                live = {s.id for s in strips if s.source in ("device", "both") and self._srt[s.id].status.startswith("ok")}
                live |= {s.id for s in strips if s.source == "app" and self.apps.live(s.id)}
                rx = self.net.rx
                if rx is not None:   # entradas VBAN com pacotes chegando também alimentam as saídas sem dispositivo
                    now = time.monotonic()
                    live |= {s.id for s in strips if s.source == "vban" and s.vban_name
                             and now - rx.last_seen.get(s.vban_name, -99.0) < 2.0}
                if not live:
                    continue
                routed = {r for s in strips if s.id in live for r in s.routes}
                for b in self.buses:
                    if b.id in routed and b.target in ("device", "both") and not b.device and self._brt[b.id].status == "idle":
                        self.render_bus(b.id, chunk)
            except Exception:  # noqa: BLE001
                pass

    def _ghost_start(self) -> None:
        if os.environ.get("FBT_NO_GHOST"):   # testes que tocam o papel da placa de som puxam as saídas à mão
            return
        if self._ghost_thread is None or not self._ghost_thread.is_alive():
            self._ghost_stop.clear()
            self._ghost_thread = threading.Thread(target=self._ghost_loop, name="fbt-ghost", daemon=True)
            self._ghost_thread.start()

    def _ghost_halt(self) -> None:
        self._ghost_stop.set()
        t = self._ghost_thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)
        self._ghost_thread = None

    def _close_all(self) -> None:
        for g in self._groups.values():
            g.close()
        self._groups.clear()

    def set_options(self, block: int | None = None, exclusive: bool | None = None,
                    rate: str | int | None = None) -> None:
        """Muda a latência (tamanho do bloco) e/ou o WASAPI exclusivo. Reinicia o áudio se estiver ligado."""
        if block is not None and block not in LATENCY_BLOCKS:
            raise ValueError(f"bloco deve ser um de {LATENCY_BLOCKS}")
        if rate is not None and rate != "auto":
            rate = int(rate)
            if rate not in RATES:
                raise ValueError(f"taxa deve ser 'auto' ou um de {RATES}")
        with self._lock:
            was = self.running
            if was:
                self.stop()
            if block is not None and block != self.block:
                self.block = block
                self._rebuild_runtime()
                for s in self.strips:
                    self._srt[s.id].eq.set_gains(*s.eq)
            if exclusive is not None:
                self.exclusive = bool(exclusive)
            if rate is not None and rate != self.rate_mode:
                self.rate_mode = rate
                if rate != "auto" and rate != self.sample_rate:
                    self.sample_rate = rate
                    self._rebuild_runtime()
                    for s in self.strips:
                        self._srt[s.id].eq.set_gains(*s.eq)
            if was:
                self.start()

    def start(self) -> None:
        with self._lock:
            self.running = True
            self._reconcile()
            self.net.sync()
            self.apps.sync()
            self._ghost_start()
            if os.environ.get("FBT_NO_SUPERVISE") != "1" and (self._sup_thread is None or not self._sup_thread.is_alive()):
                self._sup_stop = threading.Event()
                self._sup_thread = threading.Thread(target=self._supervise_loop, name="fbt-supervise", daemon=True)
                self._sup_thread.start()

    def stop(self) -> None:
        self._sup_stop.set()
        self.stop_sound()
        with self._lock:
            self.running = False
            self._ghost_halt()
            self.net.stop()
            self.apps.stop()
            had_asio = self._asio_dirty or any(
                d is not None and d["hostapi"] == "ASIO"
                for g in self._groups.values() for d in (g.spec.get("dev"), g.spec.get("din"), g.spec.get("dout")))
            self._close_all()
            if had_asio:
                dev_backend.reset_portaudio()
                self._asio_dirty = False
            for rt in (*self._srt.values(), *self._brt.values()):
                rt.status = "idle"
                rt.meter.reset()

    # ------------------------------------------------------------ leitura de estado
    def buffer_stats(self) -> dict:
        readers = [r for rt in self._srt.values() for r in list(rt.readers.values())]
        target = max((r.target for r in readers if r.primed), default=int(self.block * 1.5))
        rx = getattr(self.net, "rx", None)
        return {
            "xruns": sum(rt.xruns for rt in (*self._srt.values(), *self._brt.values())),
            "underruns": sum(r.underruns for r in readers),
            "drops": sum(r.drops for r in readers),
            # 1 bloco de entrada + folga do buffer adaptativo + 1 bloco de saída (aproximado)
            "latency_ms": round((self.block * 2 + target) * 1000.0 / self.sample_rate, 1),
            "vban": {k: dict(v) for k, v in (rx.stats.items() if rx is not None else [])},
        }

    def _status(self, item) -> str:
        st = self._status_core(item)
        if isinstance(item, Strip) and (item.source == "both" or (item.source == "app" and item.send_name)) and self.running:
            tx = self.net.senders.get("S:" + item.id)
            st += f" · VBAN: {tx.status if tx is not None else 'iniciando'}"
        return st

    def _status_core(self, item) -> str:
        if isinstance(item, Strip):
            if item.source == "vban":
                return self.net.strip_status(item)
            if item.source == "app":
                return self.apps.status(item)
            rt = self._srt[item.id]
            st = rt.status
            if st.startswith("ok") and self.running and rt.scan_ch:
                st += f" · sinal detectado no canal {rt.scan_ch}"
            if st.startswith("ok") and self.running:
                age = time.monotonic() - rt.opened_at
                if age > 2.5 and rt.calls == 0:
                    return st + " · o dispositivo não está entregando áudio"
                if age > 4.0 and rt.last_signal < rt.opened_at:
                    return (st + " · sem sinal (silêncio absoluto): confira o dispositivo escolhido, o canal L/R e, no "
                            "Windows, Configurações > Privacidade > Microfone > apps da área de trabalho")
            if st.startswith("ok") and rt.xruns:
                st += f" · falhas da placa: {rt.xruns}"
            return st
        rt = self._brt[item.id]
        if item.target == "vban":
            return self.net.bus_status(item)
        if self.running and not item.device and rt.status == "idle":
            st = "ok · nenhum dispositivo (não sai para o Windows)"
        elif rt.status.startswith("ok") and self.running and time.monotonic() - rt.opened_at > 2.5 and rt.calls == 0:
            st = rt.status + " · o dispositivo não está pedindo áudio"
        else:
            st = rt.status
        if st.startswith("ok") and rt.xruns:
            st += f" · falhas da placa: {rt.xruns}"
        if item.target == "both":
            return f"{st} · VBAN {self.net.bus_status(item)}"
        return st

    def io_stats(self) -> dict:
        """Contadores por entrada/saída (para o diagnóstico)."""
        now = time.monotonic()
        return {
            "strips": {s.id: {"device": s.device, "source": s.source, "calls": self._srt[s.id].calls, "xruns": self._srt[s.id].xruns,
                              "signal_age_s": None if not self._srt[s.id].last_signal else round(now - self._srt[s.id].last_signal, 1),
                              "using": self._srt[s.id].used, "scan_channel": self._srt[s.id].scan_ch, "status": self._srt[s.id].status}
                      for s in self.strips if s.device or s.source == "vban"},
            "buses": {b.id: {"device": b.device, "target": b.target, "calls": self._brt[b.id].calls, "xruns": self._brt[b.id].xruns, "buf_ms": b.buf_ms,
                             "using": self._brt[b.id].used, "status": self._brt[b.id].status} for b in self.buses
                      if b.device or b.target in ("vban", "both")},
            "block": self.block, "sample_rate": self.sample_rate, "exclusive": self.exclusive,
        }

    def statuses(self) -> dict:
        return {"strips": {s.id: self._status(s) for s in self.strips},
                "buses": {b.id: self._status(b) for b in self.buses}}

    def meters(self) -> dict:
        def lv(m):
            return [round(lin_to_db(v), 1) for v in m.level]
        for rt in (*self._srt.values(), *self._brt.values()):
            rt.meter.level = [v * 0.92 for v in rt.meter.level]  # queda também sem blocos chegando
        return {
            "strips": {sid: lv(rt.meter) for sid, rt in self._srt.items()},
            "buses": {bid: {"db": lv(rt.meter), "clip": rt.clipped} for bid, rt in self._brt.items()},
            "muted": {s.id: bool(s.mute or (self._any_solo() and not s.solo)) for s in self.strips} | {b.id: bool(b.mute) for b in self.buses},
            "status": self.statuses(),
        }

    def state(self) -> dict:
        return {
            "version": CONFIG_VERSION,
            "sample_rate": self.sample_rate,
            "block": self.block,
            "exclusive": self.exclusive,
            "rate_mode": self.rate_mode,
            "rates": list(RATES),
            "latency_blocks": list(LATENCY_BLOCKS),
            "stats": self.buffer_stats(),
            "running": self.running,
            "strips": [{**s.to_dict(), "status": self._status(s), "port_active": self.net.active_port("S:" + s.id)} for s in self.strips],
            "buses": [{**b.to_dict(), "status": self._status(b), "port_active": self.net.active_port(b.id)} for b in self.buses],
        }

    # ------------------------------------------------------------ persistência
    def to_config(self) -> dict:
        return {
            "version": CONFIG_VERSION,
            "sample_rate": self.sample_rate,
            "block": self.block,
            "exclusive": self.exclusive,
            "rate_mode": self.rate_mode,
            "strips": [s.to_dict() for s in self.strips],
            "buses": [b.to_dict() for b in self.buses],
        }

    def reset_config(self) -> None:
        """Volta tudo ao padrão de fábrica (entradas, saídas, latência, taxa, exclusivo); o áudio fica desligado."""
        f = self._factory
        with self._lock:
            if self.running:
                self.stop()
            self.sample_rate, self.block = f["sample_rate"], f["block"]
            self.rate_mode, self.exclusive = "auto", False
            self.strips = default_strips(f["n_hw"], f["n_virtual"])
            self.buses = default_buses(f["n_a"], f["n_b"])
            self._rebuild_runtime()
            for s in self.strips:
                self._srt[s.id].eq.set_gains(*s.eq)

    def load_config(self, cfg: dict) -> None:
        if cfg.get("version") != CONFIG_VERSION:
            raise ValueError(f"versão de configuração não suportada: {cfg.get('version')}")
        was_running = self.running
        if was_running:
            self.stop()
        with self._lock:
            self.sample_rate = int(cfg.get("sample_rate", self.sample_rate))
            blk = int(cfg.get("block", self.block))
            self.block = blk if blk in LATENCY_BLOCKS else self.block
            self.exclusive = bool(cfg.get("exclusive", self.exclusive))
            rm = cfg.get("rate_mode", self.rate_mode)
            self.rate_mode = "auto" if rm == "auto" else (int(rm) if int(rm) in RATES else "auto")
            if self.rate_mode != "auto":
                self.sample_rate = self.rate_mode
            self.strips = [self._strip_from(d) for d in cfg["strips"]]
            self.buses = [self._bus_from(d) for d in cfg["buses"]]
            self._rebuild_runtime()
            for s in self.strips:
                self._srt[s.id].eq.set_gains(*s.eq)
        if was_running:
            self.start()

    @staticmethod
    def _strip_from(d: dict) -> Strip:
        s = Strip(id=d["id"], label=d.get("label", d["id"]), kind=d.get("kind", "hw"))
        s.update(**{k: d[k] for k in Strip.EDITABLE if k in d and k != "send_host"})   # destino sempre automático
        if s.send_port == 6980:
            s.send_port = 0   # configs antigas: 6980 era o padrão, agora é "automática"
        return s

    @staticmethod
    def _bus_from(d: dict) -> Bus:
        b = Bus(id=d["id"], label=d.get("label", d["id"]), kind=d.get("kind", "hw"))
        b.update(**{k: d[k] for k in Bus.EDITABLE if k in d and k != "vban_host"})   # destino sempre automático
        if b.vban_port == 6980:
            b.vban_port = 0   # configs antigas: 6980 era o padrão, agora é "automática"
        return b

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_config(), indent=2, ensure_ascii=False), encoding="utf-8")

    def load(self, path: str | Path) -> None:
        self.load_config(json.loads(Path(path).read_text(encoding="utf-8")))
