"""VBAN (áudio por UDP) e descoberta automática de PCs pelo nome do stream.

O protocolo VBAN é aberto (especificação publicada pela VB-Audio). Aqui: cabeçalho de 28 bytes
('VBAN', formato/taxa, amostras, canais, tipo de dado, nome do stream com 16 bytes, contador), PCM de
8/16/24/32 bits inteiro e 32/64 bits float, porta padrão 6980. Compatibilidade com outros programas VBAN
segue a especificação, mas não foi testada contra eles.

A DESCOBERTA é do FBT Meeter (não faz parte do VBAN): cada instância com uma entrada VBAN ativa anuncia por
broadcast UDP (porta 6981) "estou ouvindo o stream X". Uma saída VBAN sem IP configurado procura o stream
pelo nome e descobre o IP sozinha.
"""

from __future__ import annotations

import json
import os
import functools
import socket
import struct
import sys
import threading
import time

import numpy as np

from .realtime import boost_thread
from .model import valid_stream_name

VBAN_PORT = 6980
DISCOVERY_PORT = 6981
PACKET_FRAMES = 256
SR_TABLE = [6000, 12000, 24000, 48000, 96000, 192000, 384000, 8000, 16000, 32000, 64000, 128000, 256000,
            512000, 11025, 22050, 44100, 88200, 176400, 352800, 705600]
_BYTES = {0: 1, 1: 2, 2: 3, 3: 4, 4: 4, 5: 8}  # 0 u8, 1 i16, 2 i24, 3 i32, 4 f32, 5 f64


# ------------------------------------------------------------------ protocolo
@functools.lru_cache(maxsize=64)
def _name_ok(name: str) -> bool:     # o nome não muda entre pacotes: valida uma vez só
    return bool(valid_stream_name(name))


def encode_packet(name: str, sample_rate: int, counter: int, samples: np.ndarray) -> bytes:
    """samples: (n, canais) float32 em [-1, 1] -> pacote VBAN com PCM int16."""
    if sample_rate not in SR_TABLE:
        raise ValueError(f"taxa não suportada pelo VBAN: {sample_rate}")
    n, ch = samples.shape
    if not 1 <= n <= 256 or not 1 <= ch <= 256:
        raise ValueError("pacote VBAN: 1..256 amostras e 1..256 canais")
    if not _name_ok(name):
        raise ValueError("nome do stream inválido")
    pcm = np.clip(np.rint(samples * 32767.0), -32768, 32767).astype("<i2").tobytes()
    head = b"VBAN" + bytes([SR_TABLE.index(sample_rate), n - 1, ch - 1, 1])
    head += name.encode("ascii").ljust(16, b"\0") + struct.pack("<I", counter & 0xFFFFFFFF)
    return head + pcm


