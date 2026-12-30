"""Cada pessoa vê e mexe só no que é dela, e cada máquina baixa só o arquivo da tarefa que está com ela."""
import hashlib
import threading

import pytest
from fastapi.testclient import TestClient

from coordinator import pessoas
from coordinator.api import create_app
from coordinator.scheduler import Farm
from worker.png import png_bytes

T = {"X-Farm-Token": "segredo"}
PNG = png_bytes(4, 4, bytes(48))


@pytest.fixture
def farm(tmp_path):
    return Farm(str(tmp_path / "farm.db"))


@pytest.fixture
def app(farm, tmp_path):
    return create_app(farm, tmp_path, token="segredo")


def entrar(app, token):
    c = TestClient(app)
    assert c.post("/api/login", json={"token": token}).status_code == 200
    return c


def test_cada_pessoa_so_mexe_no_que_e_dela(farm, app):
    ana, bia, chefe = entrar(app, farm.criar_pessoa("Ana")), entrar(app, farm.criar_pessoa("Bia")), entrar(app, "segredo")
    dela = ana.post("/api/jobs?name=Segredo da Ana&simulate=1&start=1&end=1").json()["id"]
    t = farm.lease(farm.register_worker("pc"))
    assert ana.put(f"/api/tasks/{t['task_id']}/frames/1", content=PNG, headers={**T, "X-Task-Token": t["token"]}).status_code == 200
    assert bia.get("/api/jobs/999").json() == bia.get(f"/api/jobs/{dela}").json()
    for metodo, caminho in [("GET", ""), ("GET", "/frames/1.png"), ("GET", "/video.mp4"), ("POST", "/cancel"), ("POST", "/retry")]:
        assert bia.request(metodo, f"/api/jobs/{dela}{caminho}").status_code == 404, caminho
    e = bia.get("/api/state")
    assert "Segredo da Ana" not in e.text and e.json()["jobs"] == [] and e.json()["workers"][0]["ocupada"] and e.json()["workers"][0]["task"] is None
    assert e.json()["eu"] == {"nome": "Bia", "admin": False}
    for quem in (ana, chefe):
        assert [j["name"] for j in quem.get("/api/state").json()["jobs"]] == ["Segredo da Ana"]
        assert quem.get(f"/api/jobs/{dela}/frames/1.png").status_code == 200
    assert ana.post(f"/api/jobs/{dela}/cancel").status_code == 200


def test_quem_nao_administra_nao_passa_na_frente(farm, app):
    ana = entrar(app, farm.criar_pessoa("Ana"))
    assert ana.post("/api/jobs?simulate=1&priority=10").status_code == 403
    assert entrar(app, farm.criar_pessoa("Bia", admin=True)).post("/api/jobs?simulate=1&priority=10").status_code == 201


def test_token_de_pessoa_nao_vira_maquina(farm, app):
    c, token = TestClient(app), farm.criar_pessoa("Ana")
    assert c.post("/api/workers", json={}, headers={"X-Farm-Token": token}).status_code == 401
    assert c.get("/api/state", headers={"X-Farm-Token": token}).status_code == 200


def test_quem_sai_perde_o_acesso_na_hora(farm, app):
    ana = entrar(app, farm.criar_pessoa("Ana"))
    assert ana.get("/api/state").status_code == 200
    cookie = ana.cookies["farm"]
    farm.tirar_pessoa("Ana")
    assert ana.get("/api/state").status_code == 401
    farm.criar_pessoa("Outra Ana")
    nova = TestClient(app, cookies={"farm": cookie})
    assert nova.get("/api/state").status_code == 401, "o acesso antigo não pode valer para quem herdou o número"


def test_cookie_nao_serve_para_virar_outra_pessoa(farm, app):
    ana = entrar(app, farm.criar_pessoa("Ana"))
    ate, quem, marca = ana.cookies["farm"].split(".")
    for falso in (f"{ate}.0.{marca}", f"{ate}.2.{marca}", f"{ate}..{marca}", f"{ate}.{quem}"):
        assert TestClient(app, cookies={"farm": falso}).get("/api/state").status_code == 401, falso


