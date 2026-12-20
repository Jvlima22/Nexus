#!/usr/bin/env python3
"""
NEXUS Daily Trader Bot — atalho para um ciclo único do NEXUS Engine.

O `agendar_bot.ps1` agenda este arquivo uma vez por dia; ele roda um ciclo do
engine e sai. A estratégia e as travas agora ficam em `nexus_engine/`.
Modo pelo NEXUS_MODE do .env (padrão paper — nada vai para a corretora).
Veja nexus_engine/README.md.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nexus_engine.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(["run", "--once"]))
