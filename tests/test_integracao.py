"""Sobe o coordenador de verdade, liga três workers e derruba um no meio do trabalho."""
import socket
import threading
import time

import uvicorn

from coordinator.api import create_app
from coordinator.scheduler import Farm
from worker.agent import Agent
from worker.renderers import SimulatedRenderer


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_farm_termina_mesmo_com_um_worker_caindo(tmp_path):
    farm = Farm(str(tmp_path / "farm.db"), lease_ttl=1.5, offline_after=3)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(farm, tmp_path, token="segredo", reap_every=0.2),
                                           port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}"

    agents = [Agent(url, SimulatedRenderer(0.05), f"w{i}", token="segredo", cache_dir=tmp_path / f"c{i}",
                    poll=0.1, heartbeat=0.3, log=lambda *_: None) for i in range(3)]
    for a in agents:
        threading.Thread(target=a.run, daemon=True).start()
    job = farm.create_job("Integração", 1, 60, chunk=4, simulate=True)

    # Derruba o primeiro worker assim que ele estiver no meio de uma tarefa.
    deadline = time.time() + 10
    while agents[0].current is None and time.time() < deadline:
        time.sleep(0.02)
    agents[0].dead.set()

    deadline = time.time() + 40
    while farm.state()["jobs"][0]["status"] != "done" and time.time() < deadline:
        time.sleep(0.2)
    for a in agents[1:]:
        a.stop.set()
    server.should_exit = True

    st = farm.state()["jobs"][0]
    assert st["status"] == "done" and st["frames_done"] == 60
    detail = farm.job_detail(job)
    assert any(t["attempts"] == 2 for t in detail["tasks"]), "a tarefa do worker derrubado devia ter sido refeita"
    assert sorted(detail["frames"]) == list(range(1, 61))
    events = " ".join(e["message"] for e in farm.state()["events"])
    assert "parou de responder" in events
    # Os workers que terminaram não deixam pastas temporárias no cache.
    time.sleep(0.5)
    for i in (1, 2):
        sobras = [p for p in (tmp_path / f"c{i}").iterdir() if p.is_dir()]
        assert sobras == [], f"pastas temporárias esquecidas: {sobras}"


def test_token_errado_e_recusado(tmp_path):
    from fastapi.testclient import TestClient
    app = create_app(Farm(), tmp_path, token="segredo")
    with TestClient(app) as c:
        assert c.post("/api/workers", json={"name": "x"}).status_code == 401
        assert c.post("/api/workers", json={"name": "x"}, headers={"X-Farm-Token": "segredo"}).status_code == 201
        assert c.post("/api/jobs?simulate=true&start=1&end=2", headers={"X-Farm-Token": "errado"}).status_code == 401
        r = c.post("/api/jobs?start=1&end=2", content=b"nao e blend", headers={"X-Farm-Token": "segredo"})
        assert r.status_code == 400


def test_worker_espera_o_coordenador_subir(tmp_path):
    """O worker liga antes do coordenador (como no docker compose) e se registra quando ele sobe."""
    import socket
    import threading
    import time

    import uvicorn

    from coordinator.api import create_app
    from coordinator.scheduler import Farm
    from worker.agent import Agent
    from worker.renderers import SimulatedRenderer

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    porta = s.getsockname()[1]
    s.close()
    w = Agent(f"http://127.0.0.1:{porta}", SimulatedRenderer(0.01), "cedo", cache_dir=tmp_path / "c", poll=0.1, log=lambda *_: None)
    t = threading.Thread(target=w.run, daemon=True)
    t.start()
    time.sleep(1.0)  # o worker já tentou e falhou algumas vezes
    farm = Farm(str(tmp_path / "f.db"))
    srv = uvicorn.Server(uvicorn.Config(create_app(farm, tmp_path), port=porta, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    prazo = time.time() + 15
    while not farm.state()["workers"] and time.time() < prazo:
        time.sleep(0.1)
    w.stop.set()
    srv.should_exit = True
    assert farm.state()["workers"], "o worker devia ter se registrado quando o coordenador subiu"