def decode_packet(data: bytes):
    """-> (nome, taxa, contador, amostras float32 (n, canais)) ou None se não for áudio VBAN válido."""
    if len(data) < 28 or data[:4] != b"VBAN":
        return None
    if data[4] >> 5 != 0:  # só sub-protocolo de áudio
        return None
    sr_idx = data[4] & 0x1F
    if sr_idx >= len(SR_TABLE):
        return None
    n, ch, fmt = data[5] + 1, data[6] + 1, data[7] & 0x07
    if data[7] & 0xF0 or fmt not in _BYTES:  # só codec PCM
        return None
    body = data[28:]
    size = _BYTES[fmt]
    if len(body) < n * ch * size:
        return None
    body = body[: n * ch * size]
    if fmt == 0:
        x = (np.frombuffer(body, np.uint8).astype(np.float32) - 128.0) / 128.0
    elif fmt == 1:
        x = np.frombuffer(body, "<i2").astype(np.float32) / 32768.0
    elif fmt == 2:
        b = np.frombuffer(body, np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        v = np.where(v >= 1 << 23, v - (1 << 24), v)
        x = v.astype(np.float32) / 8388608.0
    elif fmt == 3:
        x = np.frombuffer(body, "<i4").astype(np.float32) / 2147483648.0
    elif fmt == 4:
        x = np.frombuffer(body, "<f4").astype(np.float32)
    else:
        x = np.frombuffer(body, "<f8").astype(np.float32)
    name = data[8:24].split(b"\0", 1)[0].decode("ascii", "replace")
    counter = struct.unpack("<I", data[24:28])[0]
    return name, SR_TABLE[sr_idx], counter, np.nan_to_num(x.reshape(n, ch))


def to_stereo(x: np.ndarray) -> np.ndarray:
    if x.shape[1] == 1:
        return np.repeat(x, 2, axis=1)
    return x[:, :2]


class LinearResampler:
    """Reamostragem linear contínua entre blocos (mantém fase e última amostra)."""

    def __init__(self, src: int, dst: int) -> None:
        self.src, self.dst = src, dst
        self.step = src / dst
        self.pos = 0.0
        self.prev = np.zeros((1, 2), dtype=np.float32)

    def process(self, x: np.ndarray) -> np.ndarray:
        n = len(x)
        if n == 0:
            return x
        ext = np.concatenate((self.prev, x))
        count = int(np.ceil((n - self.pos) / self.step))
        if count <= 0:
            self.pos -= n
            self.prev = x[-1:].copy()
            return np.zeros((0, 2), dtype=np.float32)
        p = self.pos + np.arange(count) * self.step
        i0 = np.floor(p).astype(np.int64)
        fr = (p - i0).astype(np.float32)[:, None]
        out = ext[i0] * (1 - fr) + ext[i0 + 1] * fr
        self.pos = float(p[-1] + self.step - n)
        self.prev = x[-1:].copy()
        return out.astype(np.float32)


# ------------------------------------------------------------------ descoberta
class Discovery:
    """Anuncia os streams que esta instância escuta e aprende quem escuta o quê na rede local."""

    TTL = 6.0

    def __init__(self, port: int = DISCOVERY_PORT, broadcast: str = "255.255.255.255",
                 interval: float = 1.5, dest_port: int | None = None) -> None:
        self.port, self.broadcast, self.interval = port, broadcast, interval
        self.dest_port = dest_port  # porta para onde anunciar (padrão: a mesma em que escuta)
        self.host = socket.gethostname()
        self.uid = os.urandom(4).hex()   # distingue duas instâncias no mesmo PC/IP
        self.streams: list[str] = []
        self.sends: list[str] = []       # streams que este PC está enviando (anunciados para a lista dos receptores)
        self.rx_port: int | None = None  # porta VBAN em que este PC escuta (anunciada aos outros)
        self._peers: dict[tuple[str, str], dict] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._threads: list[threading.Thread] = []
        self.error: str | None = None

    def set_sends(self, names: list[str]) -> None:
        self.sends = sorted(set(names))

    def set_streams(self, names: list[str], rx_port: int | None = None) -> None:
        self.streams = sorted(set(names))
        self.rx_port = rx_port

    def start(self) -> str | None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind(("0.0.0.0", self.port))
        except OSError as exc:
            s.close()
            self.error = f"descoberta indisponível ({exc})"
            return self.error
        s.settimeout(0.3)
        self.port = s.getsockname()[1]
        self._sock = s
        for fn in (self._listen, self._announce):
            t = threading.Thread(target=fn, name=f"fbt-discovery-{fn.__name__}", daemon=True)
            t.start()
            self._threads.append(t)
        return None

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2)
        if self._sock:
            self._sock.close()
            self._sock = None

    def _announce(self) -> None:
        while not self._stop.is_set():
            if self.streams or self.sends:
                msg = json.dumps({"app": "fbtmeeter", "v": 1, "host": self.host, "streams": self.streams,
                                  "sends": self.sends, "vban_port": self.rx_port, "id": self.uid}).encode()
                try:
                    self._sock.sendto(msg, (self.broadcast, self.dest_port or self.port))
                except OSError:
                    pass
            self._stop.wait(self.interval)

    def _listen(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                d = json.loads(data.decode("utf-8"))
                if d.get("app") != "fbtmeeter":
                    continue
                raw = d.get("streams", [])
                if not isinstance(raw, list):
                    continue
                streams = [s for s in raw if isinstance(s, str) and valid_stream_name(s)]
                rs = d.get("sends", [])
                sends = [s for s in rs if isinstance(s, str) and valid_stream_name(s)] if isinstance(rs, list) else []
                host = str(d.get("host", ""))[:64]
                uid = str(d.get("id", ""))[:16]
                if uid and uid == self.uid:
                    continue   # o próprio anúncio (broadcast volta para quem enviou)
                vp = d.get("vban_port")
                vp = vp if isinstance(vp, int) and not isinstance(vp, bool) and 1 <= vp <= 65535 else None
            except (ValueError, AttributeError):
                continue
            with self._lock:
                self._peers[(addr[0], host, uid)] = {"ip": addr[0], "host": host, "streams": streams, "sends": sends,
                                                "port": vp, "seen": time.monotonic()}

    def peers(self) -> list[dict]:
        now = time.monotonic()
        with self._lock:
            self._peers = {k: v for k, v in self._peers.items() if now - v["seen"] < self.TTL}
            return [{"ip": v["ip"], "host": v["host"], "streams": list(v["streams"]), "sends": list(v.get("sends", [])),
                     "port": v.get("port"),
                     "age": round(now - v["seen"], 1)} for v in self._peers.values()]

    def lookup_peer(self, stream: str) -> dict | None:
        best = None
        for p in self.peers():
            if stream in p["streams"] and (best is None or p["age"] < best["age"]):
                best = p
        return best

    def lookup(self, stream: str) -> str | None:
        best = self.lookup_peer(stream)
        return best["ip"] if best else None


# ------------------------------------------------------------------ receptor
class VbanReceiver:
    def __init__(self, engine, port: int = VBAN_PORT) -> None:
        self.engine = engine
        self.port = port
        self.sources: dict[str, str] = {}   # nome do stream -> IP de quem está enviando
        self.note: str | None = None   # aviso quando a porta pedida estava ocupada
        self.last_seen: dict[str, float] = {}
        self._rs: dict[str, LinearResampler] = {}
        self._seq: dict[str, int] = {}
        self._tail: dict[str, np.ndarray] = {}
        self.stats: dict[str, dict] = {}
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def _track(self, name: str, counter: int, x: np.ndarray):
        """Controla a sequência: descarta atrasados/duplicados e preenche perdas (<= 16 pacotes).

        Devolve o áudio a processar (perdas escondidas + pacote) ou None se o pacote deve ser ignorado.
        """
        st = self.stats.setdefault(name, {"packets": 0, "lost": 0, "late": 0})
        st["packets"] += 1
        exp = self._seq.get(name)
        self._seq[name] = (counter + 1) & 0xFFFFFFFF
        out = x
        if exp is not None:
            gap = (counter - exp) & 0xFFFFFFFF
            if gap >= 0x80000000:
                if (exp - counter) & 0xFFFFFFFF <= 256:  # pouco atrás: atrasado ou duplicado
                    st["late"] += 1
                    self._seq[name] = exp
                    return None
                gap = 0  # muito atrás: o remetente reiniciou; ressincroniza
            if 0 < gap <= 16:
                st["lost"] += gap
                prev = self._tail.get(name)
                if prev is not None and len(prev):
                    n = gap * len(x)
                    fill = np.tile(prev, (int(np.ceil(n / len(prev))), 1))[:n]
                    fill = fill * np.linspace(1.0, 0.0, n, dtype=np.float32)[:, None]
                    out = np.concatenate((fill, x))
            elif gap > 16:
                st["lost"] += gap
        self._tail[name] = x[-min(len(x), 480):].copy()
        return out

    FALLBACK_PORTS = tuple(range(6982, 7000))  # 6981 é da descoberta

    def start(self) -> str | None:
        """Escuta na porta pedida; se estiver ocupada (ex.: VBAN do Voicemeeter), usa a primeira livre da faixa
        6982-6999 e guarda o aviso em self.note. A porta usada vai para os outros PCs pela descoberta."""
        s = None
        err = None
        wanted = self.port
        for port in (wanted, *(p for p in self.FALLBACK_PORTS if p != wanted)) if wanted else (0,):
            cand = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                cand.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 18)
                cand.bind(("0.0.0.0", port))
                s = cand
                break
            except OSError as exc:
                cand.close()
                err = err or exc
        if s is None:
            return f"nenhuma porta UDP livre para o VBAN (tentei {wanted} e 6982-6999): {err}"
        if wanted and s.getsockname()[1] != wanted:
            self.note = f"porta {s.getsockname()[1]} ({wanted} ocupada por outro programa, provavelmente o VBAN do Voicemeeter)"
        s.settimeout(0.2)
        self.port = s.getsockname()[1]
        self._sock = s
        self._thread = threading.Thread(target=self._run, name="fbt-vban-rx", daemon=True)
        self._thread.start()
        return None

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self._sock:
            self._sock.close()

    def _run(self) -> None:
        boost_thread()
        eng = self.engine
        while not self._stop.is_set():
            try:
                data, _addr = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            pkt = decode_packet(data)
            if pkt is None:
                continue
            name, sr, counter, samples = pkt
            self.last_seen[name] = time.monotonic()
            self.sources[name] = _addr[0]
            x0 = self._track(name, counter, to_stereo(samples))
            if x0 is None:
                continue
            eng.net.feed_taps(name, sr, x0)
            for s in eng.strips:
                if s.source != "vban" or s.vban_name != name:
                    continue
                x = x0
                if sr != eng.sample_rate:
                    rs = self._rs.get(s.id)
                    if rs is None or rs.src != sr or rs.dst != eng.sample_rate:
                        rs = self._rs[s.id] = LinearResampler(sr, eng.sample_rate)
                    x = rs.process(x)
                if len(x):
                    try:
                        eng.process_strip(s.id, x)
                    except KeyError:
                        pass


