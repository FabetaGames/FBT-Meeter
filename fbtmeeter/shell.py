"""Integração com o sistema: configurações, iniciar com o Windows e bandeja."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from . import autostart, tray as traymod

DEFAULTS = {"tray": False, "start_minimized": True}


class Shell:
    def __init__(self, data_dir: Path, on_open, on_quit, tray_factory=None, reg=None, on_restart=None,
                 on_open_macros=None, on_open_mini=None) -> None:
        self.path = Path(data_dir) / "settings.json"
        self.on_open, self.on_quit, self.reg = on_open, on_quit, reg
        self.on_restart = on_restart or on_quit
        self.on_open_macros = on_open_macros or (lambda: None)
        self.on_open_mini = on_open_mini or (lambda: None)
        self._lock = threading.Lock()
        self.settings = dict(DEFAULTS)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for k in DEFAULTS:
                if isinstance(data.get(k), bool):
                    self.settings[k] = data[k]
        except (OSError, ValueError):
            pass
        self._factory = tray_factory or (lambda: traymod.Tray(self.on_open, self.on_quit, on_macros=lambda: self.on_open_macros()))
        self._tray_ok = traymod.available() if tray_factory is None else True
        self._tray = None
        self._forced = False  # iniciado com --minimizado: bandeja obrigatória até sair

    # a bandeja só existe se a biblioteca estiver instalada
    @property
    def tray_available(self) -> bool:
        return self._tray_ok

    def persist(self) -> bool:
        """True = fechar a janela NÃO encerra o programa (ícone na bandeja ativo)."""
        return self._tray is not None and self._tray.visible

    persist_possible = persist

    def apply_tray(self, force: bool = False) -> None:
        want = (self.settings["tray"] or force or self._forced) and self._tray_ok
        self._forced = self._forced or force
        if want and self._tray is None:
            t = self._factory()
            if t.show():
                self._tray = t
            else:
                self._tray_ok = False
        elif not want and self._tray is not None:
            self._tray.hide()
            self._tray = None

    def close(self) -> None:
        if self._tray is not None:
            self._tray.hide()
            self._tray = None

    def get(self) -> dict:
        return {"autostart": autostart.is_enabled(self.reg), "tray": self.settings["tray"],
                "start_minimized": self.settings["start_minimized"], "tray_available": self._tray_ok}

    def update(self, body: dict) -> dict:
        unknown = set(body) - {"autostart", "tray", "start_minimized"}
        if unknown:
            raise KeyError(f"opção desconhecida: {sorted(unknown)}")
        for k, v in body.items():
            if not isinstance(v, bool):
                raise ValueError(f"{k} deve ser verdadeiro/falso")
        with self._lock:
            if body.get("tray") and not self._tray_ok:
                raise ValueError("a bandeja precisa das bibliotecas pystray e Pillow "
                                 "(pip install pystray pillow)")
            for k in ("tray", "start_minimized"):
                if k in body:
                    self.settings[k] = body[k]
            if "start_minimized" in body or "tray" in body:
                self.save()
            self.apply_tray()
            cur = autostart.is_enabled(self.reg)
            if "autostart" in body:
                if body["autostart"]:
                    autostart.enable(self.settings["start_minimized"] and self._tray_ok, self.reg)
                else:
                    autostart.disable(self.reg)
            elif cur and "start_minimized" in body:
                autostart.enable(self.settings["start_minimized"] and self._tray_ok, self.reg)
        return self.get()

    def reset(self) -> None:
        """Opções de volta ao padrão: sem bandeja, sem iniciar com o Windows."""
        with self._lock:
            self.settings = dict(DEFAULTS)
            self.save()
            self.apply_tray()
            try:
                autostart.disable(self.reg)
            except OSError:
                pass

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.settings), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass
