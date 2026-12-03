"""Janela própria, ciclo de vida (fechou a janela = encerra) e sessão automática."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import __version__

DATA_DIR = Path(os.environ.get("FBT_DATA_DIR") or Path.home() / ".fbtmeeter")
DEFAULT_PORT = 8765


class Lifecycle:
    """Encerra o programa quando a janela some: a página envia 'ping' a cada 4 s e 'bye' ao fechar."""

    def __init__(self, on_exit, grace: float = 4.0, idle: float = 180.0, startup: float = 90.0,
                 persist=None) -> None:
        self.persist = persist  # callable -> True: não encerra (bandeja ativa)
        self.on_exit, self.grace, self.idle, self.startup = on_exit, grace, idle, startup
        self.t0 = time.monotonic()
        self.last_ping: float | None = None
        self.bye_at: float | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="fbt-lifecycle", daemon=True)
        self._fired = False

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def ping(self) -> None:
        self.last_ping = time.monotonic()
        self.bye_at = None  # recarregar a página cancela o bye

    def window_alive(self) -> bool:
        """A página está aberta (mandou ping há pouco e não avisou que fechou)?"""
        return self.bye_at is None and self.last_ping is not None and time.monotonic() - self.last_ping < 8.0

    def bye(self) -> None:
        self.bye_at = time.monotonic()

    def _watch(self) -> None:
        while not self._stop.wait(0.2):
            now = time.monotonic()
            if ((self.bye_at is not None and now - self.bye_at >= self.grace)
                    or (self.last_ping is None and now - self.t0 >= self.startup)
                    or (self.last_ping is not None and now - self.last_ping >= self.idle)):
                if self._fire() is not False:
                    return

    def _fire(self) -> None:
        if self.persist is not None and self.persist():
            self.bye_at = None
            self.last_ping = None
            self.t0 = time.monotonic()
            return False
        if not self._fired:
            self._fired = True
            self.on_exit()
        return True


class AutoSave:
    """Grava a sessão (com debounce) para restaurar ao abrir; escrita atômica."""

    def __init__(self, engine, path: Path, delay: float = 0.5) -> None:
        self.engine, self.path, self.delay = engine, Path(path), delay
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self.running = True

    def mark(self) -> None:
        with self._lock:
            if not self.running:
                return
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self.delay, self.flush)
            self._timer.daemon = True
            self._timer.start()

    def flush(self) -> None:
        with self._lock:
            if not self.running:
                return
            data = {"running": self.engine.running, "config": self.engine.to_config()}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def close(self) -> None:
        """Última gravação antes de parar o áudio (para lembrar que estava ligado)."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
        self.flush()
        with self._lock:
            self.running = False


