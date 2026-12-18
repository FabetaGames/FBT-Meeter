"""Entrada "Programa": captura o áudio de um aplicativo específico (Discord, jogo, player…).

Usa o "process loopback" do WASAPI (Windows 10 2004 em diante) pela biblioteca ProcTap. O áudio do programa é
capturado sem passar pela placa de som, então ele continua tocando normalmente nas caixas/fone, e entra no
FBT Meeter como uma entrada comum (com ganho, EQ, ruído, rotas A/B…).
"""
from __future__ import annotations

import os
import sys
import threading
import time

import numpy as np

from .realtime import boost_thread

CAPTURE_RATE = 48000          # o ProcTap entrega 48 kHz estéreo
RESCAN_S = 1.5                # de quanto em quanto tempo procura o programa / novas janelas de áudio


def _norm(name: str) -> str:
    return (name or "").strip().lower()


def pcm_to_float(pcm: bytes, frames: int) -> np.ndarray | None:
    """Bytes do ProcTap -> (n, 2) float32. float32 (padrão) ou int16 (alternativa do ProcTap)."""
    if not pcm:
        return None
    if frames <= 0:   # o ProcTap entrega frames=-1 ("desconhecido"): deduz pelo tamanho (float32 estéreo = 8 bytes/quadro)
        frames = len(pcm) // 8
        if frames <= 0:
            return None
    if len(pcm) == frames * 2 * 4:
        a = np.frombuffer(pcm, dtype="<f4")
    elif len(pcm) == frames * 2 * 2:
        a = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    else:   # formato inesperado: tenta float32 pelo tamanho
        n = len(pcm) // 8
        if n <= 0:
            return None
        a = np.frombuffer(pcm[: n * 8], dtype="<f4")
    return np.clip(a.reshape(-1, 2).astype(np.float32, copy=True), -1.0, 1.0)


