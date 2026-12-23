"""Mede quanto a render farm acelera uma renderização de verdade com o Blender.

Renderiza a mesma animação com 1, 2, ... workers e compara o tempo total. Cada worker
usa só 1 núcleo (-t 1), como se fosse uma máquina separada de um núcleo: assim a
medição mostra o ganho da distribuição e o custo da coordenação, e não a disputa de
vários Blenders pelos mesmos núcleos.

Uso: python benchmark/medir.py --quadros 24 --workers 1 2
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import uvicorn  # noqa: E402

from coordinator.api import create_app  # noqa: E402
from coordinator.scheduler import Farm  # noqa: E402
from worker.agent import Agent  # noqa: E402
from worker.renderers import BlenderRenderer  # noqa: E402

RAIZ = Path(__file__).resolve().parent.parent


def porta_livre():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def rodada(blender, blend, quadros, n_workers, pasta):
    farm = Farm(str(pasta / "farm.db"), lease_ttl=120, offline_after=180)
    porta = porta_livre()
    srv = uvicorn.Server(uvicorn.Config(create_app(farm, pasta, token="t", reap_every=1), port=porta, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        time.sleep(0.05)
    url = f"http://127.0.0.1:{porta}"
    req = urllib.request.Request(f"{url}/api/jobs?name=Medida&start=1&end={quadros}&chunk=2", data=blend.read_bytes(),
                                 method="POST", headers={"X-Farm-Token": "t"})
    urllib.request.urlopen(req).close()
    agentes = [Agent(url, BlenderRenderer(blender, timeout=600, threads=1), f"w{i}", token="t",
                     cache_dir=pasta / f"cache{i}", poll=0.1, heartbeat=2, log=lambda *_: None) for i in range(n_workers)]
    inicio = time.perf_counter()
    for a in agentes:
        threading.Thread(target=a.run, daemon=True).start()
    while farm.state()["jobs"][0]["status"] not in ("done", "failed", "canceled"):
        time.sleep(0.1)
    total = time.perf_counter() - inicio
    for a in agentes:
        a.stop.set()
    srv.should_exit = True
    job = farm.state()["jobs"][0]
    assert job["status"] == "done", job
    return total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quadros", type=int, default=24)
    ap.add_argument("--workers", type=int, nargs="+", default=[1, 2])
    ap.add_argument("--amostras", type=int, default=32, help="amostras do Cycles por pixel")
    ap.add_argument("--saida", default=str(RAIZ / "docs" / "medicao.json"))
    a = ap.parse_args()
    blender = shutil.which("blender") or sys.exit("Blender não encontrado")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        blend = tmp / "cena.blend"
        subprocess.run([blender, "-b", "--factory-startup", "--python", str(RAIZ / "tests" / "blender" / "cena.py"), "--",
                        str(blend), str(a.quadros), str(a.amostras)], check=True, capture_output=True, timeout=300)
        resultados = []
        for n in a.workers:
            pasta = tmp / f"rodada{n}"
            pasta.mkdir()
            t = rodada(blender, blend, a.quadros, n, pasta)
            resultados.append({"workers": n, "segundos": round(t, 1)})
            print(f"{n} worker(s): {t:.1f} s", flush=True)
    base = resultados[0]["segundos"] * resultados[0]["workers"]
    for r in resultados:
        r["aceleracao"] = round(resultados[0]["segundos"] / r["segundos"], 2)
        r["eficiencia"] = round(base / (r["segundos"] * r["workers"]), 2)
    info = {"quadros": a.quadros, "amostras": a.amostras, "nucleos_da_maquina": os.cpu_count(),
            "blender": subprocess.run([blender, "--version"], capture_output=True, text=True).stdout.splitlines()[0],
            "resultados": resultados}
    Path(a.saida).write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(info, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
