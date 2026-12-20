"""
Logger — grava cada decisão de cada agente em JSONL (uma linha por evento) e
mantém o status atual de cada agente para o painel. Nada aqui decide nada.
"""
from __future__ import annotations

import json
import logging
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import to_jsonable, utcnow

logger = logging.getLogger("nexus.journal")

AGENTS = (
    "scanner", "volume", "signals", "news", "claude_gate", "sizer",
    "risk", "executor", "stop_guard", "take_profit", "logger",
)


class Journal:
    def __init__(self, path: Path | None, keep: int = 300):
        self.path = Path(path) if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.recent: deque[dict] = deque(maxlen=keep)
        self.agents: dict[str, dict[str, Any]] = {
            a: {"status": "idle", "last": None, "time": None, "count": 0} for a in AGENTS
        }
        self.clock: datetime | None = None  # no backtest, o tempo é o da barra

    def event(self, agent: str, kind: str, message: str, **data: Any) -> dict:
        when = self.clock or utcnow()
        row = {"t": when.isoformat(), "agent": agent, "kind": kind, "msg": message, **to_jsonable(data)}
        self.recent.append(row)
        st = self.agents.setdefault(agent, {"status": "idle", "last": None, "time": None, "count": 0})
        st.update(status=kind, last=message, time=row["t"], count=st["count"] + 1)
        if self.path:
            try:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            except OSError as exc:  # disco cheio/arquivo travado: registra no log e segue
                logger.error("journal indisponível (%s): %s", self.path, exc)
        log = logger.warning if kind in ("veto", "refused", "error", "halt") else logger.info
        log("[%s] %s: %s", agent, kind, message)
        return row