def test_maquina_so_baixa_o_arquivo_da_tarefa_dela(farm, app):
    c, blends = TestClient(app), [b"BLENDER um", b"BLENDER dois"]
    um, dois = (hashlib.sha256(b).hexdigest() for b in blends)
    for b in blends:
        assert c.post("/api/jobs?start=1&end=1", content=b, headers=T).status_code == 201
    pc = farm.register_worker("pc")
    t = farm.lease(pc)
    dela = {**T, "X-Task-Id": str(t["task_id"]), "X-Task-Token": t["token"]}
    assert t["blend_sha"] == um and c.get(f"/api/blends/{um}", headers=dela).content == blends[0]
    assert c.get(f"/api/blends/{dois}", headers=dela).status_code == 409
    assert c.get(f"/api/blends/{um}", headers={**dela, "X-Task-Token": "outro"}).status_code == 409
    assert c.get(f"/api/blends/{um}", headers=T).status_code == 422
    farm.release(t["task_id"], t["token"])
    assert c.get(f"/api/blends/{um}", headers=dela).status_code == 409


def test_banco_guarda_so_a_soma_do_token(farm, tmp_path):
    token = farm.criar_pessoa("Ana")
    farm.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert token.encode() not in (tmp_path / "farm.db").read_bytes()
    with pytest.raises(ValueError, match="já existe"):
        farm.criar_pessoa("Ana")


def test_comando_cria_lista_e_tira(farm, app, tmp_path, capsys):
    pessoas.main(["--data", str(tmp_path), "criar", "Ana"])
    token = capsys.readouterr().out.strip()
    assert entrar(app, token).get("/api/state").status_code == 200
    pessoas.main(["--data", str(tmp_path), "listar"])
    assert capsys.readouterr().out.startswith("Ana, desde")
    pessoas.main(["--data", str(tmp_path), "tirar", "Ana"])
    assert farm.pessoas() == []
    for args in (["tirar", "Ana"], ["criar", " "]):
        with pytest.raises(SystemExit):
            pessoas.main(["--data", str(tmp_path), *args])


def test_banco_da_versao_anterior_ganha_as_colunas_novas(tmp_path):
    import sqlite3
    antigo = sqlite3.connect(tmp_path / "a.db")
    antigo.executescript("""CREATE TABLE jobs (id INTEGER PRIMARY KEY, name TEXT NOT NULL, blend_sha TEXT, simulate INTEGER NOT NULL DEFAULT 0,
      frame_start INTEGER NOT NULL, frame_end INTEGER NOT NULL, chunk INTEGER NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'queued', created_at REAL NOT NULL, started_at REAL, finished_at REAL);
      INSERT INTO jobs (name, simulate, frame_start, frame_end, chunk, created_at) VALUES ('antigo', 1, 1, 1, 1, 0);""")
    antigo.commit()
    antigo.close()
    f = Farm(str(tmp_path / "a.db"))
    assert f.state()["jobs"][0]["pedacos"] == 1 and f.state(dona=1)["jobs"] == []


def test_transmissao_ao_vivo_para_quando_a_pessoa_sai(farm, tmp_path):
    import http.client
    from tests.test_robustez import ligar, porta_livre
    porta, token = porta_livre(), farm.criar_pessoa("Ana")
    desligar = ligar(create_app(farm, tmp_path, token="segredo"), porta)
    c = http.client.HTTPConnection("127.0.0.1", porta, timeout=10)
    c.request("GET", "/api/stream", headers={"X-Farm-Token": token})
    r = c.getresponse()
    assert b'"nome": "Ana"' in r.readline()
    threading.Timer(0.2, lambda: farm.tirar_pessoa("Ana")).start()
    r.read()
    desligar()
