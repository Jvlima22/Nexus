---
tipo: ferramenta
categoria: trading
status: ativa
tags:
  - ferramenta
  - trading/mt5
criado: 2026-12-20
relacionado:
  - "[[2026-12-20 NEXUS Engine - arquitetura de agentes com Claude Gate]]"
---

# NEXUS Engine

## O que é
Núcleo de trading em agentes (`nexus_engine/`): regras fixas decidem, o Claude só aprova ou veta.

## Para que uso
Backtest da estratégia EMA20/50 H4 + EMA20 H1, paper trading com dados do MT5 e,
depois de validado, execução na conta MT5.

## Como acessar
- CLI: `python -m nexus_engine backtest|run|dashboard|export-mt5|export-crypto|crypto-check|gate-test|reset-risk`
- Painel: http://127.0.0.1:8765 (só leitura)
- Auth: MT5 em `MT5_LOGIN`/`MT5_PASSWORD`/`MT5_SERVER` no `.env`; Claude via `ant auth login` ou `ANTHROPIC_API_KEY`

## Comandos / endpoints frequentes
```
python -m nexus_engine export-mt5 --out dados --bars 8000
python -m nexus_engine backtest --data dados
python -m nexus_engine run
python -m nexus_engine dashboard
```

## Pegadinhas
- `NEXUS_MODE=mt5` não liga sozinho: precisa `NEXUS_MT5_ENABLED=true` e backtest aprovado.
- O gate falha fechado: sem credencial da Anthropic, todo sinal é vetado.
- Estado e relatórios ficam em `runtime/` (fora do git).
- Cripto: `NEXUS_MARKET=crypto` (paper com preço real) ou `NEXUS_MODE=crypto` + `NEXUS_CRYPTO_ENABLED=true` (testnet). Ver [[ccxt]] e [[2026-12-20 Conector de perpetuos de cripto via ccxt]].

## Alternativas consideradas
- Ver [[2026-12-20 NEXUS Engine - arquitetura de agentes com Claude Gate]].
