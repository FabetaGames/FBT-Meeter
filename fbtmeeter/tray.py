"""Ícone na bandeja do sistema (pystray + Pillow, opcionais)."""

from __future__ import annotations

import sys
from pathlib import Path


def _icon_path() -> Path | None:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    for cand in (base / "assets" / "fbtmeeter.png", Path(__file__).resolve().parent.parent / "assets" / "fbtmeeter.png",
                 base / "assets" / "fbtmeeter.ico"):
        if cand.exists():
            return cand
    return None


def available() -> bool:
    try:
        import PIL.Image  # noqa: F401
        import pystray  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


class Tray:
    def __init__(self, on_open, on_quit, title: str = "FBT Meeter", on_macros=None) -> None:
        self.on_open, self.on_quit, self.title, self.on_macros = on_open, on_quit, title, on_macros
        self._icon = None

    @property
    def visible(self) -> bool:
        return self._icon is not None

    def show(self) -> bool:
        if self._icon is not None:
            return True
        try:
            import pystray
            from PIL import Image, ImageDraw
            p = _icon_path()
            img = Image.open(p).convert("RGBA") if p else None
            if img is None:
                img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
                ImageDraw.Draw(img).rounded_rectangle((4, 4, 60, 60), 10, fill=(60, 140, 255, 255))
            menu = pystray.Menu(
                pystray.MenuItem("Abrir FBT Meeter", lambda *_: self.on_open(), default=True),
                *([pystray.MenuItem("FBT Macro Botões", lambda *_: self.on_macros())] if self.on_macros else []),
                pystray.MenuItem("Sair", lambda *_: self.on_quit()))
            self._icon = pystray.Icon("fbtmeeter", img, self.title, menu)
            self._icon.run_detached()
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"bandeja indisponível: {exc}")
            self._icon = None
            return False

    def hide(self) -> None:
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:  # noqa: BLE001
                pass
