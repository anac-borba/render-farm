"""O som da cena entra no vídeo, no tamanho certo, e não atrapalha quando falta."""
import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from coordinator.api import create_app
from coordinator.scheduler import Farm
from worker.png import png_bytes

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="sem FFmpeg")

def flac(tmp_path, segundos):
    alvo = tmp_path / "tom.flac"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=440:duration={segundos}", str(alvo)], check=True)
    return alvo.read_bytes()

def farm_pronta(tmp_path, som=None, fps=12):
    c = TestClient(create_app(Farm(), tmp_path))
    blend = b"BLENDER" + b"\0" * 20
    job = c.post("/api/jobs?name=Curta&start=1&end=24&chunk=12", content=blend).json()["id"]
    wid = c.post("/api/workers", json={"name": "w"}).json()["id"]
    vistos = []
    for _ in range(2):
        t = c.post(f"/api/workers/{wid}/lease").json()
        vistos.append(t["som"])
        for f in range(t["frame_start"], t["frame_end"] + 1):
            c.put(f"/api/tasks/{t['task_id']}/frames/{f}", content=png_bytes(32, 20, bytes([f * 9, 80, 120]) * 640), headers={"X-Task-Token": t["token"]})
        if t["som"] and som:
            r = c.put(f"/api/tasks/{t['task_id']}/som", content=som, headers={"X-Task-Token": t["token"], "X-Fps": str(fps)})
            assert r.status_code == 200, r.text
        assert c.post(f"/api/tasks/{t['task_id']}/complete", json={"token": t["token"]}).status_code == 200
    assert vistos == [[1, 24], None], "só a primeira tarefa cuida do som"
    return c, job

def faixas(tmp_path, conteudo):
    mp4 = tmp_path / "saida.mp4"
    mp4.write_bytes(conteudo)
    lido = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(mp4)], capture_output=True, text=True).stdout)
    return {s["codec_type"]: s for s in lido["streams"]}

@pytest.mark.parametrize("pedido,segundos", [("", 2.0), ("?fps=24", 1.0), ("?fps=4", 6.0)])
def test_som_acompanha_a_taxa_do_video(tmp_path, pedido, segundos):
    c, job = farm_pronta(tmp_path, flac(tmp_path, 2))
    f = faixas(tmp_path, c.get(f"/api/jobs/{job}/video.mp4{pedido}").content)
    assert abs(float(f["video"]["duration"]) - segundos) < 0.05
    assert abs(float(f["audio"]["duration"]) - segundos) < 0.15

def test_cena_sem_som_continua_saindo(tmp_path):
    c, job = farm_pronta(tmp_path)
    f = faixas(tmp_path, c.get(f"/api/jobs/{job}/video.mp4").content)
    assert set(f) == {"video"} and f["video"]["r_frame_rate"] == "24/1"

def test_som_de_quem_nao_tem_a_tarefa_e_recusado(tmp_path):
    c = TestClient(create_app(Farm(), tmp_path))
    c.post("/api/jobs?name=x&start=1&end=2", content=b"BLENDER" + b"\0" * 20)
    wid = c.post("/api/workers", json={"name": "w"}).json()["id"]
    t = c.post(f"/api/workers/{wid}/lease").json()
    url = f"/api/tasks/{t['task_id']}/som"
    assert c.put(url, content=b"fLaC1", headers={"X-Task-Token": "outra", "X-Fps": "24"}).status_code == 409
    assert c.put(url, content=b"RIFF1", headers={"X-Task-Token": t["token"], "X-Fps": "24"}).status_code == 400
    assert c.put(url, content=b"fLaC1", headers={"X-Task-Token": t["token"], "X-Fps": "0"}).status_code == 422
