"""O vídeo final: só sai de um trabalho completo, com todos os quadros e na taxa pedida."""
import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from coordinator import video
from coordinator.api import create_app
from coordinator.scheduler import Farm
from worker.png import png_bytes

precisa_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="sem FFmpeg")


def farm_com_quadros(tmp_path, ate=12, w=33, h=21):
    farm = Farm()
    c = TestClient(create_app(farm, tmp_path))
    job = c.post("/api/jobs?name=Curta&simulate=true&start=5&end=16&chunk=12").json()["id"]
    wid = c.post("/api/workers", json={"name": "w"}).json()["id"]
    t = c.post(f"/api/workers/{wid}/lease").json()
    for k in range(ate):
        png = png_bytes(w, h, bytes([k * 20, 80, 120]) * (w * h))
        r = c.put(f"/api/tasks/{t['task_id']}/frames/{5 + k}", content=png, headers={"X-Task-Token": t["token"]})
        assert r.status_code == 200
    if ate == 12:
        assert c.post(f"/api/tasks/{t['task_id']}/complete", json={"token": t["token"]}).status_code == 200
    return c, job


@precisa_ffmpeg
def test_video_tem_todos_os_quadros_na_taxa_pedida(tmp_path):
    c, job = farm_com_quadros(tmp_path)  # 33×21: lados ímpares, que o H.264 não aceita
    r = c.get(f"/api/jobs/{job}/video.mp4?fps=12")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
    mp4 = tmp_path / "saida.mp4"
    mp4.write_bytes(r.content)
    s = json.loads(subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(mp4)],
                                  capture_output=True, text=True).stdout)["streams"][0]
    assert (s["nb_read_frames"], s["r_frame_rate"], s["width"], s["height"]) == ("12", "12/1", 32, 20)


@precisa_ffmpeg
def test_segundo_pedido_reaproveita_o_video(tmp_path, monkeypatch):
    c, job = farm_com_quadros(tmp_path)
    assert c.get(f"/api/jobs/{job}/video.mp4").status_code == 200
    monkeypatch.setattr(video.subprocess, "run", lambda *a, **k: pytest.fail("codificou de novo"))
    assert c.get(f"/api/jobs/{job}/video.mp4").status_code == 200


def test_trabalho_incompleto_nao_vira_video(tmp_path):
    c, job = farm_com_quadros(tmp_path, ate=7)
    assert c.get(f"/api/jobs/{job}/video.mp4").status_code == 409
    assert c.get("/api/jobs/999/video.mp4").status_code == 404


def test_sem_ffmpeg_explica_o_que_fazer(tmp_path, monkeypatch):
    c, job = farm_com_quadros(tmp_path)
    monkeypatch.setattr(video.shutil, "which", lambda _: None)
    r = c.get(f"/api/jobs/{job}/video.mp4")
    assert r.status_code == 503 and "FFmpeg" in r.json()["detail"]


def test_taxa_absurda_e_recusada(tmp_path):
    c, job = farm_com_quadros(tmp_path)
    assert c.get(f"/api/jobs/{job}/video.mp4?fps=0").status_code == 422
