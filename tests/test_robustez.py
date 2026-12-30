"""O que pode dar errado numa rede de verdade: queda no meio do envio, arquivo cortado, banco apagado."""
import hashlib
import json
import socket
import threading
import time
import urllib.error
import zlib
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from coordinator import api
from coordinator.api import create_app
from coordinator.scheduler import Farm
from worker.agent import Agent
from worker.png import png_bytes
from worker.renderers import BlenderRenderer, SimulatedRenderer

T = {"X-Farm-Token": "segredo"}
PNG = png_bytes(4, 4, bytes(48))


@pytest.fixture
def farm(tmp_path):
    return Farm(str(tmp_path / "farm.db"))


@pytest.fixture
def cli(farm, tmp_path):
    with TestClient(create_app(farm, tmp_path, token="segredo"), raise_server_exceptions=False) as c:
        yield c


def tarefa(farm, fim=1):
    farm.create_job("x", 1, fim, chunk=fim, simulate=True)
    return farm.lease(farm.register_worker("w", {}))


def enviar(cli, t, corpo, quadro=1):
    return cli.put(f"/api/tasks/{t['task_id']}/frames/{quadro}", content=corpo, headers={**T, "X-Task-Token": t["token"]})


def ligar(app, porta):
    s = uvicorn.Server(uvicorn.Config(app, port=porta, log_level="error"))
    t = threading.Thread(target=s.run, daemon=True)
    t.start()
    while not s.started:
        time.sleep(0.02)

    def desligar():
        s.should_exit = True
        t.join(10)
    return desligar


def porta_livre():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def esperar(cond, prazo=20):
    fim = time.time() + prazo
    while not cond() and time.time() < fim:
        time.sleep(0.05)
    return cond()


@pytest.mark.parametrize("caminho", ["/api/state", "/api/jobs/1", "/api/jobs/1/frames/1.png", "/api/jobs/1/video.mp4", "/api/stream"])
def test_painel_com_token_nao_mostra_nada_sem_entrar(farm, cli, caminho):
    t = tarefa(farm)
    assert enviar(cli, t, PNG).status_code == 200
    assert cli.get(caminho).status_code == 401


def test_entrar_no_painel(farm, cli):
    tarefa(farm)
    assert cli.post("/api/login", json={"token": "errado"}).status_code == 401
    r = cli.post("/api/login", json={"token": "segredo"})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "segredo" not in cookie
    assert cli.get("/api/state").status_code == 200
    assert cli.post("/api/jobs/1/cancel").status_code == 200


def test_cookie_vencido_ou_forjado_nao_entra(cli):
    cli.post("/api/login", json={"token": "segredo"})
    valor = cli.cookies["farm"]
    ate, quem, marca = valor.split(".")
    for falso in (f"{int(ate) + 1}.{quem}.{marca}", f"1.{quem}.{marca}", "x", "", "٣.0.abc", f"{ate}.0.é", f"{ate}.{marca}"):
        cli.cookies.clear()
        assert cli.get("/api/state", headers={"Cookie": f"farm={falso}".encode()}).status_code == 401, falso


def test_token_com_acento_e_corpo_quebrado_nao_viram_erro_500(cli):
    assert cli.post("/api/workers", json={}, headers={"X-Farm-Token": "não".encode("latin-1")}).status_code == 401
    for corpo in (b"", b"{", b"[]", b"null", b"\xff"):
        assert cli.post("/api/workers", content=corpo, headers=T).status_code == 400, corpo