# ------------------------------------------------------------------ Windows
class WindowsBackend:
    """Lista programas e abre capturas. Tudo opcional: falta de biblioteca vira mensagem, nunca exceção."""

    def available(self) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "captura por programa só existe no Windows 10/11"
        try:
            import proctap  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            return False, f"biblioteca 'proc-tap' ausente ({exc}); rode: python -m pip install proc-tap"
        try:
            import psutil  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            return False, f"biblioteca 'psutil' ausente ({exc})"
        return True, ""

    @staticmethod
    def _sessions() -> dict[int, bool]:
        """Sem COM de propósito. Ler as sessões de áudio via pycaw/comtypes derrubava o programa inteiro
        ("access violation" ao liberar os ponteiros COM, visto no fbtmeeter-crash.log). A lista de programas
        não precisa disso: mostra todos os programas abertos e a captura por processo faz o resto."""
        return {}

    # programas de áudio/vídeo/jogo/chamada conhecidos: aparecem na lista básica mesmo na bandeja (sem janela)
    KNOWN = frozenset("""spotify discord vlc foobar2000 musicbee aimp itunes wmplayer mpv mpc-hc mpc-hc64 mpc-be mpc-be64
        potplayer potplayermini64 teamspeak ts3client_win64 telegram whatsapp zoom teams ms-teams slack skype obs64
        obs32 brave chrome msedge firefox opera vivaldi audacity reaper fl64 resolve tidal deezer winamp mixxx
        clementine steam""".split())

    @staticmethod
    def _windowed_pids() -> set[int]:
        """PIDs que têm janela de programa (as que aparecem na barra de tarefas). Só user32/dwmapi via ctypes, sem COM."""
        import ctypes
        from ctypes import wintypes
        u32, out = ctypes.windll.user32, set()
        try:
            dwm = ctypes.windll.dwmapi
        except Exception:  # noqa: BLE001
            dwm = None
        GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW, GW_OWNER = -20, 0x80, 0x40000, 4
        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(hwnd, _lp):
            try:
                if not u32.IsWindowVisible(hwnd) or u32.GetWindowTextLengthW(hwnd) == 0:
                    return True
                ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                if u32.GetWindow(hwnd, GW_OWNER) and not ex & WS_EX_APPWINDOW:
                    return True
                if ex & WS_EX_TOOLWINDOW and not ex & WS_EX_APPWINDOW:
                    return True
                if dwm is not None:   # janelas "escondidas" de apps UWP
                    cloaked = wintypes.DWORD(0)
                    if dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value:
                        return True
                pid = wintypes.DWORD(0)
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    out.add(int(pid.value))
            except Exception:  # noqa: BLE001
                pass
            return True

        u32.EnumWindows(proto(cb), 0)
        return out

    def list_apps(self, everything: bool = False) -> list[dict]:
        """Lista básica: programas com janela na barra de tarefas + players/navegadores/chamadas conhecidos abertos.
        everything=True: todos os programas fora da pasta do Windows (para a busca manual)."""
        import psutil
        try:
            windowed = set() if everything else self._windowed_pids()
        except Exception:  # noqa: BLE001
            windowed = set()
        win = os.environ.get("SystemRoot", r"C:\Windows").lower()
        mine = {"fbtmeeter.exe", "fbtmeeter_app.exe"}
        apps: dict[str, dict] = {}
        for p in psutil.process_iter(["pid", "name", "exe"]):
            name = p.info.get("name") or ""
            exe = (p.info.get("exe") or "").lower()
            if not name or not exe or exe.startswith(win) or _norm(name) in mine:
                continue
            key = _norm(name)
            stem = key[:-4] if key.endswith(".exe") else key
            if not everything and p.info["pid"] not in windowed and stem not in self.KNOWN:
                continue
            e = apps.setdefault(key, {"name": name, "pids": [], "playing": False, "audio": stem in self.KNOWN})
            e["pids"].append(p.info["pid"])
        return sorted(apps.values(), key=lambda a: (not a["audio"], a["name"].lower()))

    _cache: tuple[float, dict[int, bool]] = (0.0, {})

    def _sessions_cached(self, ttl: float = 10.0) -> dict[int, bool]:
        """pids_for roda a cada 1,5 s: consultar o COM tanto assim é desnecessário (e arriscado)."""
        now = time.monotonic()
        at, val = self._cache
        if now - at > ttl:
            val = self._sessions()
            self._cache = (now, val)
        return val

    def pids_for(self, exe: str) -> list[int]:
        """Processos "raiz" do programa (os filhos entram junto na captura por árvore de processos)."""
        import psutil
        want = _norm(exe)
        procs = {p.info["pid"]: p.info for p in psutil.process_iter(["pid", "ppid", "name"])
                 if _norm(p.info.get("name") or "") == want}
        if not procs:
            return []
        roots = [pid for pid, i in procs.items() if i.get("ppid") not in procs]
        sess = self._sessions_cached()
        if sess:   # com o pycaw, prefere só as instâncias que têm áudio
            def has_audio(root: int) -> bool:
                if root in sess:
                    return True
                try:
                    kids = {c.pid for c in psutil.Process(root).children(recursive=True)}
                except Exception:  # noqa: BLE001
                    return False
                return bool(kids & set(sess))
            with_audio = [r for r in roots if has_audio(r)]
            roots = with_audio or roots
        return sorted(roots)

    @staticmethod
    def alive(pid: int) -> bool:
        import psutil
        return psutil.pid_exists(pid)

    def open(self, pid: int, on_data):
        import proctap
        cls = getattr(proctap, "ProcessAudioCapture", None) or getattr(proctap, "ProcTap", None)   # nome mudou entre versões
        if cls is None:
            raise ImportError("a biblioteca proc-tap instalada não tem ProcessAudioCapture")
        tap = cls(pid, on_data=on_data)
        tap.start()
        return tap


class _Capture:
    def __init__(self, pid: int, handle) -> None:
        self.pid, self.handle = pid, handle
        self.fifo: list[np.ndarray] = []
        self.lock = threading.Lock()

    def stop(self) -> None:
        for fn in ("stop", "close"):
            try:
                getattr(self.handle, fn)()
            except Exception:  # noqa: BLE001
                pass


