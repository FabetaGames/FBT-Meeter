"""Ponto de entrada: python -m fbtmeeter [--app]."""

from __future__ import annotations

import argparse
import sys
import threading
import time

from . import __version__
from .app import DATA_DIR, DEFAULT_PORT, AutoSave, Lifecycle, close_window, is_running, open_window, restore, show_mini_window, show_window


def _fix_streams(data_dir) -> None:
    """Com pythonw/exe sem console, stdout/stderr são None: manda tudo para um arquivo de log."""
    if sys.stdout is None or sys.stderr is None:
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            log = open(data_dir / "fbtmeeter.log", "a", encoding="utf-8", buffering=1)
        except OSError:
            import io
            log = io.StringIO()
        if sys.stdout is None:
            sys.stdout = log
        if sys.stderr is None:
            sys.stderr = log


def _enable_crash_log(data_dir) -> None:
    """Falha nativa (DLL de captura, driver) mata o processo sem aviso: registra a pilha em fbtmeeter-crash.log."""
    try:
        import faulthandler
        data_dir.mkdir(parents=True, exist_ok=True)
        global _CRASH_FILE
        _CRASH_FILE = open(data_dir / "fbtmeeter-crash.log", "a", encoding="utf-8", buffering=1)
        faulthandler.enable(file=_CRASH_FILE, all_threads=True)
    except Exception:  # noqa: BLE001
        pass


_CRASH_FILE = None


def _check_dependencies() -> str | None:
    missing = []
    # sounddevice é opcional aqui: sem ele (ou sem PortAudio) o programa abre e mostra o erro de áudio na interface
    for mod in ("numpy", "scipy"):
        try:
            __import__(mod)
        except Exception:  # noqa: BLE001
            missing.append(mod)
    if missing:
        return (f"Faltam bibliotecas: {', '.join(missing)}.\n"
                f"Instale com:  {sys.executable} -m pip install -r requirements.txt")
    return None


