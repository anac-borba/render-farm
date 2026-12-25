# Mudanças

Todas as versões do projeto, da mais nova para a mais antiga.

## 1.4.0 — 25/12/2026

- Correção: "quadros por minuto" agora é calculado no coordenador. Antes, contava só o que a aba tinha visto e mostrava 0 para quem acabava de abrir o painel.
- Bancos de versões anteriores ganham a coluna nova sozinhos.
- Acessibilidade: a máquina fora do ar continua legível, os quadros prontos podem ser percorridos pelo teclado e a demonstração passa pelo axe antes de publicar.

## 1.3.0 — 22/12/2026

- Botão "Baixar vídeo": quando o trabalho termina, o coordenador junta os quadros num MP4 com o FFmpeg.
- O vídeo é gerado uma vez por taxa de quadros e reaproveitado nos pedidos seguintes.
- A imagem do Docker já vem com o FFmpeg.

## 1.2.0 — 22/12/2026

- Docker: imagem com o Blender e `docker-compose.yml` com coordenador e workers; o CI confere que os workers se conectam.
- `--threads` no worker, para limitar os núcleos que o Blender usa.
- O worker espera o coordenador subir em vez de cair na primeira tentativa.
- Medição de ganho com o Blender de verdade (`benchmark/medir.py`): 1,78× com 2 workers.

## 1.1.0 — 22/12/2026

- Teste com o Blender de verdade: renderiza uma cena gerada por script, com dois workers, e roda num job próprio do CI.
- O worker apaga a pasta temporária de cada tarefa ao terminar; antes, elas se acumulavam no cache.

## 1.0.0 — 22/12/2026

Primeira versão estável.

- Coordenador em FastAPI com fila de tarefas por prioridade e reserva com prazo (lease).
- Workers que renderizam com o Blender e devolvem os quadros.
- Quando uma máquina para de responder, os quadros dela voltam para a fila, sem perda nem repetição.
- Painel ao vivo com máquinas, progresso e grade de quadros.
- 19 testes, cobertura de 74%.
