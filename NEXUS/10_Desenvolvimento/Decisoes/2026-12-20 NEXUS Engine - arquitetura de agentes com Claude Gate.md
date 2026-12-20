---
tipo: decisao
status: proposta
data: 2026-12-20
projeto: NEXUS
tags:
  - dev/decisao
relacionado:
  - "[[NEXUS Engine]]"
  - "[[2026-12-20 executar_ordens.py]]"
  - "[[2026-07-06 Risk Judge unificado e Visao Geral real]]"
---

# Decisão: NEXUS Engine — regras fixas no código, Claude só aprova ou veta

## Contexto
Inspiração num vídeo de um "Grok Bot" com painel de agentes (scanner, volume,
news, sizer, executor, stop guard, take profit, logger) que operava perpétuos
de cripto com 60% do caixa por entrada a 10x. O risco do vídeo é inviável (6x a
banca exposta numa posição), e um LLM não deve apertar o botão: é lento e não
dá a mesma resposta duas vezes.

O `nexus_bot_24h.py` já tinha uma estratégia determinística (EMA20/50 H4 +
EMA20 H1 + volume), mas mandava ordem direto para o MT5, tinha a senha da conta
demo como valor padrão no código e não tinha modo de simulação nem backtest.
Análise anterior mostrou expectativa negativa da estratégia.

## Opções consideradas
1. **LLM decide a entrada** (como no vídeo): não reproduzível, lento, sem como validar.
2. **Manter o bot e só acrescentar o Claude**: continuaria sem paper, sem backtest e com credencial no código.
3. **Engine novo em agentes, com o Claude como filtro de veto**: a mesma estratégia, testável, paper por padrão.

## Decisão
Opção 3, no pacote `nexus_engine/`:
- Scanner, volume, sinal, lote, stop, alvo e trailing por regra fixa.
- Claude Gate recebe sinal + manchetes e responde só `approve`/`veto`; falha fechada.
- Executor refaz todas as checagens (as do ordem_segura: SL obrigatório, lote por
  risco, 2 posições, correlação por moeda, trava diária) e exige a aprovação do gate.
- `paper` é o padrão. `mt5` exige `NEXUS_MT5_ENABLED=true` + backtest aprovado
  (≥100 operações, expectativa > +0,05R, PF > 1,10) + recusa conta real sem flag.
- Tetos rígidos no código: risco 2%/operação, 5 posições, 6%/dia.

## Consequências
- Positivas: dá para medir a vantagem antes de automatizar; nenhuma ordem sem stop;
  credenciais fora do repositório; painel local com o status de cada agente.
- Negativas: com o engine em `paper`, o `nexus_bot_24h.py` para de operar a conta
  MT5 até alguém ligar o modo `mt5`. Posições abertas pelo bot antigo (magic 20260701)
  não são gerenciadas pelo engine (continuam protegidas pelo SL/TP do servidor).
- A revisitar quando: o backtest com dados reais do MT5 sair aprovado, e depois de
  algumas semanas de paper com resultado consistente com o backtest.
