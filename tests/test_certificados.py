"""Cada máquina prova quem é, e uma máquina cancelada sai na hora, sem mexer nas outras."""
import json
import ssl
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn

from coordinator import certificados as c
from coordinator.api import create_app
from coordinator.scheduler import Farm
from coordinator.tls import configurar
from tests.test_integracao import free_port
from worker.agent import Agent
from worker.renderers import SimulatedRenderer

calado = lambda *_: None


@pytest.fixture
def farm_tls(tmp_path):
    certs = tmp_path / "certs"
    c.iniciar(certs, ["localhost", "127.0.0.1"])
    farm = Farm(str(tmp_path / "farm.db"), lease_ttl=5, offline_after=5)
    porta = free_port()
    servidor = uvicorn.Server(configurar(create_app(farm, tmp_path, token="segredo", reap_every=0.2, certs=certs), certs, port=porta, log_level="error"))
    threading.Thread(target=servidor.run, daemon=True).start()
    while not servidor.started:
        time.sleep(0.05)
    yield farm, certs, f"https://localhost:{porta}"
    servidor.should_exit = True


def pedir(url, metodo="GET", corpo=None, pasta=None, ca=None, cabecalhos=None):
    ctx = Agent._identidade(pasta) if pasta else ssl.create_default_context(cafile=str(ca))
    req = urllib.request.Request(url, method=metodo, data=json.dumps(corpo).encode() if corpo is not None else None, headers=cabecalhos or {})
    try:
        with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
            t = r.read()
            return r.status, json.loads(t) if t else None
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())["detail"]


def test_farm_renderiza_com_certificados(farm_tls, tmp_path):
    farm, certs, url = farm_tls
    agentes = [Agent(url, SimulatedRenderer(0.02), "nome inventado", cache_dir=tmp_path / f"c{i}", poll=0.1, heartbeat=0.3, log=calado,
                     certs=c.maquina(certs, f"PC {i}")) for i in range(2)]
    for a in agentes:
        threading.Thread(target=a.run, daemon=True).start()
    farm.create_job("Com TLS", 1, 24, chunk=4, simulate=True)
    fim = time.time() + 30
    while farm.state()["jobs"][0]["status"] != "done" and time.time() < fim:
        time.sleep(0.1)
    for a in agentes:
        a.stop.set()
    assert farm.state()["jobs"][0]["status"] == "done"
    assert {w["name"] for w in farm.state()["workers"]} == {"PC 0", "PC 1"}, "vale o nome do certificado"


def test_so_entra_quem_tem_certificado(farm_tls, tmp_path):
    _, certs, url = farm_tls
    ca = certs / "ca.crt"
    codigo, motivo = pedir(f"{url}/api/workers", "POST", {"name": "x"}, ca=ca, cabecalhos={"X-Farm-Token": "segredo"})
    assert codigo == 401 and "certificado" in motivo, "nem o token certo substitui o certificado"

    outra = tmp_path / "outra"
    c.iniciar(outra, ["localhost"])
    falso = c.maquina(outra, "PC 0")
    (falso / "ca.crt").write_bytes(ca.read_bytes())
    with pytest.raises((urllib.error.URLError, OSError)):
        pedir(f"{url}/api/workers", "POST", {"name": "x"}, pasta=falso)

    assert pedir(f"{url}/api/state", ca=ca)[0] == 401
    assert pedir(f"{url}/api/state", ca=ca, cabecalhos={"X-Farm-Token": "segredo"})[0] == 200, "o painel continua com o token"
    assert pedir(f"{url}/api/state", pasta=c.maquina(certs, "Curiosa"))[0] == 401, "máquina que renderiza não abre o painel"


def test_uma_maquina_nao_usa_o_worker_nem_a_tarefa_da_outra(farm_tls):
    farm, certs, url = farm_tls
    ana, bia = c.maquina(certs, "Ana"), c.maquina(certs, "Bia")
    farm.create_job("x", 1, 4, chunk=4, simulate=True)
    da_ana = pedir(f"{url}/api/workers", "POST", {"name": "Bia"}, pasta=ana)[1]["id"]
    assert pedir(f"{url}/api/workers/{da_ana}/lease", "POST", pasta=bia)[0] == 404
    tarefa = pedir(f"{url}/api/workers/{da_ana}/lease", "POST", pasta=ana)[1]
    rota = f"{url}/api/tasks/{tarefa['task_id']}/fail"
    assert pedir(rota, "POST", {"token": tarefa["token"]}, pasta=bia)[0] == 409, "nem com a ficha da tarefa"
    assert pedir(rota, "POST", {"token": tarefa["token"]}, pasta=ana)[0] == 200


def test_cancelar_vale_na_hora_e_so_para_ela(farm_tls):
    _, certs, url = farm_tls
    ana, bia = c.maquina(certs, "Máquina da Ana"), c.maquina(certs, "Bia")
    contexto_ana = certs.parent / "copia-da-ana"
    contexto_ana.mkdir()
    for f in ana.iterdir():
        (contexto_ana / f.name).write_bytes(f.read_bytes())
    assert pedir(f"{url}/api/workers", "POST", {}, pasta=contexto_ana)[0] == 201
    c.cancelar(certs, "Máquina da Ana")
    codigo, motivo = pedir(f"{url}/api/workers", "POST", {}, pasta=contexto_ana)
    assert codigo == 403 and "cancelado" in motivo
    assert pedir(f"{url}/api/workers", "POST", {}, pasta=bia)[0] == 201
    assert pedir(f"{url}/api/workers", "POST", {}, pasta=c.maquina(certs, "Máquina da Ana"))[0] == 201, "dá para emitir outro depois"


def test_o_worker_nao_confia_em_quem_finge_ser_o_coordenador(farm_tls, tmp_path):
    _, certs, _ = farm_tls
    ana, bia = c.maquina(certs, "Ana"), c.maquina(certs, "Bia")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(bia / "maquina.crt", bia / "maquina.key")
    import http.server
    s = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    s.socket = ctx.wrap_socket(s.socket, server_side=True)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    with pytest.raises(urllib.error.URLError, match="certificate verify failed"):
        pedir(f"https://localhost:{s.server_port}/", pasta=ana)
    s.shutdown()


def test_certificados_no_disco(tmp_path):
    with pytest.raises(c.Erro, match="iniciar"):
        c.maquina(tmp_path / "nada", "x")
    c.iniciar(tmp_path, ["localhost"])
    ca = (tmp_path / "ca.crt").read_bytes()
    c.iniciar(tmp_path, ["localhost", "10.0.0.2"])
    assert (tmp_path / "ca.crt").read_bytes() == ca, "refazer o do coordenador não derruba as máquinas"
    p = c.maquina(tmp_path, "../../Fora daqui")
    assert p.parent == tmp_path / "maquinas"
    assert (p / "maquina.key").stat().st_mode & 0o777 == 0o600 and not (p / "ca.key").exists()
    for ruim in ("...", ""):
        with pytest.raises(c.Erro):
            c.maquina(tmp_path, ruim)
    with pytest.raises(c.Erro, match="já existe"):
        c.maquina(tmp_path, "fora daqui")
    with pytest.raises(ValueError, match="https"):
        Agent("http://localhost:1", None, "x", certs=p)
