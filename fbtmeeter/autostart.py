"""Iniciar com o Windows: entrada em HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run (sem admin)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "FBTMeeter"
ROOT = Path(__file__).resolve().parent.parent


def _winreg():
    if sys.platform != "win32":
        return None
    import winreg
    return winreg


def supported(reg=None) -> bool:
    return (reg or _winreg()) is not None


def launch_args(minimized: bool = False) -> list[str]:
    """Comando para abrir o programa sem janela de console (usado no registro e em "reiniciar")."""
    flag = ["--minimizado"] if minimized else []
    if getattr(sys, "frozen", False):
        return [sys.executable, *flag]
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    if pyw.exists():
        exe = pyw
    script = ROOT / "FBTMeeter.pyw"
    if script.exists():
        return [str(exe), str(script), *flag]
    return [str(exe), "-m", "fbtmeeter", "--app", *flag]


def command(minimized: bool = True) -> str:
    """Linha de comando gravada no registro: sempre sem janela de console."""
    return " ".join(f'"{a}"' if " " in a or a.endswith(".pyw") or a.endswith(".exe") else a
                    for a in launch_args(minimized))


def is_enabled(reg=None) -> bool | None:
    """True/False, ou None quando não há suporte (fora do Windows)."""
    reg = reg or _winreg()
    if reg is None:
        return None
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as k:
            reg.QueryValueEx(k, VALUE)
        return True
    except OSError:
        return False


def current_command(reg=None) -> str | None:
    reg = reg or _winreg()
    if reg is None:
        return None
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as k:
            return str(reg.QueryValueEx(k, VALUE)[0])
    except OSError:
        return None


def enable(minimized: bool = True, reg=None) -> None:
    reg = reg or _winreg()
    if reg is None:
        raise OSError("iniciar com o Windows só existe no Windows")
    with reg.CreateKey(reg.HKEY_CURRENT_USER, RUN_KEY) as k:
        reg.SetValueEx(k, VALUE, 0, reg.REG_SZ, command(minimized))


def disable(reg=None) -> None:
    reg = reg or _winreg()
    if reg is None:
        return
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as k:
            reg.DeleteValue(k, VALUE)
    except OSError:
        pass
