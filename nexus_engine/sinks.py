"""
Espelho opcional no Supabase — mantém a Visão Geral do painel React (tabelas
`trades` e `bankroll_history`, source='nexus_mt5') alimentada como o
nexus_bot_24h fazia.

Só liga no modo `mt5` e só com SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY +
NEXUS_USER_ID no ambiente. No paper, nada vai para o Supabase: a constraint
`trades_source_chk` só aceita nexus/manual/nexus_mt5 e misturar operação
simulada com a conta confundiria o painel.

Falha de rede nunca para o robô — vira aviso no log.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from .models import Account, ClosedTrade, OrderIntent, Position

logger = logging.getLogger("nexus.supabase")


def _session(hour: int) -> str:
    if hour >= 22 or hour < 7:
        return "asian"
    if hour < 12:
        return "london"
    if hour < 16:
        return "overlap"
    if hour < 21:
        return "new_york"
    return "off"


class SupabaseSink:
    def __init__(self, client, user_id: str, magic: int):
        self.sb = client
        self.user_id = user_id
        self.magic = magic

    @classmethod
    def from_env(cls, mode: str, magic: int) -> "SupabaseSink | None":
        url = os.environ.get("SUPABASE_URL", "").strip()
        key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        user = os.environ.get("NEXUS_USER_ID", "").strip()
        if mode != "mt5" or not (url and key and user):
            return None
        try:
            from supabase import create_client
            client = create_client(url, key)
        except ImportError:
            logger.warning("pacote supabase não instalado; espelho no Supabase desligado")
            return None
        except Exception as exc:  # noqa: BLE001 — config errada do espelho não pode impedir o robô
            logger.warning("Supabase não configurou (%s); espelho desligado", exc)
            return None
        return cls(client, user, magic)

    def on_fill(self, pos: Position, intent: OrderIntent) -> None:
        now = datetime.now(timezone.utc)
        self._run(lambda: self.sb.table("trades").insert({
            "user_id": self.user_id, "created_at": now.isoformat(), "time": now.isoformat(),
            "source": "nexus_mt5", "position_id": pos.id, "symbol": pos.symbol, "asset": pos.symbol,
            "direction": pos.side, "type": pos.side, "volume": pos.volume, "entry_price": pos.entry,
            "stop_loss": pos.sl, "take_profit": pos.tp, "status": "open", "timeframe": "H1",
            "pattern": "EMA20/50", "session": _session(now.hour), "magic": self.magic,
            "ai_reasoning": intent.gate.reason if intent.gate else None,
        }).execute(), "abertura")

    def on_close(self, t: ClosedTrade) -> None:
        self._run(lambda: self.sb.table("trades").update({
            "status": "closed", "result": t.pnl, "close_price": t.exit, "pnl": t.pnl,
            "close_reason": t.reason, "closed_at": t.closed_at.isoformat(),
        }).eq("user_id", self.user_id).eq("position_id", t.position_id).execute(), "fechamento")

    def on_account(self, a: Account) -> None:
        self._run(lambda: self.sb.table("bankroll_history").insert({
            "user_id": self.user_id, "balance": a.balance, "equity": a.equity,
            "margin_level": a.margin_level, "currency": a.currency,
            "account_type": "practice" if a.is_demo else "real", "source": "nexus_mt5",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }).execute(), "snapshot de conta")

    @staticmethod
    def _run(fn, what: str) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Supabase (%s) falhou: %s", what, exc)
