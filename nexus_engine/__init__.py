"""
NEXUS Engine — núcleo de trading da NEXUS na arquitetura de agentes.

Princípio: código determinístico decide; o Claude só aprova ou veta.

    Scanner → Volume → Sinal → Sizer → (pré-checagem de risco) → Claude Gate
            → Executor (limites rígidos) → Broker (paper por padrão)
    Stop Guard / Take Profit / Trailing cuidam das posições abertas.
    Logger grava cada decisão em JSONL; o painel lê esse arquivo.

Modos: `backtest` (dados históricos), `paper` (padrão, conta simulada) e `mt5`
(ordens reais na conta MT5; exige configuração explícita — ver config.py).
"""

__version__ = "2.0.0"
