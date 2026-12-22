"""Inicia o coordenador: python -m coordinator --port 8000 --data dados --token segredo"""
import argparse
import os

import uvicorn

from .api import create_app
from .scheduler import Farm

p = argparse.ArgumentParser(description="Coordenador da render farm")
p.add_argument("--host", default="0.0.0.0")
p.add_argument("--port", type=int, default=8000)
p.add_argument("--data", default="dados", help="pasta para o banco, os .blend e os quadros")
p.add_argument("--token", default=os.environ.get("FARM_TOKEN"), help="segredo que os workers precisam enviar")
p.add_argument("--lease-ttl", type=float, default=30.0, help="segundos sem sinal até a tarefa voltar para a fila")
p.add_argument("--max-attempts", type=int, default=3)
a = p.parse_args()

os.makedirs(a.data, exist_ok=True)
farm = Farm(os.path.join(a.data, "farm.db"), lease_ttl=a.lease_ttl, max_attempts=a.max_attempts,
            offline_after=max(10.0, a.lease_ttl / 2))
if not a.token:
    print("Atenção: sem --token, qualquer máquina da rede pode se registrar como worker.")
uvicorn.run(create_app(farm, a.data, a.token), host=a.host, port=a.port, log_level="warning")
