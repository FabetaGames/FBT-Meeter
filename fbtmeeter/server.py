"""API HTTP local (somente 127.0.0.1) + interface web.

Proteção contra páginas de terceiros abertas no navegador: o Host deve ser o local (anti DNS-rebinding)
e os POSTs exigem o cabeçalho X-FBT (um site externo não consegue enviá-lo sem permissão CORS).
"""

from __future__ import annotations

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import numpy as np

from . import __version__, devices

_NAME_RE = re.compile(r"^[\w \-]{1,40}$")   # letras (com acento), números, espaço, _ e -
MAX_BODY = 64 * 1024


def _web_dir() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    for cand in (base / "fbtmeeter" / "web", Path(__file__).resolve().parent / "web"):
        if (cand / "index.html").exists():
            return cand
    return Path(__file__).resolve().parent / "web"


def make_server(engine, port: int, data_dir: Path, lifecycle=None, autosave=None, shell=None,
                macros=None) -> ThreadingHTTPServer:
    def _streams_payload() -> dict:
        net = engine.net
        return {"streams": net.streams(), "rx_error": net.rx_error,
                "rx_port": net.rx.port if net.rx is not None else None}

    presets_dir = Path(data_dir) / "presets"
    web = _web_dir()
    state_lock = threading.RLock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "FBTMeeter"
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # silencioso
            pass

        # ------------------------------------------------------------ util
        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            p = self.server.server_address[1]
            return host in (f"127.0.0.1:{p}", f"localhost:{p}")

        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
            try:
                self._send_raw(code, body, ctype)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # o navegador fechou no meio da resposta: normal ao fechar a janela

        def _send_raw(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                             "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _err(self, code: int, msg: str) -> None:
            self._json({"error": msg}, code)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("corpo muito grande")
            if n == 0:
                return {}
            d = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(d, dict):
                raise ValueError("JSON deve ser um objeto")
            return d

        def _mark(self) -> None:
            if autosave is not None:
                autosave.mark()

        # ------------------------------------------------------------ GET
        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                return self._err(403, "host não permitido")
            path = urlparse(self.path).path
            try:
                if path in ("/", "/index.html"):
                    return self._send(200, (web / "index.html").read_bytes(), "text/html; charset=utf-8")
                if path == "/obs":
                    return self._send(200, (web / "obs.html").read_bytes(), "text/html; charset=utf-8")
                if path == "/obs/pcm":
                    return self._obs_pcm()
                if path == "/mini" and macros is not None:
                    return self._send(200, (web / "mini.html").read_bytes(), "text/html; charset=utf-8")
                if path == "/macros" and macros is not None:
                    return self._send(200, (web / "macros.html").read_bytes(), "text/html; charset=utf-8")
                if path == "/api/macros" and macros is not None:
                    return self._json(macros.describe())
                if path in ("/icon.png", "/favicon.ico"):
                    return self._send(200, (web / "icon.png").read_bytes(), "image/png")
                if path == "/api/ping":
                    return self._json({"app": "fbtmeeter", "version": __version__})
                if path == "/api/state":
                    with state_lock:
                        return self._json(engine.state())
                if path == "/api/meters":
                    return self._json(engine.meters())
                if path == "/api/devices":
                    d = devices.list_devices()
                    d["inputs"] = [devices.default_entry("inputs"), *d["inputs"]]
                    d["outputs"] = [devices.default_entry("outputs"), *d["outputs"]]
                    return self._json(d)
                if path == "/api/diagnostics":
                    return self._json({"audio": devices.diagnose(), "io": engine.io_stats(), "version": __version__})
                if path == "/api/streams":
                    return self._json(_streams_payload())
                if path == "/api/settings" and shell is not None:
                    return self._json(shell.get())
                if path == "/api/apps":
                    from urllib.parse import parse_qs
                    return self._json(engine.apps.list("all" in parse_qs(urlparse(self.path).query)))
                if path == "/api/peers":
                    return self._json({"peers": engine.net.peers(), "self": engine.net.info()})
                if path == "/api/presets":
                    names = sorted(p.stem for p in presets_dir.glob("*.json")) if presets_dir.exists() else []
                    return self._json({"presets": names})
            except Exception as exc:  # noqa: BLE001
                return self._err(500, str(exc))
            self._err(404, "não encontrado")

        def _obs_pcm(self) -> None:
            """Áudio de UM stream VBAN recebido, em PCM 16 bits estéreo 48 kHz, enviado assim que chega (baixa latência).

            Usado pela Fonte de Navegador do OBS (/obs?stream=NOME). Cada pedaço é anunciado já ao chegar, sem esperar encher.
            """
            from urllib.parse import parse_qs
            from .model import valid_stream_name
            from .vban import LinearResampler
            name = (parse_qs(urlparse(self.path).query).get("stream") or [""])[0]
            if not valid_stream_name(name):
                return self._err(400, "stream inválido")
            tap = engine.net.open_tap(name)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.close_connection = True
                rs = None
                silence = np.zeros((480, 2), dtype=np.int16).tobytes()   # 10 ms: mantém a conexão e percebe quem saiu
                while True:
                    got = tap.pull(5.0)
                    if got is None:
                        body = silence
                    else:
                        rate, x = got
                        if rate != 48000:
                            if rs is None or rs.src != rate:
                                rs = LinearResampler(rate, 48000)
                            x = rs.process(x)
                        body = (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                    if not body:
                        continue
                    self.wfile.write(b"%x\r\n" % len(body) + body + b"\r\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                engine.net.close_tap(tap)

        # ------------------------------------------------------------ POST
        def do_POST(self):  # noqa: N802
            if not self._host_ok():
                return self._err(403, "host não permitido")
            if self.headers.get("X-FBT") != "1":
                return self._err(403, "cabeçalho X-FBT ausente")
            path = urlparse(self.path).path
            try:
                body = self._body()
                with state_lock:
                    return self._post(path, body)
            except (ValueError, KeyError, TypeError) as exc:
                return self._err(400, str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._err(500, str(exc))

        def _post(self, path: str, body: dict) -> None:
            if path == "/api/ping":
                if lifecycle:
                    lifecycle.ping()
                return self._json({"ok": True})
            if path == "/api/settings":
                if shell is None:
                    raise ValueError("indisponível")
                return self._json(shell.update(body) if body else shell.get())
            if macros is not None and path.startswith("/api/macros"):
                from . import macros as macromod
                if path == "/api/macros":
                    op = body.get("op")
                    if op == "buttons":
                        macros.replace_buttons(body.get("value"))
                    elif op == "active":
                        macros.set_active(bool(body.get("value")))
                    elif op == "active_on_start":
                        macros.set_active_on_start(bool(body.get("value")))
                    elif op == "mini_size":
                        macros.set_mini_size(body.get("w"), body.get("h"))
                    elif op == "panel":
                        macros.set_panel(body.get("value"))
                    elif op == "show_on_start":
                        macros.set_show_on_start(bool(body.get("value")))
                    else:
                        raise KeyError("operação desconhecida")
                    return self._json(macros.describe())
                if path == "/api/macros/run":
                    return self._json({"result": macros.run(str(body.get("id", "")))})
                if path == "/api/macros/pick":
                    return self._json({"path": macromod.pick_audio_file()})
                if path == "/api/macros/mini":
                    threading.Thread(target=shell.on_open_mini if shell is not None else (lambda: None),
                                     daemon=True).start()
                    return self._json({"ok": True})
                if path == "/api/macros/window":
                    threading.Thread(target=shell.on_open_macros if shell is not None else (lambda: None),
                                     daemon=True).start()
                    return self._json({"ok": True})
            if path == "/api/listen":
                # a aba Receptor escuta a rede (VBAN + descoberta) mesmo sem nenhuma entrada em modo VBAN
                engine.net.listen(8.0)
                return self._json(_streams_payload())
            if path == "/api/reset":
                engine.reset_config()
                if shell is not None:
                    shell.reset()
                if macros is not None:
                    macros.reset()
                self._mark()
                return self._json({"ok": True})
            if path == "/api/show":
                if shell is not None:
                    threading.Thread(target=shell.on_open, daemon=True).start()
                return self._json({"ok": True})
            if path == "/api/restart":
                if shell is None:
                    raise ValueError("indisponível")
                self._json({"ok": True})
                threading.Thread(target=shell.on_restart, daemon=True).start()
                return
            if path == "/api/quit":
                if shell is None:
                    raise ValueError("indisponível")
                self._json({"ok": True})
                threading.Thread(target=shell.on_quit, daemon=True).start()
                return
            if path == "/api/bye":
                if lifecycle:
                    lifecycle.bye()
                return self._json({"ok": True})
            m = re.fullmatch(r"/api/(strip|bus)/([A-Za-z0-9]{1,8})", path)
            if m:
                (engine.set_strip if m[1] == "strip" else engine.set_bus)(m[2], **body)
                self._mark()
                return self._json({"ok": True})
            if path == "/api/options":
                unknown = set(body) - {"block", "exclusive", "rate"}
                if unknown:
                    raise KeyError(f"opção desconhecida: {sorted(unknown)}")
                engine.set_options(block=body.get("block"), exclusive=body.get("exclusive"), rate=body.get("rate"))
                self._mark()
                return self._json({"ok": True})
            if path == "/api/start":
                engine.start()
                self._mark()
                return self._json({"ok": True})
            if path == "/api/stop":
                engine.stop()
                self._mark()
                return self._json({"ok": True})
            if path in ("/api/save", "/api/load", "/api/delete"):
                name = str(body.get("name", "")).strip()
                if not _NAME_RE.match(name) or not name:
                    raise ValueError("nome do preset: 1 a 40 letras, números, espaço, _ ou -")
                f = presets_dir / f"{name}.json"
                if path == "/api/delete":
                    if not f.exists():
                        raise KeyError("preset não encontrado")
                    f.unlink()
                    return self._json({"ok": True})
                if path == "/api/save":
                    presets_dir.mkdir(parents=True, exist_ok=True)
                    engine.save(f)
                    return self._json({"ok": True})
                if not f.exists():
                    raise KeyError("preset não encontrado")
                engine.load(f)
                self._mark()
                return self._json({"ok": True})
            self._err(404, "não encontrado")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True   # as conexões de áudio do OBS não seguram o encerramento
    return srv
