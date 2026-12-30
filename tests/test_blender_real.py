"""Renderiza uma cena de verdade com o Blender, por dois workers, através do coordenador.

Só roda onde o Blender está instalado (no CI, num job próprio).
"""
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import uvicorn

from coordinator.api import create_app
from coordinator.scheduler import Farm
from worker.agent import Agent
from worker.renderers import BlenderRenderer

BLENDER = shutil.which("blender")
pytestmark = pytest.mark.skipif(BLENDER is None, reason="Blender não está instalado")

def _porta():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p

def test_renderiza_uma_cena_de_verdade(tmp_path):
    blend = tmp_path / "cena.blend"
    script = Path(__file__).parent / "blender" / "cena.py"
    subprocess.run([BLENDER, "-b", "--factory-startup", "--python", str(script), "--", str(blend)],
                   check=True, capture_output=True, timeout=300)
    assert blend.read_bytes().startswith(b"BLENDER")

    farm = Farm(str(tmp_path / "farm.db"), lease_ttl=120, offline_after=180)
    porta = _porta()
    servidor = uvicorn.Server(uvicorn.Config(create_app(farm, tmp_path, token="segredo", reap_every=1),
                                             port=porta, log_level="error"))
    threading.Thread(target=servidor.run, daemon=True).start()
    while not servidor.started:
        time.sleep(0.05)
    url = f"http://127.0.0.1:{porta}"

    pedido = urllib.request.Request(f"{url}/api/jobs?name=Cubo&start=1&end=6&chunk=2", data=blend.read_bytes(),
                                    method="POST", headers={"X-Farm-Token": "segredo"})
    with urllib.request.urlopen(pedido) as r:
        assert r.status == 201

    workers = [Agent(url, BlenderRenderer(BLENDER, timeout=300), f"blender{i}", token="segredo",
                     cache_dir=tmp_path / f"cache{i}", poll=0.2, heartbeat=2, log=lambda *_: None) for i in range(2)]
    for w in workers:
        threading.Thread(target=w.run, daemon=True).start()

    prazo = time.time() + 600
    while farm.state()["jobs"][0]["status"] not in ("done", "failed", "canceled") and time.time() < prazo:
        time.sleep(0.5)
    for w in workers:
        w.stop.set()
    servidor.should_exit = True

    trabalho = farm.state()["jobs"][0]
    assert trabalho["status"] == "done" and trabalho["frames_done"] == 6
    quadros = [Path(farm.frame_path(trabalho["id"], f)).read_bytes() for f in range(1, 7)]
    assert all(q.startswith(b"\x89PNG") for q in quadros)
    assert len(set(quadros)) > 1, "o cubo gira, então os quadros deviam ser diferentes"
    feitos_por = {t["worker"] for t in farm.job_detail(trabalho["id"])["tasks"] if t.get("worker")}
    assert len(feitos_por) >= 1


def test_quadro_em_faixas_sai_igual_ao_inteiro(tmp_path):
    from coordinator import png
    from tests.test_pedacos import ler
    blend = tmp_path / "cena.blend"
    script = Path(__file__).parent / "blender" / "cena.py"
    subprocess.run([BLENDER, "-b", "--factory-startup", "--python", str(script), "--", str(blend), "2", "16"],
                   check=True, capture_output=True, timeout=300)
    r = BlenderRenderer(BLENDER, timeout=300)

    def fazer(k, n):
        pasta = tmp_path / f"{n}-{k}"
        pasta.mkdir()
        return r.render(blend, 1, pasta, (k, n)).read_bytes()
    formato, inteiro = ler(fazer(0, 1))
    montado_formato, montado = ler(png.empilhar([fazer(k, 5) for k in range(5)]))
    assert montado_formato == formato, "as faixas não cobrem a imagem toda"
    diferenca = [abs(a - b) for x, y in zip(inteiro, montado) for a, b in zip(x, y)]
    print("maior diferença", max(diferenca), "média", sum(diferenca) / len(diferenca))
    assert sum(diferenca) / len(diferenca) < 1
