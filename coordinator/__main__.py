"""Inicia o coordenador: python -m coordinator --port 8000 --data dados --token segredo"""
import argparse
import os
from pathlib import Path

import uvicorn

from .api import create_app
from .s3 import Armazem
from .scheduler import Farm

p = argparse.ArgumentParser(description="Coordenador da render farm")
p.add_argument("--host", default="0.0.0.0")
p.add_argument("--port", type=int, default=8000)
p.add_argument("--data", default="dados", help="pasta para o banco, os .blend e os quadros")
p.add_argument("--token", default=os.environ.get("FARM_TOKEN"), help="segredo que os workers precisam enviar")
p.add_argument("--certs", type=Path, help="pasta criada por coordinator.certificados; liga HTTPS e só aceita máquinas com certificado")
p.add_argument("--lease-ttl", type=float, default=30.0, help="segundos sem sinal até a tarefa voltar para a fila")
p.add_argument("--max-attempts", type=int, default=3)
p.add_argument("--s3", help="guarda os quadros num armazenamento compatível com o S3, como s3://balde/pasta")
p.add_argument("--s3-endereco", help="endereço do armazenamento, se não for o da AWS")
a = p.parse_args()

os.makedirs(a.data, exist_ok=True)
farm = Farm(os.path.join(a.data, "farm.db"), lease_ttl=a.lease_ttl, max_attempts=a.max_attempts,
            offline_after=max(10.0, a.lease_ttl / 2))
armazem = Armazem.do_ambiente(a.s3, a.s3_endereco) if a.s3 else None
app = create_app(farm, a.data, a.token, certs=a.certs, armazem=armazem)
if not a.token:
    print("Atenção: sem --token, qualquer pessoa da rede abre o painel" + ("." if a.certs else " e qualquer máquina entra como worker."))
if a.certs:
    from .tls import configurar
    uvicorn.Server(configurar(app, a.certs, host=a.host, port=a.port, log_level="warning")).run()
else:
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