def _relaunch(args, data_dir) -> None:
    """Reinicia o programa: abre uma instância nova (o áudio e a porta já foram liberados)."""
    import subprocess
    from . import autostart
    cmd = autostart.launch_args(False)
    if args.data_dir:
        cmd += ["--data-dir", str(data_dir)]
    if args.port != DEFAULT_PORT:
        cmd += ["--port", str(args.port)]
    flags = 0
    if sys.platform == "win32":
        flags = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    try:
        subprocess.Popen(cmd, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        print(f"não foi possível reiniciar: {exc}")


def _ask_show(port: int, data_dir) -> None:
    """Pede à instância que já roda para mostrar a janela dela (traz para a frente em vez de abrir outra)."""
    import urllib.request
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/show", data=b"{}", method="POST",
                                     headers={"X-FBT": "1", "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:  # noqa: BLE001
        open_window(f"http://127.0.0.1:{port}/", data_dir)


def _message(text: str) -> None:
    """Mostra um aviso mesmo sem console (janela do Windows)."""
    print(text)
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, text, "FBT Meeter", 0x10)
        except Exception:  # noqa: BLE001
            pass


def main(argv=None, app_default: bool = False) -> int:
    ap = argparse.ArgumentParser(prog="fbtmeeter", description="FBT Meeter: mixer de áudio multi-entrada")
    ap.add_argument("--app", dest="app", action="store_true", default=app_default, help="abre janela própria")
    ap.add_argument("--no-app", dest="app", action="store_false")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-browser", action="store_true", help="não abre janela/navegador")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--minimizado", action="store_true", help="inicia sem abrir a janela (fica na bandeja)")
    ap.add_argument("--no-restore", action="store_true")
    ap.add_argument("--no-autostart", action="store_true")
    ap.add_argument("--sample-rate", type=int, default=48000)
    ap.add_argument("--block", type=int, default=256, help="64, 128, 256, 512 ou 1024 (menor = menos latência)")
    ap.add_argument("--hw", type=int, default=7)
    ap.add_argument("--virtual", type=int, default=3)
    ap.add_argument("--a", type=int, default=7)
    ap.add_argument("--b", type=int, default=5)
    ap.add_argument("--vban-port", type=int, default=6980)
    ap.add_argument("--discovery-port", type=int, default=6981)
    ap.add_argument("--no-discovery", action="store_true")
    ap.add_argument("--no-asio", action="store_true", help="não carrega o suporte a ASIO")
    ap.add_argument("--diagnostico", action="store_true", help="mostra os dispositivos de áudio e possíveis problemas")
    args = ap.parse_args(argv)

    import os
    from pathlib import Path
    if args.no_asio:
        os.environ["FBT_NO_ASIO"] = "1"
    if args.diagnostico:
        import json
        from . import devices
        print(json.dumps(devices.diagnose(), ensure_ascii=False, indent=2))
        return 0
    data_dir = Path(args.data_dir) if args.data_dir else DATA_DIR
    _fix_streams(data_dir)
    _enable_crash_log(data_dir)

    problem = _check_dependencies()
    if problem:
        _message(problem)
        return 1

    # só uma instância: se já há uma rodando (na porta padrão ou na que ela anotou), só abre a janela dela
    port_file = data_dir / "port"
    candidates = [args.port]
    try:
        candidates.append(int(port_file.read_text().strip()))
    except (OSError, ValueError):
        pass
    for cand in dict.fromkeys(c for c in candidates if c):
        if is_running(cand):
            if not args.no_browser and not args.minimizado:
                _ask_show(cand, data_dir)
            return 0

    from .engine import LATENCY_BLOCKS, Engine
    from .server import make_server

    if args.block not in LATENCY_BLOCKS:
        _message(f"--block deve ser um de {LATENCY_BLOCKS}")
        return 2
    engine = Engine(sample_rate=args.sample_rate, block=args.block, n_hw=args.hw, n_virtual=args.virtual,
                    n_a=args.a, n_b=args.b,
                    net_options={"vban_port": args.vban_port, "discovery_port": args.discovery_port,
                                 "enable_discovery": not args.no_discovery})
    from .realtime import boost_process
    print("tempo real:", ", ".join(boost_process()) or "nada aplicado", file=sys.stderr, flush=True)
    engine.apps.guard_file = data_dir / "captura-programa.lock"
    autosave = AutoSave(engine, data_dir / "session.json")
    done = threading.Event()
    srv_holder: dict = {}

    restart = {"on": False}

    def shutdown() -> None:
        close_window()   # sair pela bandeja também fecha a janela que estiver aberta
        close_window("FBT Macro")   # e a dos macros
        close_window("FBT Mini")
        autosave.close()
        engine.stop()
        done.set()
        srv = srv_holder.get("srv")
        if srv is not None:
            threading.Thread(target=srv.shutdown, daemon=True).start()

    from .shell import Shell
    url_holder: dict = {}

    def do_restart() -> None:
        restart["on"] = True
        shutdown()

    lc_holder: dict = {}
    mac_holder: dict = {}
    from .app import show_macros_window
    from .macros import MacroService
    shell = Shell(
        data_dir, on_quit=shutdown, on_restart=do_restart,
        on_open_macros=lambda: show_macros_window(url_holder["url"], data_dir),
        on_open_mini=lambda: show_mini_window(url_holder["url"], data_dir, mac_holder["m"].mini_window_size()),
        on_open=lambda: show_window(
            url_holder["url"], data_dir, (lambda: lc_holder["lc"].window_alive()) if "lc" in lc_holder else None))
    macros = MacroService(engine, data_dir, on_restart=do_restart, on_change=autosave.mark)
    mac_holder["m"] = macros
    def keep_running() -> bool:
        """Fechar todas as janelas NÃO encerra: bandeja ativa ou macros ativados (atalhos seguem funcionando)."""
        m = mac_holder.get("m")
        return shell.persist() or bool(m is not None and m.active) or bool(engine.net.taps)   # OBS ouvindo também segura

    lifecycle = Lifecycle(shutdown, persist=keep_running) if args.app else None
    if lifecycle:
        lc_holder["lc"] = lifecycle
    try:
        srv = make_server(engine, args.port, data_dir, lifecycle, autosave, shell, macros)
    except OSError as first:
        # Porta reservada pelo Windows (Hyper-V/WSL/Docker, erro 10013) ou ocupada: usa outra livre
        try:
            srv = make_server(engine, 0, data_dir, lifecycle, autosave, shell, macros)
            print(f"porta {args.port} indisponível ({first}); usando a {srv.server_address[1]}")
        except OSError as exc:
            _message(f"Não foi possível abrir o servidor local: {exc}")
            return 1
    srv_holder["srv"] = srv
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    url_holder["url"] = url

    if not args.no_restore:
        msg = restore(engine, data_dir / "session.json", autostart=not args.no_autostart)
        if msg:
            print(msg)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        port_file.write_text(str(port))
    except OSError:
        pass
    print(f"FBT Meeter {__version__} em {url}", flush=True)
    # bandeja: ativa se configurada; "--minimizado" (início com o Windows) a exige para não ficar invisível
    shell.apply_tray(force=args.minimizado)
    macros.start()   # atalhos ativos ao iniciar, se assim configurado
    open_now = not args.no_browser and not (args.minimizado and keep_running())
    if lifecycle:
        lifecycle.start()
    if open_now:
        threading.Thread(target=open_window, args=(url, data_dir), daemon=True).start()
    if macros.active_on_start and macros.show_on_start and not args.no_browser:
        threading.Thread(target=lambda: (time.sleep(1.5), show_macros_window(url, data_dir)), daemon=True).start()
    try:
        srv.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        close_window("FBT Macro")
        close_window("FBT Mini")
        macros.stop()
        shell.close()
        autosave.close()
        engine.stop()
        srv.server_close()
    time.sleep(0.05)
    if restart["on"]:
        _relaunch(args, data_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
