# Mudanças

Todas as versões do projeto, da mais nova para a mais antiga.

## 1.0.0 — 22/12/2026

Primeira versão estável.

- Coordenador em FastAPI com fila de tarefas por prioridade e reserva com prazo (lease).
- Workers que renderizam com o Blender e devolvem os quadros.
- Quando uma máquina para de responder, os quadros dela voltam para a fila, sem perda nem repetição.
- Painel ao vivo com máquinas, progresso e grade de quadros.
- 19 testes, cobertura de 74%.