# ------------------------------------------------------------------ remetente
class VbanSender(threading.Thread):
    def __init__(self, engine, bus_id: str, name: str, host: str | None, port: int, discovery) -> None:
        super().__init__(name=f"fbt-vban-tx-{bus_id}", daemon=True)
        self.engine, self.bus_id, self.stream_name = engine, bus_id, name
        self.host, self.port, self.discovery = host, port or VBAN_PORT, discovery
        self.status = "iniciando"
        self.active_port = None   # porta realmente usada (a informada pelo receptor, no modo automático)
        self._stop_ev = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._counter = 0
        self.key = (name, host, port or 0)

    def stop(self) -> None:
        self._stop_ev.set()
        self.join(timeout=2)
        self._sock.close()

    def _resolve(self):
        if self.host:
            try:
                return socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_DGRAM)[0][4][:2]
            except OSError:
                self.status = f"erro: PC '{self.host}' não encontrado"
                return None
        if self.discovery is None:
            self.status = "erro: descoberta desativada; informe o IP ou o nome do PC"
            return None
        peer = self.discovery.lookup_peer(self.stream_name)
        if peer is None:
            self.status = f"procurando '{self.stream_name}'…"
            return None
        return peer["ip"], peer.get("port") or self.port  # o receptor informa a porta que conseguiu abrir

    def run(self) -> None:
        boost_thread()
        winmm = None
        if sys.platform == "win32":
            try:
                import ctypes
                winmm = ctypes.windll.winmm
                winmm.timeBeginPeriod(1)
            except Exception:  # noqa: BLE001
                winmm = None
        try:
            self._loop()
        finally:
            if winmm is not None:
                winmm.timeEndPeriod(1)

    def _loop(self) -> None:
        eng = self.engine
        addr = None
        next_resolve = 0.0
        period = PACKET_FRAMES / eng.sample_rate
        due = time.perf_counter()
        while not self._stop_ev.is_set():
            now = time.perf_counter()
            if addr is None or (not self.host and now >= next_resolve):
                found = self._resolve()
                next_resolve = now + 1.0
                if found is None and addr is None:
                    self._stop_ev.wait(0.25)
                    due = time.perf_counter()
                    continue
                if found is not None:
                    addr = found
                    self.active_port = found[1]
                    self.status = f"ok → {addr[0]}:{addr[1]}"
            if now < due:
                # nunca espera 0: um laço de "quase na hora" girava a CPU inteira (um por envio). Com o relógio em 1 ms,
                # dormir 1 ms a mais no pior caso é só jitter de < 1 ms, que o receptor absorve; due não deriva.
                self._stop_ev.wait(max(0.001, due - now - 0.001))
                continue
            due += period
            if now - due > 0.1:  # atrasou muito: não tenta recuperar em rajada
                due = now + period
            try:
                if self.bus_id.startswith("S:"):   # entrada (strip) enviada por VBAN
                    block = eng.render_strip(self.bus_id[2:], PACKET_FRAMES, "net")
                else:
                    block = eng.render_bus(self.bus_id, PACKET_FRAMES, "net")
                pkt = encode_packet(self.stream_name, eng.sample_rate, self._counter, block)
            except (KeyError, ValueError):
                self.status = "erro: taxa de amostragem não suportada pelo VBAN"
                return
            self._counter += 1
            try:
                self._sock.sendto(pkt, addr)
            except OSError as exc:
                self.status = f"erro: {exc.strerror or exc}"
                addr = None


