"""Worker: pede tarefas ao coordenador, renderiza e envia os quadros. Usa só a biblioteca padrão."""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path


class Lost(Exception):
    """A tarefa deixou de ser deste worker (cancelada ou entregue a outro)."""


class Agent:
    def __init__(self, server: str, renderer, name: str, token: str | None = None,
                 cache_dir: str | Path | None = None, poll: float = 2.0, heartbeat: float = 3.0, log=print):
        self.server = server.rstrip("/")
        self.renderer, self.name, self.token = renderer, name, token
        self.cache = Path(cache_dir or tempfile.mkdtemp(prefix="farm-"))
        self.cache.mkdir(parents=True, exist_ok=True)
        self.poll, self.hb_every, self.log = poll, heartbeat, log
        self.stop = threading.Event()   # desligar com calma: devolve a tarefa atual
        self.dead = threading.Event()   # simula queda: para tudo sem avisar (usado nos testes e na demo)
        self.worker_id = None
        self.current = None
        self.lost = False

    # ---------- HTTP ----------

    def _req(self, method: str, path: str, body=None, raw: bytes | None = None, headers=None):
        h = {"X-Farm-Token": self.token or "", **(headers or {})}
        data = raw
        if body is not None:
            data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(self.server + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                content = r.read()
                if r.status == 204 or not content:
                    return None
                return json.loads(content) if r.headers.get_content_type() == "application/json" else content
        except urllib.error.HTTPError as e:
            if e.code == 409:
                raise Lost(e.read().decode(errors="replace")) from None
            raise

    # ---------- ciclo ----------

    def run(self) -> None:
        caps = {"renderer": self.renderer.name}
        # O coordenador pode ainda estar subindo (ou a rede, voltando): tenta de novo
        # com espera crescente, até 10 s entre tentativas, em vez de desistir.
        espera = 0.5
        while True:
            try:
                self.worker_id = self._req("POST", "/api/workers", {"name": self.name, "caps": caps})["id"]
                break
            except (urllib.error.URLError, ConnectionError) as e:
                if isinstance(e, urllib.error.HTTPError):
                    raise  # token errado ou pedido inválido: tentar de novo não resolve
                self.log(f"[{self.name}] coordenador inacessível ({e}); nova tentativa em {espera:.0f} s")
                if self.stop.wait(espera):
                    return
                espera = min(espera * 2, 10)
        self.log(f"[{self.name}] registrado como {self.worker_id}")
        threading.Thread(target=self._heartbeats, daemon=True).start()
        while not (self.stop.is_set() or self.dead.is_set()):
            try:
                task = self._req("POST", f"/api/workers/{self.worker_id}/lease")
            except (urllib.error.URLError, ConnectionError) as e:
                self.log(f"[{self.name}] coordenador fora do ar ({e}); tentando de novo")
                self.stop.wait(self.poll * 2)
                continue
            if not task:
                self.stop.wait(self.poll)
                continue
            self._work(task)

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
        path = self.cache / f"{task['blend_sha']}.blend"
        if not path.exists():  # baixa uma vez e reaproveita nas próximas tarefas do mesmo trabalho
            data = self._req("GET", f"/api/blends/{task['blend_sha']}")
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(path)
        return path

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
                png = self.renderer.render(blend, f, out)
                self._req("PUT", f"/api/tasks/{tid}/frames/{f}", raw=png.read_bytes(),
                          headers={"X-Task-Token": tok, "X-Render-Seconds": f"{time.monotonic() - t0:.3f}",
                                   "Content-Type": "image/png"})
                png.unlink(missing_ok=True)
            if not self.dead.is_set():
                self._req("POST", f"/api/tasks/{tid}/complete", {"token": tok})
        except Lost as e:
            self.log(f"[{self.name}] parei a tarefa: {e}")
        except Exception as e:
            if not self.dead.is_set():
                self.log(f"[{self.name}] erro: {e}")
                try:
                    self._req("POST", f"/api/tasks/{tid}/fail", {"token": tok, "error": str(e)[:300]})
                except Exception:
                    pass
        finally:
            self.current = None
            # A pasta de saída é só desta tarefa: apaga com o que tiver sobrado (quadro de uma falha, por exemplo).
            shutil.rmtree(out, ignore_errors=True)