def restore(engine, path: Path, autostart: bool = True) -> str | None:
    """Carrega a sessão anterior. Devolve uma mensagem se algo deu errado."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        engine.load_config(data["config"])
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return f"sessão anterior ignorada ({exc})"
    if autostart and data.get("running"):
        engine.start()
    return None


# ------------------------------------------------------------------ janela
def find_app_browser() -> str | None:
    """Edge ou Chrome (modo aplicativo = janela sem abas nem barra de endereço)."""
    names = ["msedge", "microsoft-edge", "google-chrome", "chrome", "chromium", "chromium-browser"]
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    if sys.platform == "win32":
        roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        rels = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"]
        for rel in rels:
            for root in filter(None, roots):
                p = Path(root) / rel
                if p.exists():
                    return str(p)
    return None


def app_command(browser: str, url: str, data_dir: Path = DATA_DIR, size: str = "1360,860") -> list[str]:
    return [browser, f"--app={url}", f"--user-data-dir={Path(data_dir) / 'browser'}", f"--window-size={size}",
            "--no-first-run", "--no-default-browser-check", "--disable-features=Translate"]


def open_window(url: str, data_dir: Path = DATA_DIR, size: str = "1360,860") -> bool:
    """Abre a janela própria. Devolve True se foi no modo aplicativo."""
    b = find_app_browser()
    if b:
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(app_command(b, url, data_dir, size), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=flags)
            return True
        except OSError:
            pass
    webbrowser.open(url)
    return False


def _find_windows(title: str = "FBT Meeter") -> list[int]:
    """Windows: janelas do aplicativo (Edge/Chrome em modo app) cujo título começa com `title`."""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        found: list[int] = []
        cb_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(hwnd, _):
            n = u.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(hwnd, buf, n + 1)
                cls = ctypes.create_unicode_buffer(64)
                u.GetClassNameW(hwnd, cls, 64)
                if buf.value.startswith(title) and cls.value.startswith("Chrome_WidgetWin"):
                    found.append(hwnd)
            return True

        u.EnumWindows(cb_t(cb), 0)
        return found
    except Exception:  # noqa: BLE001
        return []


def focus_window(title: str = "FBT Meeter") -> bool:
    """Windows: traz para a frente (restaurando se minimizada) a janela do aplicativo. False se não achou."""
    found = _find_windows(title)
    if not found:
        return False
    try:
        import ctypes
        u = ctypes.windll.user32
        hwnd = found[0]
        u.ShowWindow(hwnd, 9 if u.IsIconic(hwnd) else 5)  # SW_RESTORE / SW_SHOW
        u.keybd_event(0x12, 0, 0, 0)  # Alt: libera o SetForegroundWindow
        u.SetForegroundWindow(hwnd)
        u.keybd_event(0x12, 0, 2, 0)
        return True
    except Exception:  # noqa: BLE001
        return False


def close_window(title: str = "FBT Meeter") -> int:
    """Windows: fecha a(s) janela(s) do aplicativo (como clicar no X). Devolve quantas fechou."""
    n = 0
    try:
        import ctypes
        for hwnd in _find_windows(title):
            ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            n += 1
    except Exception:  # noqa: BLE001
        pass
    return n


def show_window(url: str, data_dir: Path = DATA_DIR, alive=None) -> None:
    """Mostra a janela: se já existe uma aberta, só a traz para a frente; senão abre uma nova."""
    if (alive is None or alive()) and focus_window():
        return
    open_window(url, data_dir)


def show_macros_window(base_url: str, data_dir: Path = DATA_DIR) -> None:
    """Janela pequena do FBT Macro Botões: traz para a frente se já estiver aberta."""
    if focus_window("FBT Macro"):
        return
    open_window(base_url.rstrip("/") + "/macros", data_dir, size="560,680")


def set_topmost(title: str = "FBT Mini") -> bool:
    """Windows: deixa a janela sempre acima das outras (até ser fechada)."""
    try:
        import ctypes
        done = False
        for hwnd in _find_windows(title):
            # HWND_TOPMOST = -1; SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE = 0x13
            done = bool(ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x13)) or done
        return done
    except Exception:  # noqa: BLE001
        return False


def show_mini_window(base_url: str, data_dir: Path = DATA_DIR, size: str = "380,300") -> None:
    """Painel minimalista dos macros: traz para a frente se já estiver aberto; fica sempre acima das outras janelas."""
    if focus_window("FBT Mini"):
        set_topmost("FBT Mini")
        return
    open_window(base_url.rstrip("/") + "/mini", data_dir, size=size)
    for _ in range(40):
        if _find_windows("FBT Mini"):
            break
        time.sleep(0.25)
    set_topmost("FBT Mini")
    # o painel mini substitui a janela dos macros (some da barra de tarefas); os atalhos continuam valendo
    close_window("FBT Macro")


def is_running(port: int) -> bool:
    """Já existe um FBT Meeter respondendo nesta porta?"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.0) as r:
            return json.loads(r.read().decode()).get("app") == "fbtmeeter"
    except Exception:  # noqa: BLE001
        return False


def version() -> str:
    return __version__