@pytest.mark.parametrize("estrago", [lambda p: p[:len(p) // 2], lambda p: p[:-12], lambda p: p[:45] + bytes([p[45] ^ 1]) + p[46:],
                                     lambda p: p + b"x", lambda p: b"\x89PNG"])
def test_quadro_cortado_ou_alterado_e_recusado(farm, cli, estrago):
    t = tarefa(farm)
    assert enviar(cli, t, estrago(PNG)).status_code == 400
    assert farm.state()["jobs"][0]["frames_done"] == 0


def test_se_o_quadro_nao_for_salvo_ele_nao_conta_como_pronto(farm, cli, monkeypatch):
    t = tarefa(farm)
    original = Path.replace

    def falha(self, destino):
        if str(destino).endswith(".png"):
            raise OSError("disco cheio")
        return original(self, destino)
    monkeypatch.setattr(Path, "replace", falha)
    assert enviar(cli, t, PNG).status_code == 500
    assert farm.state()["jobs"][0]["frames_done"] == 0
    monkeypatch.undo()
    assert enviar(cli, t, PNG).status_code == 200


def test_arquivo_grande_demais_para_antes_de_chegar_inteiro(cli, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "MAX_BLEND", 1000)

    def corpo():
        yield b"BLENDER"
        for _ in range(100):
            yield bytes(500)
    assert cli.post("/api/jobs?start=1&end=1", content=corpo(), headers=T).status_code == 413
    assert list((tmp_path / "blends").iterdir()) == []


def test_aceita_blend_comprimido(cli, tmp_path):
    for corpo in (b"BLENDER-v405", b"\x28\xb5\x2f\xfd resto", b"\x1f\x8b resto"):
        assert cli.post("/api/jobs?start=1&end=1", content=corpo, headers=T).status_code == 201, corpo
        assert (tmp_path / "blends" / f"{hashlib.sha256(corpo).hexdigest()}.blend").read_bytes() == corpo


def test_coordenador_que_cai_no_meio_da_tarefa_nao_gasta_tentativa(tmp_path):
    farm = Farm(str(tmp_path / "farm.db"), lease_ttl=30)
    porta = porta_livre()
    desligar = ligar(create_app(farm, tmp_path, reap_every=0.1), porta)
    farm.create_job("x", 1, 6, chunk=6, simulate=True)
    w = Agent(f"http://127.0.0.1:{porta}", SimulatedRenderer(0.15), "w", cache_dir=tmp_path / "c", poll=0.1, heartbeat=0.2, log=lambda *_: None)
    threading.Thread(target=w.run, daemon=True).start()
    assert esperar(lambda: farm.state()["jobs"][0]["frames_done"] >= 2)
    desligar()
    time.sleep(1)
    desligar = ligar(create_app(farm, tmp_path, reap_every=0.1), porta)
    pronto = esperar(lambda: farm.state()["jobs"][0]["status"] == "done")
    w.stop.set()
    desligar()
    assert pronto
    assert farm.job_detail(1)["tasks"][0]["attempts"] == 1


def test_worker_se_registra_de_novo_se_o_banco_for_apagado(tmp_path):
    porta = porta_livre()
    antigo = Farm(str(tmp_path / "a.db"))
    desligar = ligar(create_app(antigo, tmp_path), porta)
    w = Agent(f"http://127.0.0.1:{porta}", SimulatedRenderer(0.01), "w", cache_dir=tmp_path / "c", poll=0.1, heartbeat=0.2, log=lambda *_: None)
    threading.Thread(target=w.run, daemon=True).start()
    assert esperar(lambda: antigo.state()["workers"])
    desligar()
    novo = Farm(str(tmp_path / "b.db"))
    desligar = ligar(create_app(novo, tmp_path), porta)
    novo.create_job("x", 1, 2, simulate=True)
    ok = esperar(lambda: novo.state()["jobs"][0]["status"] == "done", 10)
    w.stop.set()
    desligar()
    assert ok


def test_blend_que_chega_corrompido_nao_vai_para_o_blender(tmp_path):
    certo = b"BLENDER certo"
    sha = hashlib.sha256(certo).hexdigest()
    farm = Farm()
    (tmp_path / "blends").mkdir()
    (tmp_path / "blends" / f"{sha}.blend").write_bytes(b"BLENDER errado")
    porta = porta_livre()
    desligar = ligar(create_app(farm, tmp_path), porta)
    w = Agent(f"http://127.0.0.1:{porta}", SimulatedRenderer(0), "w", cache_dir=tmp_path / "c", log=lambda *_: None)
    farm.create_job("x", 1, 1, blend_sha=sha)
    dela = farm.lease(farm.register_worker("w"))
    with pytest.raises(RuntimeError, match="corrompido"):
        w._blend(dela)
    (tmp_path / "blends" / f"{sha}.blend").write_bytes(certo)
    assert w._blend(dela).read_bytes() == certo
    desligar()


def test_desligar_o_worker_no_meio_do_quadro_devolve_a_tarefa(tmp_path):
    pedidos = []

    class Interrompido:
        name = "x"

        def render(self, *_):
            w.stop.set()
            raise RuntimeError("Blender falhou: interrompido")
    w = Agent("http://x", Interrompido(), "w", cache_dir=tmp_path, log=lambda *_: None)
    w._req = lambda m, p, *a, **k: pedidos.append(p)
    w._work({"task_id": 1, "token": "t", "frame_start": 1, "frame_end": 2, "job_name": "x", "simulate": 1})
    assert pedidos == ["/api/tasks/1/release"]


def test_blender_nao_executa_scripts_do_arquivo(tmp_path, monkeypatch):
    chamado = []

    class R:
        returncode, stderr, stdout = 0, "", ""

    def run(cmd, **_):
        chamado.extend(cmd)
        (tmp_path / "f_00001.png").write_bytes(PNG)
        return R
    monkeypatch.setattr("worker.renderers.subprocess.run", run)
    BlenderRenderer("blender").render(tmp_path / "a.blend", 1, tmp_path)
    assert chamado.index("--disable-autoexec") < chamado.index("-b")


@pytest.mark.parametrize("campo", [None, 5, [1], {}, "é", 10**30])
def test_campo_de_tipo_errado_tem_resposta_clara(farm, cli, campo):
    t = tarefa(farm)
    w = cli.post("/api/workers", json={"name": campo, "caps": campo}, headers=T)
    assert w.status_code == 201
    assert cli.get("/api/state", headers=T).status_code == 200
    for acao in ("complete", "fail", "release"):
        assert cli.post(f"/api/tasks/{t['task_id']}/{acao}", json={"token": campo}, headers=T).status_code == 409
    assert cli.post(f"/api/workers/{w.json()['id']}/heartbeat", json={"task_id": campo, "token": campo}, headers=T).status_code in (200, 400)


def test_numeros_enormes_nao_viram_erro_500(cli):
    n = 10**30
    for q in (f"start={n}&end={n}", f"priority={n}", f"chunk={n}"):
        assert cli.post(f"/api/jobs?simulate=1&{q}", headers=T).status_code == 422
    assert cli.get(f"/api/jobs/{n}", headers=T).status_code == 400


def test_enviar_o_mesmo_quadro_duas_vezes_conta_uma(farm, cli):
    t = tarefa(farm)
    assert [enviar(cli, t, PNG).status_code for _ in range(2)] == [200, 200]
    assert sum(w["frames_done"] for w in farm.state()["workers"]) == 1
