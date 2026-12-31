"""Os quadros vão direto para o armazenamento, e o coordenador só confere."""
import base64
import hashlib
import os
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
import uvicorn

from coordinator.api import create_app
from coordinator.s3 import Armazem
from coordinator.scheduler import Farm
from worker.agent import Agent
from worker.png import png_bytes
from worker.renderers import SimulatedRenderer

class Falso(BaseHTTPRequestHandler):
    guardados: dict = {}
    recusar = 0

    def log_message(self, *a):
        pass

    def _nome(self):
        return urlsplit(self.path).path

    def do_PUT(self):
        corpo = self.rfile.read(int(self.headers["Content-Length"]))
        if Falso.recusar:
            Falso.recusar -= 1
            return self._fim(503)
        if base64.b64encode(hashlib.sha256(corpo).digest()).decode() != self.headers["x-amz-checksum-sha256"]:
            return self._fim(400)
        Falso.guardados[self._nome()] = corpo
        self._fim(200)

    def do_HEAD(self):
        corpo = Falso.guardados.get(self._nome())
        self._fim(404 if corpo is None else 200, b"" if corpo is None else corpo, so_tamanho=True)

    def do_GET(self):
        corpo = Falso.guardados.get(self._nome())
        self._fim(404 if corpo is None else 200, corpo or b"")

    def _fim(self, codigo, corpo=b"", so_tamanho=False):
        self.send_response(codigo)
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        if not so_tamanho:
            self.wfile.write(corpo)

@pytest.fixture
def balde():
    real = os.environ.get("S3_DE_TESTE")
    if real:
        yield Armazem(f"s3://farm/{uuid.uuid4().hex}", real, chave=os.environ["AWS_ACCESS_KEY_ID"], segredo=os.environ["AWS_SECRET_ACCESS_KEY"])
        return
    Falso.guardados, Falso.recusar = {}, 0
    s = ThreadingHTTPServer(("127.0.0.1", 0), Falso)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield Armazem("s3://farm/quadros", f"http://127.0.0.1:{s.server_port}", chave="k", segredo="s")
    s.shutdown()

def _porta():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def test_assinatura_igual_a_da_biblioteca_oficial(monkeypatch):
    botocore = pytest.importorskip("botocore")
    from botocore import auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials
    agora = 1_798_000_000
    monkeypatch.setattr(auth, "get_current_datetime", lambda *a, **k: __import__("datetime").datetime.fromtimestamp(agora, __import__("datetime").UTC), raising=False)
    cab = {"content-type": "image/png", "x-amz-checksum-sha256": "abc="}
    a = Armazem("s3://balde/meus quadros", regiao="sa-east-1", chave="AKIA", segredo="segredo/+", sessao="s=ss/", relogio=lambda: agora)
    nosso = a.assinar("PUT", a.nome("7", "00001-ç.png"), cab, 300)
    pedido = AWSRequest("PUT", nosso.split("?")[0], headers=cab)
    auth.S3SigV4QueryAuth(Credentials("AKIA", "segredo/+", "s=ss/"), "s3", "sa-east-1", expires=300).add_auth(pedido)
    def partes(u):
        return dict(p.split("=", 1) for p in urlsplit(u).query.split("&"))
    oficial = partes(pedido.url)
    if oficial["X-Amz-Date"] != partes(nosso)["X-Amz-Date"]:
        pytest.skip(f"esta versão do botocore ({botocore.__version__}) não deixa fixar o relógio")
    assert partes(nosso) == oficial

def test_farm_inteira_com_quadros_fora_do_coordenador(tmp_path, balde):
    farm, porta = Farm(str(tmp_path / "farm.db"), lease_ttl=20), _porta()
    srv = uvicorn.Server(uvicorn.Config(create_app(farm, tmp_path, token="t", armazem=balde), port=porta, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        time.sleep(0.02)
    url = f"http://127.0.0.1:{porta}"
    job = farm.create_job("Curta", 1, 12, 4, simulate=True)
    Falso.recusar = 1
    ws = [Agent(url, SimulatedRenderer(0.01, w=64, h=36), f"w{i}", token="t", cache_dir=tmp_path / f"c{i}", poll=0.05, heartbeat=1, log=lambda *_: None) for i in range(2)]
    for w in ws:
        threading.Thread(target=w.run, daemon=True).start()
    prazo = time.time() + 40
    while farm.job_detail(job)["job"]["status"] != "done" and time.time() < prazo:
        time.sleep(0.05)
    for w in ws:
        w.stop.set()
    assert farm.job_detail(job)["job"]["status"] == "done"
    pasta = tmp_path / "frames" / str(job)
    assert not list(pasta.glob("*.png")), "nenhum quadro passou pelo coordenador"
    def baixar(caminho):
        with urllib.request.urlopen(urllib.request.Request(url + caminho, headers={"X-Farm-Token": "t"})) as r:
            return r.read()
    assert baixar(f"/api/jobs/{job}/frames/3.png").startswith(b"\x89PNG")
    if shutil.which("ffmpeg"):
        assert b"ftyp" in baixar(f"/api/jobs/{job}/video.mp4")[:12]
    srv.should_exit = True

def test_so_o_arquivo_combinado_entra(tmp_path, balde):
    from fastapi.testclient import TestClient
    farm = Farm()
    c = TestClient(create_app(farm, tmp_path, armazem=balde))
    farm.create_job("x", 1, 2, 2, simulate=True)
    t = c.post(f"/api/workers/{farm.register_worker('w')}/lease").json()
    assert t["direto"] is True
    ficha, png = {"X-Task-Token": t["token"]}, png_bytes(4, 4, b"\1" * 48)
    soma = base64.b64encode(hashlib.sha256(png).digest()).decode()
    base = f"/api/tasks/{t['task_id']}/frames"
    v = c.post(f"{base}/1/envio", json={"soma": soma, "tamanho": len(png)}, headers=ficha).json()
    assert c.post(f"{base}/1/pronto", json={"chave": v["chave"], "tamanho": len(png)}, headers=ficha).status_code == 400, "ainda não enviou"
    trocado = png_bytes(4, 4, b"\2" * 48)[:len(png)].ljust(len(png), b"\0")
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(urllib.request.Request(v["endereco"], data=trocado, method="PUT", headers=v["cabecalhos"]))
    urllib.request.urlopen(urllib.request.Request(v["endereco"], data=png, method="PUT", headers=v["cabecalhos"])).close()
    assert c.post(f"{base}/2/pronto", json={"chave": v["chave"], "tamanho": len(png)}, headers=ficha).status_code == 400, "a chave é de outro quadro"
    assert c.post(f"{base}/1/pronto", json={"chave": v["chave"], "tamanho": len(png)}, headers=ficha).status_code == 200
    assert c.post(f"{base}/9/envio", json={"soma": soma, "tamanho": 1}, headers=ficha).status_code == 400
    assert c.post(f"{base}/1/envio", json={"soma": soma, "tamanho": 1}, headers={"X-Task-Token": "outra"}).status_code == 409
    assert c.post(f"{base}/1/envio", json={"soma": "../..", "tamanho": 1}, headers=ficha).status_code == 400

def test_configuracao_incompleta_explica(monkeypatch):
    with pytest.raises(ValueError, match="AWS_ACCESS_KEY_ID"):
        Armazem("s3://balde")
    with pytest.raises(ValueError, match="s3://"):
        Armazem("https://balde", chave="k", segredo="s")