# ------------------------------------------------------------------ gerente
class Tap:
    """Cópia do áudio de um stream recebido, para quem quer ouvir só aquele stream (ex.: fonte de navegador do OBS)."""

    LIMIT = 24000   # no máximo ~0,5 s guardado: se quem lê parar, descarta o mais antigo em vez de crescer

    def __init__(self, name: str) -> None:
        self.name = name
        self.cond = threading.Condition()
        self.parts: list[np.ndarray] = []
        self.frames = 0
        self.closed = False
        self.rate = 0

    def push(self, sr: int, x: np.ndarray) -> None:
        with self.cond:
            if sr != self.rate:
                self.rate, self.parts, self.frames = sr, [], 0
            self.parts.append(x.copy())
            self.frames += len(x)
            while self.frames > self.LIMIT and len(self.parts) > 1:
                self.frames -= len(self.parts.pop(0))
            self.cond.notify()

    def pull(self, timeout: float = 1.0):
        """Tudo o que chegou desde a última leitura: (taxa, (n, 2) float32), ou None se nada chegou no prazo."""
        with self.cond:
            if not self.parts and not self.closed:
                self.cond.wait(timeout)
            if not self.parts:
                return None
            x = np.concatenate(self.parts) if len(self.parts) > 1 else self.parts[0]
            self.parts, self.frames = [], 0
            return self.rate, x

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()


