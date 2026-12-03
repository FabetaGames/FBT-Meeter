"""FBT Macro Botões: botões que executam ações no mixer, com atalhos de teclado globais."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path

from . import hotkeys

MODES_ONOFF = ("toggle", "on", "off")
MAX_BUTTONS = 60
MAX_ACTIONS = 16
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


class MacroError(ValueError):
    pass


def _s(v, n=200) -> str:
    return str(v if v is not None else "")[:n]


def clean_action(a: dict, engine) -> dict:
    """Valida uma ação e devolve só os campos permitidos."""
    if not isinstance(a, dict):
        raise MacroError("ação inválida")
    t = a.get("type")
    strips = {s.id for s in engine.strips}
    buses = {b.id for b in engine.buses}

    def target_id() -> tuple[str, str]:
        tg = a.get("target")
        if tg not in ("strip", "bus"):
            raise MacroError("escolha entrada ou saída")
        ident = _s(a.get("id"), 8)
        if ident not in (strips if tg == "strip" else buses):
            raise MacroError(f"{'entrada' if tg == 'strip' else 'saída'} inexistente: {ident or '(vazio)'}")
        return tg, ident

    if t == "mute":
        tg, ident = target_id()
        mode = a.get("mode", "toggle")
        if mode not in MODES_ONOFF:
            raise MacroError("modo de mute inválido")
        return {"type": t, "target": tg, "id": ident, "mode": mode}
    if t == "volume":
        tg, ident = target_id()
        mode = a.get("mode", "step")
        if mode not in ("step", "set"):
            raise MacroError("modo de volume inválido")
        try:
            val = float(a.get("value", 2.0))
        except (TypeError, ValueError):
            raise MacroError("valor de volume inválido") from None
        if not -72.0 <= val <= 72.0:
            raise MacroError("volume em dB entre -72 e 72")
        return {"type": t, "target": tg, "id": ident, "mode": mode, "value": val}
    if t == "route":
        st, bus = _s(a.get("strip"), 8), _s(a.get("bus"), 8)
        if st not in strips or bus not in buses:
            raise MacroError("escolha a entrada e a saída (A1–A7 / B1–B5)")
        mode = a.get("mode", "toggle")
        if mode not in MODES_ONOFF:
            raise MacroError("modo de rota inválido")
        return {"type": t, "strip": st, "bus": bus, "mode": mode}
    if t == "device":
        tg, ident = target_id()
        return {"type": t, "target": tg, "id": ident, "device": _s(a.get("device"), 300)}
    if t == "sound":
        mode = a.get("mode", "toggle")
        if mode not in ("play", "stop", "toggle"):
            raise MacroError("modo de áudio inválido")
        bus = _s(a.get("bus"), 8)
        if bus not in buses and bus not in strips:
            raise MacroError("escolha a saída ou a entrada do áudio")
        path = _s(a.get("path"), 500)
        if mode != "stop" and not path:
            raise MacroError("escolha o arquivo de áudio")
        try:
            gain = float(a.get("gain_db", 0.0))
        except (TypeError, ValueError):
            raise MacroError("ganho inválido") from None
        return {"type": t, "mode": mode, "path": path, "bus": bus, "gain_db": max(-60.0, min(12.0, gain)),
                "loop": bool(a.get("loop", False))}
    if t == "restart":
        return {"type": t}
    raise MacroError(f"tipo de ação desconhecido: {t}")


def clean_button(b: dict, engine, used_ids: set[str]) -> dict:
    if not isinstance(b, dict):
        raise MacroError("botão inválido")
    bid = _s(b.get("id"), 24)
    if not _ID_RE.match(bid) or bid in used_ids:
        bid = uuid.uuid4().hex[:8]
    used_ids.add(bid)
    label = _s(b.get("label"), 24).strip() or "Botão"
    actions = b.get("actions", [])
    if not isinstance(actions, list) or len(actions) > MAX_ACTIONS:
        raise MacroError(f"no máximo {MAX_ACTIONS} ações por botão")
    hk = _s(b.get("hotkey"), 40).strip()
    if hk:
        try:
            hk = hotkeys.normalize(hk)
        except ValueError as exc:
            raise MacroError(f"atalho de “{label}”: {exc}") from None
    color = _s(b.get("color"), 7).strip()
    color = color.lower() if _COLOR_RE.match(color) else ""   # "" = cor padrão
    return {"id": bid, "label": label, "hotkey": hk, "color": color,
            "actions": [clean_action(a, engine) for a in actions]}


class MacroService:
    def __init__(self, engine, data_dir: Path, on_restart=None, on_change=None, backend=None) -> None:
        self.engine = engine
        self.path = Path(data_dir) / "macros.json"
        self.on_restart = on_restart
        self.on_change = on_change or (lambda: None)   # ex.: autosave.mark
        self._lock = threading.RLock()
        self.buttons: list[dict] = []
        self.active_on_start = False
        self.show_on_start = False   # abrir a janela dos macros junto com o programa (visível) ou só os atalhos (invisível)
        self.active = False
        self.mini_size: list[int] | None = None   # tamanho da janela do painel mini (lembrado)
        self.panel: list[str] = []   # painel minimalista (ids, na ordem)
        self._ran: dict[str, int] = {}   # quantas vezes cada botão foi acionado (a interface pisca quando muda)
        self.hotkeys = hotkeys.HotkeyManager(self.run, backend=backend)
        self._load()

    # ------------------------------------------------------------ persistência
    def _load(self) -> None:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(d, dict):
            return
        self.active_on_start = bool(d.get("active_on_start", False))
        self.show_on_start = bool(d.get("show_on_start", False))
        panel = d.get("panel")
        ms = d.get("mini_size")
        if isinstance(ms, list) and len(ms) == 2 and all(isinstance(x, int) and 120 <= x <= 4000 for x in ms):
            self.mini_size = [ms[0], ms[1]]
        used: set[str] = set()
        for b in d.get("buttons", []) if isinstance(d.get("buttons"), list) else []:
            try:
                self.buttons.append(clean_button(b, self.engine, used))
            except MacroError:
                continue   # botão antigo que aponta para algo que não existe mais: ignora
        self.panel = self._clean_panel(panel if isinstance(panel, list) else [])

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"active_on_start": self.active_on_start, "show_on_start": self.show_on_start,
                                       "panel": self.panel, "mini_size": self.mini_size, "buttons": self.buttons},
                                      ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    # ------------------------------------------------------------ controle
    def start(self) -> None:
        """Chamado ao abrir o programa: liga os atalhos se estiver marcado para iniciar ativo."""
        if self.active_on_start:
            self.set_active(True)

    def stop(self) -> None:
        self.hotkeys.stop()

    def set_active(self, on: bool) -> None:
        with self._lock:
            self.active = bool(on)
            self._apply_hotkeys()

    def _apply_hotkeys(self) -> None:
        binds = {b["id"]: b["hotkey"] for b in self.buttons if b["hotkey"]} if self.active else {}
        self.hotkeys.set_bindings(binds)

    def set_active_on_start(self, on: bool) -> None:
        with self._lock:
            self.active_on_start = bool(on)
            self._save()

    def set_show_on_start(self, on: bool) -> None:
        with self._lock:
            self.show_on_start = bool(on)
            self._save()

    def _clean_panel(self, ids: list) -> list[str]:
        """Painel minimalista: ids de botões que existem, sem repetir, na ordem escolhida."""
        have = {b["id"] for b in self.buttons}
        out: list[str] = []
        for i in ids:
            if isinstance(i, str) and i in have and i not in out:
                out.append(i)
        return out

    def set_panel(self, ids: list) -> None:
        if not isinstance(ids, list):
            raise MacroError("lista de botões inválida")
        with self._lock:
            self.panel = self._clean_panel(ids)
            self._save()

    def set_mini_size(self, w, h) -> None:
        if isinstance(w, bool) or isinstance(h, bool) or not isinstance(w, int) or not isinstance(h, int) \
                or not (120 <= w <= 4000 and 120 <= h <= 4000):
            raise MacroError("tamanho inválido")
        with self._lock:
            self.mini_size = [w, h]
            self._save()

    def mini_window_size(self) -> str:
        """Tamanho (largura,altura) para abrir o painel mini: o último usado, ou o que cabe nos botões."""
        if self.mini_size:
            return f"{self.mini_size[0]},{self.mini_size[1]}"
        n = max(1, len(self.panel))
        cols = min(n, 4)
        rows = -(-n // cols)
        return f"{cols * 96 + (cols - 1) * 6 + 12 + 16},{rows * 62 + (rows - 1) * 6 + 12 + 40}"

    def reset(self) -> None:
        with self._lock:
            self.engine.stop_sound()
            self.panel = []
            self.mini_size = None
            self.buttons, self.active_on_start, self.show_on_start, self.active = [], False, False, False
            self._save()
            self._apply_hotkeys()

    def replace_buttons(self, buttons: list) -> None:
        if not isinstance(buttons, list) or len(buttons) > MAX_BUTTONS:
            raise MacroError(f"no máximo {MAX_BUTTONS} botões")
        used: set[str] = set()
        cleaned = [clean_button(b, self.engine, used) for b in buttons]
        with self._lock:
            self.buttons = cleaned
            self.panel = self._clean_panel(self.panel)   # botão excluído sai do painel
            self._save()
            self._apply_hotkeys()

    # ------------------------------------------------------------ execução
    def find(self, bid: str) -> dict:
        for b in self.buttons:
            if b["id"] == bid:
                return b
        raise MacroError("botão não encontrado")

    def run(self, bid: str) -> str:
        b = self.find(bid)
        self._ran[bid] = self._ran.get(bid, 0) + 1
        notes = []
        for a in b["actions"]:
            try:
                notes.append(self._do(b, a))
            except Exception as exc:  # noqa: BLE001
                notes.append(f"erro: {exc}")
                break
        self.on_change()
        return " · ".join(n for n in notes if n) or "ok"

    def _item(self, a: dict):
        return self.engine.strip(a["id"]) if a["target"] == "strip" else self.engine.bus(a["id"])

    def _set(self, a: dict, **kw) -> None:
        (self.engine.set_strip if a["target"] == "strip" else self.engine.set_bus)(a["id"], **kw)

    @staticmethod
    def _want(mode: str, current: bool) -> bool:
        return (not current) if mode == "toggle" else mode == "on"

    def _do(self, button: dict, a: dict) -> str:
        t, eng = a["type"], self.engine
        if t == "mute":
            new = self._want(a["mode"], self._item(a).mute)
            self._set(a, mute=new)
            return f"{a['id']} {'mudo' if new else 'com som'}"
        if t == "volume":
            cur = self._item(a).gain_db
            val = cur + a["value"] if a["mode"] == "step" else a["value"]
            self._set(a, gain_db=val)
            return f"{a['id']} {self._item(a).gain_db:+.1f} dB"
        if t == "route":
            st = eng.strip(a["strip"])
            has = a["bus"] in st.routes
            new = self._want(a["mode"], has)
            routes = sorted(set(st.routes) | {a["bus"]}) if new else [r for r in st.routes if r != a["bus"]]
            eng.set_strip(a["strip"], routes=routes)
            return f"{a['strip']} → {a['bus']} {'ligado' if new else 'desligado'}"
        if t == "device":
            self._set(a, device=a["device"] or None, **({"ch_l": 0, "ch_r": 0}))
            return f"{a['id']}: dispositivo trocado"
        if t == "sound":
            key = button["id"]
            playing = eng.sound_playing(key)
            if a["mode"] == "stop" or (a["mode"] == "toggle" and playing):
                eng.stop_sound(key)
                return "áudio parado"
            if not eng.running:
                eng.start()
            eng.play_sound(key, a["path"], a["bus"], a["gain_db"], a["loop"])
            return f"tocando em {a['bus']}" + (" (nas saídas ligadas a esta entrada)" if a["bus"] in {x.id for x in eng.strips} else "")
        if t == "restart":
            if self.on_restart is None:
                raise MacroError("reiniciar indisponível")
            threading.Thread(target=self.on_restart, daemon=True).start()
            return "reiniciando"
        raise MacroError("ação desconhecida")

    # ------------------------------------------------------------ estado para a interface
    def button_state(self, b: dict) -> bool | None:
        """True quando a primeira ação "está ligada" (mudo, rota ligada, áudio tocando); None se não se aplica."""
        eng = self.engine
        for a in b["actions"]:
            try:
                if a["type"] == "mute":
                    return bool(self._item(a).mute)
                if a["type"] == "route":
                    return a["bus"] in eng.strip(a["strip"]).routes
                if a["type"] == "sound":
                    return eng.sound_playing(b["id"])
            except KeyError:
                return None
        return None

    def describe(self) -> dict:
        eng = self.engine
        return {
            "active": self.active, "active_on_start": self.active_on_start, "show_on_start": self.show_on_start,
            "hotkeys_available": self.hotkeys.available, "panel": list(self.panel), "mini_size": self.mini_size,
            "buttons": [{**b, "state": self.button_state(b), "hotkey_error": self.hotkeys.errors.get(b["id"], ""),
                         "hotkey_on": b["id"] in self.hotkeys.registered, "ran": self._ran.get(b["id"], 0)}
                        for b in self.buttons],
            "strips": [{"id": s.id, "label": s.label} for s in eng.strips],
            "buses": [{"id": b.id, "label": b.label, "device": b.device} for b in eng.buses],
        }


def _windows_open_dialog() -> str:
    """Janela nativa "Abrir arquivo" do Windows (não precisa de tkinter). '' se o usuário cancelar."""
    import ctypes
    from ctypes import wintypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [("lStructSize", wintypes.DWORD), ("hwndOwner", wintypes.HWND), ("hInstance", wintypes.HANDLE),
                    ("lpstrFilter", wintypes.LPCWSTR), ("lpstrCustomFilter", wintypes.LPWSTR),
                    ("nMaxCustFilter", wintypes.DWORD), ("nFilterIndex", wintypes.DWORD),
                    ("lpstrFile", wintypes.LPWSTR), ("nMaxFile", wintypes.DWORD),
                    ("lpstrFileTitle", wintypes.LPWSTR), ("nMaxFileTitle", wintypes.DWORD),
                    ("lpstrInitialDir", wintypes.LPCWSTR), ("lpstrTitle", wintypes.LPCWSTR),
                    ("Flags", wintypes.DWORD), ("nFileOffset", wintypes.WORD), ("nFileExtension", wintypes.WORD),
                    ("lpstrDefExt", wintypes.LPCWSTR), ("lCustData", wintypes.LPARAM), ("lpfnHook", ctypes.c_void_p),
                    ("lpTemplateName", wintypes.LPCWSTR), ("pvReserved", ctypes.c_void_p),
                    ("dwReserved", wintypes.DWORD), ("FlagsEx", wintypes.DWORD)]

    buf = ctypes.create_unicode_buffer(4096)
    filt = ctypes.create_unicode_buffer("Áudio\0*.wav;*.mp3;*.ogg;*.flac\0Todos os arquivos\0*.*\0")
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.hwndOwner = ctypes.windll.user32.GetForegroundWindow()
    ofn.lpstrFilter = ctypes.cast(filt, wintypes.LPCWSTR)
    ofn.nFilterIndex = 1
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = len(buf)
    ofn.lpstrTitle = "Escolha o áudio"
    ofn.Flags = 0x00001000 | 0x00000800 | 0x00080000 | 0x00000008   # FILEMUSTEXIST|PATHMUSTEXIST|EXPLORER|NOCHANGEDIR
    if ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
        return buf.value
    err = ctypes.windll.comdlg32.CommDlgExtendedError()
    if err:
        raise OSError(f"erro {err} no seletor de arquivos")
    return ""


def _tk_open_dialog() -> str:
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        return filedialog.askopenfilename(
            parent=root, title="Escolha o áudio", filetypes=[("Áudio", "*.wav *.mp3 *.ogg *.flac"), ("Todos", "*.*")]) or ""
    finally:
        root.destroy()


def pick_audio_file() -> str:
    """Escolher o arquivo de áudio: janela nativa do Windows; tkinter como alternativa. '' se cancelar."""
    errors = []
    if sys.platform == "win32":
        try:
            return _windows_open_dialog()
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
    try:
        return _tk_open_dialog()
    except Exception as exc:  # noqa: BLE001
        errors.append(str(exc))
    raise MacroError(f"não consegui abrir o seletor de arquivos ({'; '.join(errors)}); cole o caminho do arquivo no campo ao lado")
