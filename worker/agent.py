"""Worker: pede tarefas ao coordenador, renderiza e envia os quadros. Usa só a biblioteca padrão."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import shutil
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

QUEDAS = (OSError, http.client.HTTPException)

class Lost(Exception):
    """A tarefa deixou de ser deste worker (cancelada ou entregue a outro)."""

def _sha256(path: Path) -> str:
    soma = hashlib.sha256()
    with path.open("rb") as f:
        while parte := f.read(1 << 20):
            soma.update(parte)
    return soma.hexdigest()

class Agent:
    def __init__(self, server: str, renderer, name: str, token: str | None = None,
                 cache_dir: str | Path | None = None, poll: float = 2.0, heartbeat: float = 3.0, log=print,
                 certs: str | Path | None = None):
        self.server = server.rstrip("/")
        self.renderer, self.name, self.token = renderer, name, token
        self.cache = Path(cache_dir or tempfile.mkdtemp(prefix="farm-"))
        self.cache.mkdir(parents=True, exist_ok=True)
        self.tls = self._identidade(Path(certs)) if certs else None
        if certs and not self.server.startswith("https://"):
            raise ValueError("com --certs, o endereço do coordenador precisa começar com https://")
        self.poll, self.hb_every, self.log = poll, heartbeat, log
        self.stop = threading.Event()
        self.dead = threading.Event()
        self.worker_id = None
        self.current = None
        self.lost = False
        self.conferidos = set()

    @staticmethod
    def _identidade(pasta: Path) -> ssl.SSLContext:
        c = ssl.create_default_context(cafile=str(pasta / "ca.crt"))
        c.minimum_version = ssl.TLSVersion.TLSv1_3
        c.load_cert_chain(pasta / "maquina.crt", pasta / "maquina.key")
        return c

    def _req(self, method: str, path: str, body=None, raw: bytes | None = None, headers=None, destino: Path | None = None):
        h = {"X-Farm-Token": self.token or "", **(headers or {})}
        data = raw
        if body is not None:
            data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(self.server + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60, context=self.tls) as r:
                if destino:
                    with destino.open("wb") as f:
                        shutil.copyfileobj(r, f)
                    return None
                content = r.read()
                if r.status == 204 or not content:
                    return None
                return json.loads(content) if r.headers.get_content_type() == "application/json" else content
        except urllib.error.HTTPError as e:
            if e.code == 409:
                raise Lost(e.read().decode(errors="replace")) from None
            raise

    def _insistir(self, *args, **kwargs):
        """Repete o pedido enquanto o problema for da rede ou do coordenador, e não do pedido em si."""
        espera = 0.5
        while True:
            try:
                return self._req(*args, **kwargs)
            except QUEDAS as e:
                if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                    raise
                if self.dead.is_set() or self.stop.is_set():
                    raise
                if self.lost:
                    raise Lost("tarefa cancelada ou reatribuída") from None
                self.log(f"[{self.name}] coordenador inacessível ({e}); nova tentativa em {espera:g} s")
                self.stop.wait(espera)
                espera = min(espera * 2, 10)

    def _registrar(self) -> None:
        self.lost = False
        self.worker_id = self._insistir("POST", "/api/workers", {"name": self.name, "caps": {"renderer": self.renderer.name}})["id"]
        self.log(f"[{self.name}] registrado como {self.worker_id}")

    def run(self) -> None:
        try:
            self._registrar()
            threading.Thread(target=self._heartbeats, daemon=True).start()
            while not (self.stop.is_set() or self.dead.is_set()):
                self.lost = False
                try:
                    task = self._insistir("POST", f"/api/workers/{self.worker_id}/lease")
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise
                    self.log(f"[{self.name}] o coordenador não me conhece mais; registrando de novo")
                    self._registrar()
                    continue
                if task:
                    self._work(task)
                else:
                    self._fechar()
                    self.stop.wait(self.poll)
        except QUEDAS:
            if not (self.stop.is_set() or self.dead.is_set()):
                raise
        finally:
            self._fechar()

    def _fechar(self) -> None:
        getattr(self.renderer, "fechar", lambda: None)()

    def _heartbeats(self) -> None:
        while not (self.stop.is_set() or self.dead.is_set()):
            t = self.current
            try:
                r = self._req("POST", f"/api/workers/{self.worker_id}/heartbeat",
                              {"task_id": t["task_id"] if t else None, "token": t["token"] if t else None})
                if t and r and not r.get("task_valid"):
                    self.lost = True
            except Exception:
                pass
            self.stop.wait(self.hb_every)

    def _blend(self, task) -> Path | None:
        if task["simulate"]:
            return None
        sha = task["blend_sha"]
        path = self.cache / f"{sha}.blend"
        if sha in self.conferidos and path.exists():
            return path
        if not path.exists() or _sha256(path) != sha:
            tmp = path.with_suffix(".part")
            self._insistir("GET", f"/api/blends/{sha}", destino=tmp,
                           headers={"X-Task-Id": str(task["task_id"]), "X-Task-Token": task["token"]})
            if _sha256(tmp) != sha:
                tmp.unlink()
                raise RuntimeError("o arquivo .blend chegou corrompido")
            tmp.replace(path)
        self.conferidos.add(sha)
        return path

    def _entregar(self, task, frame: int, png: bytes, segundos: float) -> None:
        caminho = f"/api/tasks/{task['task_id']}/frames/{frame}"
        ficha = {"X-Task-Token": task["token"], "X-Render-Seconds": f"{segundos:.3f}"}
        if not task.get("direto"):
            self._insistir("PUT", caminho, raw=png, headers={**ficha, "Content-Type": "image/png"})
            return
        while True:
            vaga = self._insistir("POST", f"{caminho}/envio", {"soma": base64.b64encode(hashlib.sha256(png).digest()).decode(), "tamanho": len(png)}, headers=ficha)
            try:
                with urllib.request.urlopen(urllib.request.Request(vaga["endereco"], data=png, method="PUT", headers=vaga["cabecalhos"]), timeout=60):
                    break
            except QUEDAS as e:
                if self.dead.is_set() or self.stop.is_set() or (isinstance(e, urllib.error.HTTPError) and e.code < 500 and e.code != 403):
                    raise
                if self.lost:
                    raise Lost("tarefa cancelada ou reatribuída") from None
                self.log(f"[{self.name}] o armazenamento não respondeu ({e}); nova tentativa")
                self.stop.wait(1)
        self._insistir("POST", f"{caminho}/pronto", {"chave": vaga["chave"], "tamanho": len(png)}, headers=ficha)

    def _som(self, task, blend, out: Path) -> None:
        """Sem som, o vídeo ainda sai. Por isso uma falha aqui não derruba a tarefa."""
        if not hasattr(self.renderer, "som"):
            return
        try:
            achado = self.renderer.som(blend, *task["som"], out)
            if achado:
                self._insistir("PUT", f"/api/tasks/{task['task_id']}/som", raw=achado[0].read_bytes(),
                               headers={"X-Task-Token": task["token"], "X-Fps": f"{achado[1]:.6f}", "Content-Type": "audio/flac"})
        except Lost:
            raise
        except Exception as e:
            self.log(f"[{self.name}] o vídeo vai sair sem som: {e}")

    def _work(self, task) -> None:
        tid, tok = task["task_id"], task["token"]
        self.current, self.lost = task, False
        out = Path(tempfile.mkdtemp(dir=self.cache))
        self.log(f"[{self.name}] quadros {task['frame_start']}–{task['frame_end']} de “{task['job_name']}”")
        try:
            blend = self._blend(task)
            for f in range(task["frame_start"], task["frame_end"] + 1):
                if self.dead.is_set():
                    return
                if self.lost:
                    raise Lost("tarefa cancelada ou reatribuída")
                if self.stop.is_set():
                    self._req("POST", f"/api/tasks/{tid}/release", {"token": tok})
                    return
                t0 = time.monotonic()
                png = self.renderer.render(blend, f, out, (task.get("pedaco", 0), task.get("pedacos", 1)))
                self._entregar(task, f, png.read_bytes(), time.monotonic() - t0)
                png.unlink(missing_ok=True)
            if task.get("som") and not self.dead.is_set():
                self._som(task, blend, out)
            if not self.dead.is_set():
                self._insistir("POST", f"/api/tasks/{tid}/complete", {"token": tok})
        except Lost as e:
            self.log(f"[{self.name}] parei a tarefa: {e}")
        except Exception as e:
            if not self.dead.is_set():
                self.log(f"[{self.name}] erro: {e}")
                try:
                    if self.stop.is_set():
                        self._req("POST", f"/api/tasks/{tid}/release", {"token": tok})
                    else:
                        self._insistir("POST", f"/api/tasks/{tid}/fail", {"token": tok, "error": str(e)[:300]})
                except Exception:
                    pass
        finally:
            self.current = None
            shutil.rmtree(out, ignore_errors=True)
