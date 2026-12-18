"""Ajustes de tempo real: o áudio não pode esperar o Windows terminar de desenhar uma janela ou mover o mouse.

Tudo é "melhor esforço" e só faz algo no Windows; em outros sistemas as funções não fazem nada.
"""
from __future__ import annotations

import gc
import sys
import threading

_tl = threading.local()
_done = False


def boost_process() -> list[str]:
    """Prioridade alta, relógio de 1 ms, sem economia de energia (EcoQoS) e sem pausas do coletor de lixo.
    Devolve o que foi aplicado (para o diagnóstico)."""
    global _done
    applied: list[str] = []
    if _done:
        return applied
    _done = True
    try:
        # o callback de áudio precisa do GIL: com o padrão (5 ms) ele podia esperar um bloco inteiro por outra thread
        sys.setswitchinterval(0.001)
        applied.append("GIL 1 ms")
    except Exception:  # noqa: BLE001
        pass
    try:
        gc.collect()
        gc.freeze()                       # o que já existe não é mais varrido
        gc.set_threshold(50_000, 20, 20)  # coletas raras: uma pausa do GC no meio do bloco vira "corte"
        applied.append("GC raro")
    except Exception:  # noqa: BLE001
        pass
    if sys.platform != "win32":
        return applied
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        # sem argtypes o ctypes tenta converter o pseudo-handle (-1) para int de 32 bits e dá OverflowError
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        h = k32.GetCurrentProcess()
        try:
            if k32.SetPriorityClass(h, 0x8000):    # ABOVE_NORMAL: acima dos outros apps sem arriscar travar o sistema
                applied.append("prioridade acima do normal")
        except Exception as exc:  # noqa: BLE001
            applied.append(f"prioridade falhou ({exc})")
        try:
            ctypes.windll.winmm.timeBeginPeriod(1)
            applied.append("relógio 1 ms")
        except Exception:  # noqa: BLE001
            pass

        class _Throttle(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

        st = _Throttle(1, 1, 0)                    # EXECUTION_SPEED: controlado por nós, desligado (sem EcoQoS)
        try:
            if k32.SetProcessInformation(h, 4, ctypes.byref(st), ctypes.sizeof(st)):
                applied.append("sem EcoQoS")
        except Exception as exc:  # noqa: BLE001
            applied.append(f"EcoQoS falhou ({exc})")
    except Exception:  # noqa: BLE001
        pass
    return applied


def boost_thread() -> bool:
    """Registra a thread atual no MMCSS como "Pro Audio" (prioridade de áudio profissional). Uma vez por thread."""
    if getattr(_tl, "done", False):
        return True
    _tl.done = True
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        idx = wintypes.DWORD(0)
        h = ctypes.windll.avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(idx))
        _tl.handle = h
        return bool(h)
    except Exception:  # noqa: BLE001
        return False
