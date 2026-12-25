"""Inicia um worker: python -m worker --server http://192.168.0.10:8000 --name "PC da sala" --token segredo"""
import argparse
import os
import signal
import socket

from .agent import Agent
from .renderers import BlenderRenderer, SimulatedRenderer

p = argparse.ArgumentParser(description="Worker da render farm")
p.add_argument("--server", required=True)
p.add_argument("--name", default=socket.gethostname())
p.add_argument("--token", default=os.environ.get("FARM_TOKEN"))
p.add_argument("--certs", help="pasta desta máquina, criada no coordenador por coordinator.certificados")
p.add_argument("--blender", help="caminho do Blender, se não estiver no PATH")
p.add_argument("--simulate", type=float, metavar="SEG", help="não usa o Blender: simula SEG segundos por quadro")
p.add_argument("--threads", type=int, help="núcleos que o Blender pode usar (padrão: todos)")
p.add_argument("--cache", help="pasta para guardar os .blend baixados")
a = p.parse_args()

renderer = SimulatedRenderer(a.simulate, hue=(hash(a.name) % 100) / 100) if a.simulate else BlenderRenderer(a.blender, threads=a.threads)
agent = Agent(a.server, renderer, a.name, a.token, a.cache, certs=a.certs)


def bye(*_):
    print(f"[{a.name}] desligando: devolvendo a tarefa atual…")
    agent.stop.set()


signal.signal(signal.SIGINT, bye)
signal.signal(signal.SIGTERM, bye)
agent.run()
