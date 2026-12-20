#!/usr/bin/env python3
"""
NEXUS Trader Bot 24h — atalho para o NEXUS Engine (nova arquitetura de agentes).

A lógica que morava aqui (EMA20/50 H4 + EMA20 H1 + volume, breakeven, trailing,
ordem direta no MT5) foi reorganizada em `nexus_engine/`:
  regras fixas no código, Claude só aprova ou veta, executor com limites rígidos.

Este arquivo continua existindo porque o `iniciar_bot.vbs` aponta para ele.

O modo vem de NEXUS_MODE no .env:
  paper (padrão) — dados do MT5, ordens numa conta simulada (nada vai para a corretora)
  mt5            — ordens na conta MT5; exige NEXUS_MT5_ENABLED=true e backtest aprovado
Veja nexus_engine/README.md.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nexus_engine.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(["run"]))
