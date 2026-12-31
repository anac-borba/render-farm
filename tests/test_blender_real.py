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


def _cena(tmp_path, quadros=6, som=None):
    blend = tmp_path / "cena.blend"
    script = Path(__file__).parent / "blender" / "cena.py"
    subprocess.run([BLENDER, "-b", "--factory-startup", "--python", str(script), "--", str(blend), str(quadros), "2", *([str(som)] if som else [])],
                   check=True, capture_output=True, timeout=300)
    return blend


def test_um_blender_so_para_varios_quadros(tmp_path, monkeypatch):
    blend, r = _cena(tmp_path), BlenderRenderer(BLENDER, timeout=300)
    abertos, original = [], subprocess.Popen
    monkeypatch.setattr("worker.renderers.subprocess.Popen", lambda *a, **k: abertos.append(a) or original(*a, **k))
    quadros = [r.render(blend, f, tmp_path).read_bytes() for f in (1, 4, 6)]
    assert len(abertos) == 1 and len(set(quadros)) == 3
    r._processo.kill()
    r._processo.wait()
    assert r.render(blend, 1, tmp_path).read_bytes() == quadros[0], "voltar ao quadro 1 dá a mesma imagem, mesmo com o Blender reaberto"
    assert len(abertos) == 2
    r.fechar()


def test_arquivo_quebrado_conta_o_motivo_e_nao_trava(tmp_path):
    ruim, r = tmp_path / "ruim.blend", BlenderRenderer(BLENDER, timeout=120)
    ruim.write_bytes(b"BLENDER" + b"\0" * 50)
    with pytest.raises(RuntimeError, match="Blender"):
        r.render(ruim, 1, tmp_path)
        r.render(tmp_path / "nao-existe.blend", 1, tmp_path)
    assert r._processo is None or r._processo.poll() is None
    r.fechar()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="sem FFmpeg")
def test_som_da_cena(tmp_path):
    tom = tmp_path / "tom.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=440:duration=3", str(tom)], check=True)
    r = BlenderRenderer(BLENDER, timeout=300)
    flac, fps = r.som(_cena(tmp_path, 24, tom), 1, 24, tmp_path)
    assert flac.read_bytes().startswith(b"fLaC") and fps == 24
    dura = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(flac)], capture_output=True, text=True).stdout)
    assert abs(dura - 1) < 0.1, "só o trecho do trabalho"
    r.fechar()
    assert r.som(_cena(tmp_path, 24), 1, 24, tmp_path) is None
    r.fechar()