class _Worker(threading.Thread):
    """Uma entrada em modo "Programa": acha o programa, captura e alimenta o strip."""

    def __init__(self, mgr: "AppManager", sid: str, exe: str) -> None:
        super().__init__(name=f"fbt-app-{sid}", daemon=True)
        self.mgr, self.sid, self.exe = mgr, sid, exe
        self.stop_ev = threading.Event()
        self.data_ev = threading.Event()
        self.caps: dict[int, _Capture] = {}
        self.status = "iniciando"
        self.last_data = 0.0
        self._rs = None
        self._healthy = False
        self._first = False
        self._t0 = time.monotonic()

    # callbacks da biblioteca chegam em outra thread: só guarda e acorda
    def _cb(self, cap: _Capture):
        def on_data(pcm, frames=0, *_a):
            x = pcm_to_float(bytes(pcm), int(frames or 0))
            if x is None:
                return
            with cap.lock:
                cap.fifo.append(x)
                if len(cap.fifo) > 200:     # ~1 s: não deixa crescer se o motor parar
                    del cap.fifo[:100]
            self.data_ev.set()
        return on_data

    def _log(self, msg: str) -> None:
        try:
            print(f"[programa {self.sid}] {self.exe}: {msg}", file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass

    def _rescan(self) -> None:
        be = self.mgr.backend
        err = None
        try:
            pids = be.pids_for(self.exe)
        except Exception as exc:  # noqa: BLE001
            self.status = f"erro: {exc}"
            return
        alive = getattr(be, "alive", None)
        if alive is not None:
            # captura da árvore de processos: o PID "raiz" pode variar de uma varredura para outra (navegadores),
            # e abrir/fechar a captura nativa toda hora é arriscado. Só larga quem fechou de verdade.
            for pid in [p for p in self.caps if not alive(p)]:
                self.caps.pop(pid).stop()
            if self.caps:
                pids = []
        else:
            for pid in [p for p in self.caps if p not in pids]:
                self.caps.pop(pid).stop()
        for pid in pids:
            if pid in self.caps:
                continue
            cap = _Capture(pid, None)
            try:
                cap.handle = be.open(pid, self._cb(cap))
            except Exception as exc:  # noqa: BLE001
                err = f"erro: não consegui capturar '{self.exe}' ({exc})"
                continue
            self.caps[pid] = cap
        old = self.status
        if self.caps:
            self.status = f"ok · capturando {self.exe}"
        else:
            self.status = err or f"aguardando '{self.exe}' abrir…"
        if self.status != old:
            self._log(f"{self.status} (PIDs {sorted(self.caps)})")

    def _drain(self) -> np.ndarray | None:
        parts = []
        for cap in list(self.caps.values()):
            with cap.lock:
                if cap.fifo:
                    parts.append(np.concatenate(cap.fifo))
                    cap.fifo.clear()
        if not parts:
            return None
        if len(parts) == 1:
            return parts[0]
        n = max(len(p) for p in parts)
        mix = np.zeros((n, 2), dtype=np.float32)
        for p in parts:
            mix[: len(p)] += p
        return mix

    def run(self) -> None:
        boost_thread()
        eng = self.mgr.engine
        next_scan = 0.0
        while not self.stop_ev.is_set():
            now = time.monotonic()
            if now >= next_scan:
                self._rescan()
                next_scan = now + RESCAN_S
            self.data_ev.wait(0.05)
            self.data_ev.clear()
            x = self._drain()
            if x is None or not len(x):
                continue
            if eng.sample_rate != CAPTURE_RATE:
                from .vban import LinearResampler
                if self._rs is None or self._rs.dst != eng.sample_rate:
                    self._rs = LinearResampler(CAPTURE_RATE, eng.sample_rate)
                x = self._rs.process(x)
            if len(x):
                self.last_data = time.monotonic()
                if not self._first:
                    self._first = True
                    self._log(f"primeiro áudio recebido ({len(x)} quadros)")
                if not self._healthy and self.last_data - self._t0 > 8.0:
                    self._healthy = True
                    self.mgr._guard(False)     # rodou 8 s sem derrubar o programa: capturas seguras
                try:
                    eng.process_strip(self.sid, x)
                except KeyError:
                    return
        for cap in self.caps.values():
            cap.stop()
        self.caps.clear()

    def stop(self) -> None:
        self.stop_ev.set()
        self.data_ev.set()


class AppManager:
    """Liga/desliga a captura de cada entrada em modo "Programa", conforme a configuração."""

    def __init__(self, engine, backend=None) -> None:
        self.engine = engine
        self._backend = backend
        self._lock = threading.RLock()
        self.guard_file = None      # Path: marca "capturando"; se sobrar no próximo início, o processo caiu na captura
        self.blocked = ""           # motivo, quando a captura foi desligada por causa de uma queda anterior
        self.workers: dict[str, _Worker] = {}

    @property
    def backend(self):
        if self._backend is None:
            self._backend = WindowsBackend()
        return self._backend

    def available(self) -> tuple[bool, str]:
        try:
            return self.backend.available()
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    def list(self, everything: bool = False) -> dict:
        ok, why = self.available()
        apps: list[dict] = []
        if ok:
            try:
                apps = [{"name": a["name"], "playing": bool(a.get("playing")), "audio": bool(a.get("audio"))}
                        for a in (self.backend.list_apps(everything) if everything else self.backend.list_apps())]
            except Exception as exc:  # noqa: BLE001
                why = f"não consegui listar os programas ({exc})"
        return {"available": ok, "reason": why, "apps": apps}

    def _guard(self, on: bool) -> None:
        g = self.guard_file
        if g is None:
            return
        try:
            if on:
                g.parent.mkdir(parents=True, exist_ok=True)
                g.write_text(str(time.time()), encoding="utf-8")
            else:
                g.unlink(missing_ok=True)
        except OSError:
            pass

    def retry(self) -> None:
        """O usuário trocou a origem/programa: tenta de novo mesmo após uma queda anterior."""
        self.blocked = ""

    def sync(self) -> None:
        eng = self.engine
        with self._lock:
            want = {s.id: s.app_name for s in eng.strips if s.source == "app" and s.app_name} if eng.running else {}
            for sid in list(self.workers):
                w = self.workers[sid]
                if want.get(sid) != w.exe or not w.is_alive():
                    self.workers.pop(sid).stop()
            ok, _why = self.available() if want else (True, "")
            if not ok:
                return
            if want and not self.workers and not self.blocked and self.guard_file is not None and self.guard_file.exists():
                self.blocked = ("captura de programa desligada: o FBT Meeter fechou durante a captura da última vez. "
                                "Escolha o programa de novo para tentar outra vez")
                self._guard(False)
            if self.blocked:
                return
            if want and not self.workers:
                self._guard(True)
            for sid, exe in want.items():
                if sid not in self.workers:
                    w = self.workers[sid] = _Worker(self, sid, exe)
                    w.start()

    def stop(self) -> None:
        with self._lock:
            for w in self.workers.values():
                w.stop()
            self.workers.clear()
            self._guard(False)

    def status(self, strip) -> str:
        if not self.engine.running:
            return "idle"
        if not strip.app_name:
            return "escolha o programa na lista"
        ok, why = self.available()
        if not ok:
            return f"erro: {why}"
        if self.blocked:
            return f"erro: {self.blocked}"
        w = self.workers.get(strip.id)
        if w is None:
            return "iniciando"
        st = w.status
        if st.startswith("ok") and w.caps and time.monotonic() - max(w.last_data, w._t0) > 4.0:
            st += " · sem sinal (o programa está tocando? confira o PID/instância)"
        return st

    def live(self, sid: str) -> bool:
        w = self.workers.get(sid)
        return bool(w and time.monotonic() - w.last_data < 2.0)