class NetManager:
    """Liga/desliga receptor, remetentes e descoberta conforme a configuração dos strips e buses."""

    def __init__(self, engine, vban_port: int = VBAN_PORT, discovery_port: int = DISCOVERY_PORT,
                 enable_discovery: bool = True, broadcast: str = "255.255.255.255") -> None:
        self.engine = engine
        self.vban_port = vban_port
        self.discovery_port = discovery_port
        self.enable_discovery = enable_discovery
        self.broadcast = broadcast
        self.rx: VbanReceiver | None = None
        self.rx_error: str | None = None
        self.discovery: Discovery | None = None
        self.senders: dict[str, VbanSender] = {}
        self._lock = threading.RLock()
        self.taps: dict[str, list[Tap]] = {}
        self.listen_until = 0.0     # a aba Receptor pede para escutar a rede mesmo sem entradas VBAN
        self._watch: threading.Thread | None = None

    def listening(self) -> bool:
        return time.monotonic() < self.listen_until or bool(self.taps)

    def open_tap(self, name: str) -> Tap:
        """Alguém (ex.: OBS) quer ouvir este stream: o receptor liga e o stream passa a ser anunciado na rede."""
        tap = Tap(name)
        with self._lock:
            self.taps.setdefault(name, []).append(tap)
        self.sync()
        return tap

    def close_tap(self, tap: Tap) -> None:
        tap.close()
        with self._lock:
            lst = self.taps.get(tap.name, [])
            if tap in lst:
                lst.remove(tap)
            if not lst:
                self.taps.pop(tap.name, None)
        self.sync()

    def feed_taps(self, name: str, sr: int, x: np.ndarray) -> None:
        for t in list(self.taps.get(name, ())):
            t.push(sr, x)

    def listen(self, seconds: float = 8.0) -> None:
        """Liga receptor e descoberta por `seconds` (renovável), independente dos strips e do áudio ligado."""
        with self._lock:
            self.listen_until = time.monotonic() + seconds
            if self._watch is None or not self._watch.is_alive():
                self._watch = threading.Thread(target=self._watch_loop, name="fbt-listen", daemon=True)
                self._watch.start()
        self.sync()

    def _watch_loop(self) -> None:
        while self.listening():
            time.sleep(0.5)
        self.sync()   # prazo acabou: desliga o que só estava ligado para escutar

    def sync(self) -> None:
        eng = self.engine
        with self._lock:
            listening = self.listening()
            if not eng.running and not listening:
                if self.rx is not None or self.discovery is not None or self.senders:
                    self.stop()
                return
            rx_names = sorted({s.vban_name for s in eng.strips if s.source == "vban" and s.vban_name} | set(self.taps))
            rx_any = listening or (eng.running and any(s.source == "vban" for s in eng.strips))   # escuta mesmo sem nome, para listar o que chega
            if rx_any and self.rx is None:
                rx = VbanReceiver(eng, self.vban_port)
                self.rx_error = rx.start()
                self.rx = rx if self.rx_error is None else None
            elif not rx_any and self.rx is not None:
                self.rx.stop()
                self.rx, self.rx_error = None, None
            if not rx_any:
                self.rx_error = None

            want = {b.id: (b.vban_name, b.vban_host, b.vban_port) for b in eng.buses
                    if b.target in ("vban", "both") and b.vban_name} if eng.running else {}
            if eng.running:
                want.update({"S:" + s.id: (s.send_name, s.send_host, s.send_port) for s in eng.strips
                             if s.source in ("both", "app") and s.send_name})
            for bid in list(self.senders):
                if bid not in want or self.senders[bid].key != want[bid]:
                    self.senders.pop(bid).stop()

            needs_disc = self.enable_discovery and (rx_any or bool(want))
            if needs_disc and self.discovery is None:
                d = Discovery(self.discovery_port, self.broadcast)
                d.start()
                self.discovery = d
            elif not needs_disc and self.discovery is not None:
                self.discovery.stop()
                self.discovery = None
            if self.discovery is not None:
                self.discovery.set_streams(rx_names, self.rx.port if self.rx is not None else None)
                self.discovery.set_sends([v[0] for v in want.values()])

            for bid, (name, host, port) in want.items():
                if bid not in self.senders:
                    tx = VbanSender(eng, bid, name, host, port, self.discovery)
                    self.senders[bid] = tx
                    tx.start()

    def stop(self) -> None:
        with self._lock:
            for tx in self.senders.values():
                tx.stop()
            self.senders.clear()
            if self.rx is not None:
                self.rx.stop()
                self.rx = None
            if self.discovery is not None:
                self.discovery.stop()
                self.discovery = None
            self.rx_error = None

    def peers(self) -> list[dict]:
        d = self.discovery
        return d.peers() if d is not None else []

    @staticmethod
    def local_ip() -> str | None:
        """IP deste PC na rede local (sem enviar nada: só pergunta ao sistema qual interface sairia)."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            return None
        finally:
            s.close()

    def info(self) -> dict:
        """Dados deste PC para a interface: nome, IP, portas em uso."""
        return {"host": socket.gethostname(), "ip": self.local_ip(),
                "rx_port": self.rx.port if self.rx is not None else None,
                "rx_note": self.rx.note if self.rx is not None else None,
                "discovery_port": self.discovery.port if self.discovery is not None else None,
                "senders": {bid: tx.status for bid, tx in self.senders.items()}}

    def streams(self) -> list[dict]:
        """Streams que este PC pode escolher: o que já está chegando e o que outros PCs anunciam que enviam."""
        out: dict[str, dict] = {}
        now = time.monotonic()
        if self.rx is not None:
            for name, t in self.rx.last_seen.items():
                if now - t < 5.0:
                    out[name] = {"name": name, "from": self.rx.sources.get(name, ""), "host": "", "state": "recebendo"}
        for p in self.peers():
            for name in p.get("sends", []):
                e = out.setdefault(name, {"name": name, "from": p["ip"], "host": p["host"], "state": "anunciado"})
                if not e["host"]:
                    e["host"] = p["host"]
        for name in list(self.taps):   # quem está ouvindo (OBS) mas ainda sem pacotes
            out.setdefault(name, {"name": name, "from": "", "host": "", "state": "aguardando"})
        for e in out.values():
            e["obs"] = len(self.taps.get(e["name"], ()))
        return sorted(out.values(), key=lambda e: e["name"].lower())

    def strip_status(self, strip) -> str:
        if not self.engine.running:
            return "idle"
        if not strip.vban_name:
            return "escolha o stream na lista"
        if self.rx_error:
            return f"erro: {self.rx_error}"
        if self.rx is None:
            return "idle"
        seen = self.rx.last_seen.get(strip.vban_name)
        base = "ok" if seen is not None and time.monotonic() - seen < 1.5 else "aguardando sinal…"
        return f"{base} · {self.rx.note}" if self.rx.note else f"{base} · porta UDP {self.rx.port}"

    def active_port(self, key: str) -> int | None:
        tx = self.senders.get(key)
        return tx.active_port if tx is not None else None

    def bus_status(self, bus) -> str:
        if not self.engine.running:
            return "idle"
        if not bus.vban_name:
            return "erro: defina o nome do stream"
        tx = self.senders.get(bus.id)
        return tx.status if tx is not None else "idle"
