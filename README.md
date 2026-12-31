# Render farm

[![Testes](https://github.com/anac-borba/render-farm/actions/workflows/testes.yml/badge.svg)](https://github.com/anac-borba/render-farm/actions/workflows/testes.yml)
![Cobertura 74%](https://img.shields.io/badge/cobertura-74%25-a3b130)
![Python](https://img.shields.io/badge/python-3.11+-3776AB)
![Licença MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-555)

*Read in English: [README.en.md](README.en.md)*

Divide a renderização de uma animação do Blender entre vários computadores. Uma máquina coordena a fila; as outras pegam pedaços do trabalho, renderizam e devolvem os quadros. Se uma máquina cai no meio, o trabalho dela volta para a fila e outra termina.

**[Abrir a demonstração](https://anac-borba.github.io/render-farm/)**: o coordenador de verdade, em Python, roda no navegador com o Pyodide, e três máquinas simuladas renderizam e caem.

<img src="docs/demo.gif" alt="Painel ao vivo: três máquinas renderizam os quadros, uma cai no meio e os quadros dela voltam para a fila" width="100%">

Na imagem, o MacBook foi derrubado com `kill -9` no meio de uma tarefa. Depois de 8 segundos sem sinal, os quadros 36 a 40 voltaram para a fila e foram renderizados por outra máquina.

## O problema

Renderizar uma animação leva horas num computador só, mas quase todo mundo tem mais de uma máquina parada. Juntar todas parece simples, até que uma delas desliga no meio, a internet cai ou um worker atrasado tenta entregar um quadro que outro já refez. Este projeto é sobre lidar com essas falhas sem perder nem duplicar trabalho.

## Como funciona

```mermaid
flowchart LR
  painel["Painel<br/>navegador"] -- "ao vivo (SSE)" --> coord["Coordenador<br/>FastAPI + SQLite"]
  w1["Worker<br/>PC"] -- "pede tarefa, envia quadros" --> coord
  w2["Worker<br/>MacBook"] --> coord
  w3["Worker<br/>nuvem"] --> coord
  w1 -. "blender -b" .-> b1[("Blender")]
```

1. Um trabalho é dividido em tarefas de alguns quadros cada.
2. Cada worker pede uma tarefa e recebe um **empréstimo** com prazo (30 s por padrão) e uma **ficha** única.
3. Enquanto renderiza, o worker manda batimentos que renovam o prazo.
4. Se os batimentos param, o empréstimo vence e a tarefa volta para a fila, de preferência para outra máquina.
5. Um quadro pesado pode ser dividido em faixas: cada máquina faz uma, e o coordenador junta.
6. Quadros e conclusão só são aceitos com a ficha atual. Um worker que volta atrasado é recusado e não sobrescreve o trabalho de quem assumiu.
7. Uma tarefa que falha 3 vezes é marcada como falha, sem travar o resto do trabalho, e pode ser reenviada pelo painel.

## Quanto acelera

Medição real com o Blender 4.0 ([`benchmark/medir.py`](benchmark/medir.py)) numa máquina do GitHub Actions: uma animação de 24 quadros no Cycles, com cada worker limitado a 1 núcleo (`--threads 1`), como se cada um fosse uma máquina separada.

| Workers | Tempo total | Aceleração | Eficiência |
| --- | --- | --- | --- |
| 1 | 14,1 s | 1,00× | 100% |
| 2 | 7,5 s | 1,88× | 94% |
| 4 | 6,6 s | 2,14× | 53% |

Com quatro, a máquina do teste já não tem um núcleo físico livre para cada worker, então a conta mede a disputa entre eles, e não a farm.

O Blender fica aberto entre os quadros. Antes, abria do zero a cada um: numa cena leve de 24 quadros, em que abrir custa mais que renderizar, um worker foi de 11,4 s para 1,8 s. Em cenas pesadas, o ganho é menor. Para repetir, rode o fluxo *Testes* à mão no Actions.

## Decisões

| Decisão | Motivo | Custo |
|---|---|---|
| Empréstimo com prazo, em vez de perguntar se o worker está vivo | Funciona mesmo quando a máquina some sem avisar, sem depender de conexão aberta | Uma máquina que cai segura a tarefa até o prazo vencer |
| Ficha nova a cada empréstimo (*fencing token*) | Impede que um worker atrasado sobrescreva quadros de quem assumiu a tarefa | Uma coluna e uma verificação a mais em cada envio |
| SQLite com transações travadas | Um coordenador só, sem servidor de banco para instalar, e nenhuma tarefa entregue duas vezes | O coordenador é ponto único de falha; para vários, eu usaria Postgres com `SELECT … FOR UPDATE SKIP LOCKED` |
| Worker só com a biblioteca padrão do Python | Instala em qualquer máquina com Python, sem `pip` | Um pouco mais de código HTTP escrito à mão |
| Um certificado por máquina, em vez de um token por máquina | O segredo nunca viaja pela rede, e a máquina também confere quem é o coordenador | Uma pasta para copiar em cada máquina, e a biblioteca `cryptography` no coordenador |
| Workers pedem tarefa (*pull*), em vez do coordenador empurrar | Cada máquina puxa no seu ritmo, e as mais rápidas naturalmente fazem mais | Uma consulta a cada 2 s quando a fila está vazia |
| O quadro só conta depois de conferido e salvo | Um PNG cortado pela rede ou um disco cheio viraria um buraco no vídeo final | Conferir as somas de cada PNG recebido |
| O worker repete o envio enquanto o coordenador está fora | Reiniciar o coordenador não joga fora o quadro que acabou de ser renderizado | A máquina fica esperando em vez de pegar outra tarefa |
| Dividir o quadro em faixas horizontais, e não em quadrados | O PNG guarda a imagem linha por linha, então dá para juntar sem decodificar tudo e sem biblioteca de imagem: só a primeira linha de cada faixa é refeita | Uma faixa pode ser bem mais pesada que outra |
| Trabalho de outra pessoa responde "não encontrado", e não "proibido" | A resposta não conta que ele existe | Quem errou o número não sabe por quê |
| Desligar com Ctrl+C devolve a tarefa sem contar como falha | Desligar uma máquina não deve punir a tarefa | — |

## Testes

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

São 105 testes. Os do agendador usam um relógio falso para simular o tempo passando. O de integração sobe o coordenador de verdade, liga três workers, derruba um no meio e confere que os 60 quadros chegam, sem faltar nem repetir.

Uma vez por semana, um [fluxo de ataque](.github/workflows/ataque.yml) liga uma cópia com dados inventados e a ataca com pedidos aleatórios (Schemathesis) e com o OWASP ZAP.

Dois testes usam o **Blender de verdade**. Num, uma cena com um cubo girando vai pela API e dois workers renderizam os 6 quadros com o Cycles. No outro, um quadro feito em cinco faixas é comparado, ponto por ponto, com o mesmo quadro feito inteiro. No CI, ele roda num job próprio que instala o Blender; em máquinas sem Blender, é pulado.

## Rodar

**Demonstração com três máquinas simuladas**, que derruba uma no meio:

```bash
pip install -r requirements.txt
python demo.py
```

Depois, abra http://localhost:8000.

**Com o Blender de verdade, em vários computadores da mesma rede:**

```bash
# na máquina que coordena
python -m coordinator --token um-segredo

# em cada máquina que renderiza (precisa do Blender instalado)
python -m worker --server http://IP-DO-COORDENADOR:8000 --name "PC da sala" --token um-segredo
```

Envie o `.blend` pelo painel. Os quadros prontos ficam em `dados/frames/`. Quando o trabalho termina, o botão **Baixar vídeo** junta tudo num MP4 a 24 quadros por segundo, com o [FFmpeg](https://ffmpeg.org). Se a cena tiver som, ele entra no vídeo, e a taxa passa a ser a da cena. Para outra taxa, use `/api/jobs/1/video.mp4?fps=30`: o som acelera ou desacelera junto.

### Um acesso para cada pessoa

O token da farm administra tudo. Para dividir a farm com alguém, crie um acesso separado:

```bash
python -m coordinator.pessoas --data dados criar "Ana"    # mostra o token dela uma vez
python -m coordinator.pessoas --data dados tirar "Ana"    # vale na hora, com a farm rodando
```

Cada pessoa vê, baixa e cancela só os próprios trabalhos. Se uma máquina estiver ocupada com o trabalho de outra, o painel diz só isso. Quem não administra também não passa um trabalho na frente. O banco guarda a soma do token, e não o token.

### Um quadro pesado em várias máquinas

Em **Pedaços por quadro**, escolha em quantas faixas dividir cada quadro, até 32. Serve para uma imagem só, que antes ocupava uma máquina enquanto as outras esperavam.

Efeitos que olham a imagem inteira, como brilho no compositor e redução de ruído, podem deixar emendas entre as faixas. Nesses casos, desligue o efeito ou aplique depois.

### Um certificado por máquina

O token viaja sem criptografia e é igual para todas. Fora da rede de casa, use HTTPS com os dois lados identificados:

```bash
# na máquina que coordena
python -m coordinator.certificados iniciar --enderecos localhost,192.168.0.10
python -m coordinator.certificados maquina "PC da sala"      # cria certs/maquinas/pc-da-sala
python -m coordinator --certs certs --token um-segredo

# no PC da sala, depois de copiar a pasta dele
python -m worker --server https://192.168.0.10:8000 --certs pc-da-sala

# para tirar uma máquina, com a farm rodando e sem mexer nas outras
python -m coordinator.certificados cancelar "PC da sala"
```

Cada máquina só mexe nas próprias tarefas, e o certificado dela não abre o painel nem serve para fingir ser o coordenador. O painel continua com o token, e o navegador avisa que não conhece a autoridade até você instalar o `ca.crt`. Guarde o `ca.key`: quem tem esse arquivo cria máquinas novas.

### Quadros direto num armazenamento

Com muitas máquinas ou quadros grandes, o coordenador vira gargalo. Com `--s3`, cada worker envia o quadro direto para um armazenamento compatível com o S3, como o MinIO na sua própria rede:

```bash
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...
python -m coordinator --token um-segredo --s3 s3://farm/quadros --s3-endereco http://192.168.0.10:9000
```

As chaves ficam só no coordenador. O worker recebe um endereço assinado que vale 15 minutos e só aceita aquele arquivo, com aquele tamanho e aquela soma. Na AWS, o armazenamento é cobrado.

### Com Docker

```bash
FARM_TOKEN=segredo docker compose up --build    # coordenador + 2 workers numa máquina
```

Em várias máquinas, rode o coordenador numa delas e, em cada uma das outras, `docker run -e FARM_TOKEN=segredo render-farm python -m worker --server http://IP-DO-COORDENADOR:8000`. A imagem já traz o Blender. O CI sobe o compose e confere que os dois workers se conectam.

## Limites

- Sem `--s3`, os quadros passam pelo coordenador. Com ele, quadros divididos em pedaços continuam passando, porque alguém precisa juntar as faixas.
- Sem `--certs`, a conexão é HTTP simples e todas as máquinas usam o mesmo token. Quem tem esse token administra a farm.
- Os certificados valem um ano. Uma máquina só baixa o `.blend` da tarefa que está com ela, mas quem controla uma máquina vê os arquivos que ela renderiza.
- O vídeo final precisa do FFmpeg instalado na máquina que coordena.

## Estrutura

```
coordinator/   fila (scheduler.py), API (api.py), certificados (certificados.py, tls.py), pessoas (pessoas.py), vídeo final (video.py), armazenamento (s3.py) e painel (static/)
worker/        agente, renderizadores (Blender e simulado) e gravador de PNG
tests/         testes do agendador e de integração
demo.py        demonstração com três workers simulados
```

## Análise dos dados

As mudanças das tarefas entram no meu [armazém de dados](https://github.com/anac-borba/armazem-de-dados), que mostra qual máquina rende mais e quanto tempo se perde com falhas.

Por enquanto ele usa um cenário simulado, que roda o código deste projeto.

## Licença

MIT. Veja [LICENSE](LICENSE).

Quer contribuir? Veja o [CONTRIBUTING.md](CONTRIBUTING.md).
