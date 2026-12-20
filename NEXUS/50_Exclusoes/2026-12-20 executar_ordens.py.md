---
tipo: exclusao
data: 2026-12-20
escopo: executar_ordens.py
motivo: ordens manuais fixas e senha da conta no código
tags:
  - exclusao
relacionado:
  - "[[2026-12-20 NEXUS Engine - arquitetura de agentes com Claude Gate]]"
---

# Excluído: executar_ordens.py

## O que foi removido
Script que abria 10 ordens com SL/TP digitados à mão (análise H1 de 30/06/2026)
direto no MT5, com login e senha da conta demo escritos no código.

## Quando
2026-12-20

## Por quê
Rodar o arquivo por engano abria 10 posições com preços de junho. A senha estava
num repositório público. A execução agora passa só pelo [[NEXUS Engine]], com
risco rechecado no executor.

## O que aprendi
Ordem manual não deve virar script versionado; e credencial nunca vai como
valor padrão no código.

## Como reverter (se precisar)
- Commit: o arquivo está no histórico do `main` antes deste PR.
- Reproduzir: não recomendado; use o engine.
