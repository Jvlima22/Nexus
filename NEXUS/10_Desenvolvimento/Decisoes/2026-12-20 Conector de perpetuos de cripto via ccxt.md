---
tipo: decisao
status: proposta
data: 2026-12-20
projeto: NEXUS
tags:
  - dev/decisao
relacionado:
  - "[[NEXUS Engine]]"
  - "[[ccxt]]"
  - "[[2026-12-20 NEXUS Engine - arquitetura de agentes com Claude Gate]]"
---

# Decisão: perpétuos de cripto no NEXUS Engine via ccxt, Bybit testnet como padrão

## Contexto
O vídeo que inspirou o [[NEXUS Engine]] operava perpétuos de cripto; o engine só
falava com o MT5. Pedido: um conector de corretora de perpétuos com dados em tempo
real, sem mudar a regra central (código decide, Claude só aprova/veta) e sem copiar
o risco do vídeo (60% do caixa a 10x).

## Opções consideradas
1. **SDK de uma corretora só** (ex.: pybit): menos camadas, mas prende o projeto a uma corretora.
2. **ccxt**: uma interface para dezenas de corretoras, REST e websocket (ccxt.pro).
3. Corretora padrão: Binance (sandbox de futuros saiu do ccxt), Hyperliquid (exige
   chave privada de carteira), **Bybit** (testnet completa, TP/SL anexado na entrada).

## Escolha
ccxt com Bybit como padrão. `NEXUS_MARKET=crypto` troca só o feed; paper continua o
padrão; `NEXUS_MODE=crypto` manda ordem na testnet com `NEXUS_CRYPTO_ENABLED=true`;
rede real exige `NEXUS_CRYPTO_TESTNET=false` + `NEXUS_ALLOW_REAL_ACCOUNT=true` +
backtest aprovado. Alavancagem padrão 2x com teto rígido 3x, margem isolada,
entrada LIMIT IOC no preço aprovado, stop obrigatório na corretora (sem stop a
posição é fechada), funding contra a posição acima de 0,05%/período = veto.

## Consequências
- Mesmo engine e mesmos testes de risco para forex e cripto; cripto roda 24/7.
- Chave de API só no ambiente (`CRYPTO_API_KEY`/`CRYPTO_API_SECRET`), sem permissão de saque.
- Funding não entra no P&L do paper/backtest (limitação conhecida).
- Fora da Bybit o stop é uma ordem reduce-only separada e o engine confia no registro.
- Não testado contra a testnet de verdade ainda: a rede do ambiente de desenvolvimento
  bloqueou os servidores das corretoras; só testes com corretora falsa.
