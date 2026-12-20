"""
Painel local do NEXUS Engine. Só leitura: mostra o estado que o engine grava
em runtime/state-<modo>.json. Não envia ordens e não tem botão de execução.

    python -m nexus_engine dashboard            → http://127.0.0.1:8765

Escuta só em 127.0.0.1 (não fica exposto na rede).
"""
from __future__ import annotations

import json
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..config import EngineConfig

INDEX = Path(__file__).with_name("index.html")


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, cfg: EngineConfig, **kwargs):
        self.cfg = cfg
        super().__init__(*args, **kwargs)

    def log_message(self, *_):  # silencia o log por requisição
        return

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            states = {}
            for mode in ("paper", "mt5", "backtest"):
                data = _read_json(self.cfg.runtime_dir / f"state-{mode}.json")
                if data is not None:
                    states[mode] = data
            payload = {
                "preferred": self.cfg.mode,
                "states": states,
                "backtest": _read_json(self.cfg.reports_dir / "latest-backtest.json"),
            }
            return self._send(200, json.dumps(payload).encode(), "application/json")
        return self._send(404, b"not found", "text/plain")


def _read_json(path: Path):
    """None se o arquivo não existe ou está ilegível — um arquivo ruim não derruba o painel."""
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def serve(cfg: EngineConfig, port: int = 8765) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, cfg=cfg))
    print(f"Painel NEXUS em http://127.0.0.1:{port}  (Ctrl+C para sair)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
