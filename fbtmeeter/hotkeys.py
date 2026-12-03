"""Atalhos de teclado globais (funcionam com a janela em segundo plano). Windows: RegisterHotKey."""

from __future__ import annotations

import sys
import threading

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
_MODS = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL, "alt": MOD_ALT, "shift": MOD_SHIFT,
         "win": MOD_WIN, "meta": MOD_WIN, "super": MOD_WIN, "cmd": MOD_WIN}
_NAMED = {"space": 0x20, "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "backspace": 0x08,
          "insert": 0x2D, "delete": 0x2E, "del": 0x2E, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
          "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "pause": 0x13, "printscreen": 0x2C,
          "num*": 0x6A, "num+": 0x6B, "num-": 0x6D, "num.": 0x6E, "num/": 0x6F,
          "-": 0xBD, "=": 0xBB, ",": 0xBC, ".": 0xBE, ";": 0xBA, "/": 0xBF, "[": 0xDB, "]": 0xDD, "'": 0xDE,
          "\\": 0xDC, "`": 0xC0}
_NAME_OF = {v: k for k, v in _NAMED.items()}
_PRETTY = {"esc": "Esc", "space": "Space", "enter": "Enter", "tab": "Tab", "backspace": "Backspace", "insert": "Insert",
           "delete": "Delete", "home": "Home", "end": "End", "pageup": "PageUp", "pagedown": "PageDown",
           "left": "Left", "up": "Up", "right": "Right", "down": "Down", "pause": "Pause", "printscreen": "PrintScreen"}


def parse(text: str) -> tuple[int, int]:
    """'Ctrl+Alt+M' -> (modificadores, código de tecla virtual). Levanta ValueError se não servir."""
    parts = [p.strip() for p in str(text).replace(" ", "").split("+") if p.strip()]
    if not parts:
        raise ValueError("atalho vazio")
    mods, key = 0, None
    for p in parts:
        low = p.lower()
        if low in _MODS:
            mods |= _MODS[low]
        elif key is not None:
            raise ValueError("só uma tecla além de Ctrl/Alt/Shift/Win")
        else:
            key = low
    if key is None:
        raise ValueError("falta a tecla")
    if len(key) == 1 and key.isalpha():
        vk = ord(key.upper())
    elif len(key) == 1 and key.isdigit():
        vk = ord(key)
    elif key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x6F + int(key[1:])
    elif key.startswith("num") and key[3:].isdigit() and len(key) == 4:
        vk = 0x60 + int(key[3:])
    elif key in _NAMED:
        vk = _NAMED[key]
    else:
        raise ValueError(f"tecla desconhecida: {p}")
    free = (0x70 <= vk <= 0x87) or (0x60 <= vk <= 0x6F) or vk in (0x13, 0x2C)   # F1-F24, teclado numérico
    if not mods and not free:
        raise ValueError("use Ctrl, Alt, Shift ou Win junto (ou uma tecla F1–F24 / numérica)")
    return mods, vk


def normalize(text: str) -> str:
    """Forma canônica: 'ctrl + alt + m' -> 'Ctrl+Alt+M'."""
    mods, vk = parse(text)
    names = [n for n, bit in (("Ctrl", MOD_CONTROL), ("Alt", MOD_ALT), ("Shift", MOD_SHIFT), ("Win", MOD_WIN)) if mods & bit]
    if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
        key = chr(vk)
    elif 0x70 <= vk <= 0x87:
        key = f"F{vk - 0x6F}"
    elif 0x60 <= vk <= 0x69:
        key = f"Num{vk - 0x60}"
    else:
        name = _NAME_OF.get(vk, "?")
        key = _PRETTY.get(name, name.upper() if name.startswith("num") is False else name.capitalize())
    return "+".join([*names, key])


class _WinBackend:
    """Um thread com laço de mensagens: RegisterHotKey é ligado ao thread que o chamou."""

    WM_HOTKEY, WM_APPLY, WM_QUIT = 0x0312, 0x8001, 0x0012

    def __init__(self, callback) -> None:
        self.callback = callback
        self._tid = 0
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._done = threading.Event()
        self._pending: dict[int, tuple[int, int]] = {}
        self._result: dict[int, bool] = {}
        self._lock = threading.Lock()

    def _loop(self) -> None:
        import ctypes
        from ctypes import wintypes
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        msg = wintypes.MSG()
        u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)   # cria a fila de mensagens do thread
        self._tid = k.GetCurrentThreadId()
        self._ready.set()
        registered: list[int] = []
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY:
                try:
                    self.callback(int(msg.wParam))
                except Exception:  # noqa: BLE001
                    pass
            elif msg.message == self.WM_APPLY:
                for hid in registered:
                    u.UnregisterHotKey(None, hid)
                registered = []
                res = {}
                for hid, (mods, vk) in self._pending.items():
                    ok = bool(u.RegisterHotKey(None, hid, mods | MOD_NOREPEAT, vk))
                    res[hid] = ok
                    if ok:
                        registered.append(hid)
                self._result = res
                self._done.set()
        for hid in registered:
            u.UnregisterHotKey(None, hid)

    def apply(self, bindings: dict[int, tuple[int, int]]) -> dict[int, bool]:
        import ctypes
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="fbt-hotkeys", daemon=True)
                self._thread.start()
                self._ready.wait(3)
            self._pending, self._done = dict(bindings), threading.Event()
            ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_APPLY, 0, 0)
            self._done.wait(3)
            return dict(self._result)

    def stop(self) -> None:
        if self._thread is not None:
            import ctypes
            ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)
            self._thread = None


class HotkeyManager:
    """Liga botões a atalhos globais. `on_hotkey(button_id)` é chamado em outro thread."""

    def __init__(self, on_hotkey, backend=None) -> None:
        self.on_hotkey = on_hotkey
        self._ids: dict[int, str] = {}
        self.backend = backend if backend is not None else (_WinBackend(self._fire) if sys.platform == "win32" else None)
        self.errors: dict[str, str] = {}
        self.registered: set[str] = set()

    @property
    def available(self) -> bool:
        return self.backend is not None

    def _fire(self, hid: int) -> None:
        bid = self._ids.get(hid)
        if bid is not None:
            threading.Thread(target=self.on_hotkey, args=(bid,), daemon=True).start()

    def set_bindings(self, bindings: dict[str, str]) -> dict[str, str]:
        """{id do botão: atalho} -> {id: mensagem de erro} dos que não puderam ser registrados."""
        self.errors = {}
        self.registered = set()
        if self.backend is None:
            if bindings:
                self.errors = {b: "atalhos globais só existem no Windows" for b in bindings}
            return self.errors
        parsed: dict[int, tuple[int, int]] = {}
        ids: dict[int, str] = {}
        seen: dict[tuple[int, int], str] = {}
        for n, (bid, text) in enumerate(bindings.items(), start=1):
            try:
                key = parse(text)
            except ValueError as exc:
                self.errors[bid] = str(exc)
                continue
            if key in seen:
                self.errors[bid] = "este atalho já é de outro botão"
                continue
            seen[key] = bid
            parsed[n], ids[n] = key, bid
        self._ids = ids
        res = self.backend.apply(parsed)
        for hid, ok in res.items():
            if ok:
                self.registered.add(ids[hid])
            else:
                self.errors[ids[hid]] = "o Windows recusou: outro programa já usa este atalho"
        return self.errors

    def clear(self) -> None:
        self.set_bindings({})

    def stop(self) -> None:
        if self.backend is not None:
            self.backend.stop()
