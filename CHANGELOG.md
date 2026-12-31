# Mudanças

Todas as versões do projeto, da mais nova para a mais antiga.

## Próxima versão

- O Blender fica aberto entre os quadros, em vez de abrir do zero a cada um. Ele fecha quando a fila esvazia ou o arquivo muda.
- O vídeo final leva o som da cena.
- `--s3`: os quadros vão direto da máquina para um armazenamento compatível com o S3, sem passar pelo coordenador.
- Um acesso para cada pessoa (`python -m coordinator.pessoas`), que vê e mexe só nos próprios trabalhos.
- **Segurança:** uma máquina só baixa o `.blend` da tarefa que está com ela. Antes, baixava qualquer um. Atualize o coordenador e os workers juntos.
- Um quadro pesado pode ser dividido em até 32 faixas, feitas por máquinas diferentes.
- A sessão do painel mudou de formato, então é preciso entrar de novo uma vez.
- **Correção:** campos de tipo errado, fichas com acento e números enormes davam erro 500. Agora a resposta diz o que está errado.
- **Segurança:** HTTPS com um certificado por máquina (`--certs`), no lugar do token igual para todas. Uma máquina só mexe nas próprias tarefas e pode ser cancelada com a farm rodando.

## 1.5.0 — 25/12/2026

- **Segurança:** com `--token`, o painel agora pede o token. Antes, qualquer pessoa na rede via os trabalhos, os quadros e o vídeo. O navegador guarda uma sessão assinada de 30 dias, e não o token. Quem consulta `/api/state` por script precisa enviar `X-Farm-Token`.
- **Segurança:** o Blender roda com `--disable-autoexec`, e o painel tem uma política que só executa o próprio script.
- Correção: arquivos `.blend` salvos com compressão eram recusados.
- Correção: um quadro cortado no caminho era aceito. Agora o coordenador confere as somas do PNG.
- Correção: se o disco falhasse ao salvar o quadro, ele contava como pronto mesmo sem existir.
- Correção: uma queda do coordenador durante o envio gastava uma tentativa da tarefa. O worker agora repete o envio.
- Correção: se o banco fosse apagado, os workers ligados nunca mais recebiam tarefas. Agora se registram de novo.
- Correção: Ctrl+C no meio de um quadro do Blender contava como falha.
- O `.blend` baixado é conferido pelo SHA-256 e, dos dois lados, vai para o disco aos poucos em vez de caber inteiro na memória.
- `/healthz` para monitoramento, usado também pelo Docker Compose.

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
