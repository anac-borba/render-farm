"""Fila de renderização: divide trabalhos em tarefas, empresta tarefas aos workers e se recupera quando um some.

Tudo fica num SQLite. Cada operação roda numa transação com trava, então o coordenador pode
atender vários workers ao mesmo tempo sem entregar a mesma tarefa duas vezes.

Ideias centrais:
- Empréstimo (lease): o worker recebe a tarefa por um tempo limitado e precisa renovar com batimentos.
  Se parar de responder, o empréstimo vence e a tarefa volta para a fila.
- Ficha de posse (fencing token): cada empréstimo tem uma ficha nova. Um worker atrasado, cuja tarefa
  já foi entregue a outro, é recusado ao tentar enviar quadros ou concluir.
- Tentativas: uma tarefa que falha volta para a fila, de preferência para outra máquina, até o limite.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, blend_sha TEXT, simulate INTEGER NOT NULL DEFAULT 0,
  frame_start INTEGER NOT NULL, frame_end INTEGER NOT NULL, chunk INTEGER NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'queued', created_at REAL NOT NULL, started_at REAL, finished_at REAL
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), frame_start INTEGER NOT NULL, frame_end INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, worker_id TEXT, token TEXT,
  lease_expires REAL, last_failed_worker TEXT, error TEXT, started_at REAL, finished_at REAL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, job_id);
CREATE TABLE IF NOT EXISTS workers (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, caps TEXT NOT NULL DEFAULT '{}', registered_at REAL NOT NULL,
  last_seen REAL NOT NULL, current_task INTEGER, frames_done INTEGER NOT NULL DEFAULT 0, render_seconds REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS frames (
  job_id INTEGER NOT NULL, frame INTEGER NOT NULL, path TEXT NOT NULL, worker_id TEXT, seconds REAL, task_id INTEGER, done_at REAL,
  PRIMARY KEY (job_id, frame)
);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pessoas (
  id INTEGER PRIMARY KEY, nome TEXT NOT NULL UNIQUE, admin INTEGER NOT NULL DEFAULT 0, marca TEXT NOT NULL UNIQUE, criada_em REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pedacos (
  job_id INTEGER NOT NULL, frame INTEGER NOT NULL, pedaco INTEGER NOT NULL, path TEXT NOT NULL, seconds REAL NOT NULL,
  PRIMARY KEY (job_id, frame, pedaco)
);
"""

NOVAS = {"frames": {"done_at": "REAL"}, "workers": {"maquina": "TEXT"}, "events": {"job_id": "INTEGER"},
         "jobs": {"dona": "INTEGER", "pedacos": "INTEGER NOT NULL DEFAULT 1"}, "tasks": {"pedaco": "INTEGER NOT NULL DEFAULT 0"}}

MAX_FRAMES = 10_000
MAX_PEDACOS = 32

def _marca(token: str) -> str:
    return hashlib.sha256(token.encode(errors="replace")).hexdigest()

class Conflict(Exception):
    """A operação não vale mais: tarefa de outro worker, cancelada ou já concluída."""

class NotFound(Exception):
    pass

class Farm:
    def __init__(self, path: str = ":memory:", clock=time.time, lease_ttl: float = 30.0,
                 max_attempts: int = 3, offline_after: float = 15.0):
        self.clock = clock
        self.lease_ttl = lease_ttl
        self.max_attempts = max_attempts
        self.offline_after = offline_after
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        for tabela, colunas in NOVAS.items():
            tem = {c["name"] for c in self.db.execute(f"PRAGMA table_info({tabela})")}
            for coluna, tipo in colunas.items():
                if coluna not in tem:
                    self.db.execute(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {tipo}")

    @contextmanager
    def _tx(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def _log(self, db, kind: str, message: str, job_id: int | None = None) -> None:
        db.execute("INSERT INTO events (ts, kind, message, job_id) VALUES (?, ?, ?, ?)", (self.clock(), kind, message, job_id))

    def criar_pessoa(self, nome: str, admin: bool = False) -> str:
        """Devolve o token da pessoa. Só a soma dele fica guardada, então ele aparece esta única vez."""
        nome, token = nome.strip()[:60], secrets.token_urlsafe(24)
        if not nome:
            raise ValueError("diga o nome da pessoa")
        try:
            with self._tx() as db:
                db.execute("INSERT INTO pessoas (nome, admin, marca, criada_em) VALUES (?,?,?,?)", (nome, int(admin), _marca(token), self.clock()))
        except sqlite3.IntegrityError:
            raise ValueError(f"já existe {nome}") from None
        return token

    def tirar_pessoa(self, nome: str) -> None:
        with self._tx() as db:
            if not db.execute("DELETE FROM pessoas WHERE nome = ?", (nome,)).rowcount:
                raise NotFound

    def pessoas(self) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT id, nome, admin, criada_em FROM pessoas ORDER BY nome")]

    def pessoa(self, id: int | None = None, token: str | None = None) -> dict | None:
        campo, valor = ("id", id) if token is None else ("marca", _marca(token))
        with self.lock:
            r = self.db.execute(f"SELECT id, nome, admin, marca FROM pessoas WHERE {campo} = ?", (valor,)).fetchone()
        return dict(r) if r else None

    def conferir_dona(self, job_id: int, dona: int | None) -> None:
        """Trabalho de outra pessoa responde como se não existisse. Quem administra (dona vazia) vê todos."""
        if dona is None:
            return
        with self.lock:
            if not self.db.execute("SELECT 1 FROM jobs WHERE id = ? AND dona = ?", (job_id, dona)).fetchone():
                raise NotFound

    def _worker_name(self, db, worker_id) -> str:
        row = db.execute("SELECT name FROM workers WHERE id = ?", (worker_id,)).fetchone()
        return row["name"] if row else str(worker_id)

    def create_job(self, name: str, frame_start: int, frame_end: int, chunk: int = 5, priority: int = 0,
                   blend_sha: str | None = None, simulate: bool = False, dona: int | None = None, pedacos: int = 1) -> int:
        if frame_end < frame_start:
            raise ValueError("o quadro final vem antes do inicial")
        if frame_end - frame_start + 1 > MAX_FRAMES:
            raise ValueError(f"no máximo {MAX_FRAMES} quadros por trabalho")
        if chunk < 1:
            raise ValueError("cada tarefa precisa de pelo menos 1 quadro")
        if not 1 <= pedacos <= MAX_PEDACOS:
            raise ValueError(f"um quadro se divide em no máximo {MAX_PEDACOS} pedaços")
        if (frame_end - frame_start + 1) * pedacos > MAX_FRAMES:
            raise ValueError(f"no máximo {MAX_FRAMES} pedaços por trabalho")
        if pedacos > 1:
            chunk = 1
        if not simulate and not blend_sha:
            raise ValueError("envie um arquivo .blend ou marque simulação")
        name = (name or "").strip()[:80] or "Sem nome"
        with self._tx() as db:
            cur = db.execute(
                "INSERT INTO jobs (name, blend_sha, simulate, frame_start, frame_end, chunk, priority, created_at, dona, pedacos) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (name, blend_sha, int(simulate), frame_start, frame_end, chunk, priority, self.clock(), dona, pedacos))
            job_id = cur.lastrowid
            for s in range(frame_start, frame_end + 1, chunk):
                db.executemany("INSERT INTO tasks (job_id, frame_start, frame_end, pedaco) VALUES (?, ?, ?, ?)",
                               [(job_id, s, min(frame_end, s + chunk - 1), p) for p in range(pedacos)])
            self._log(db, "job", f"Trabalho “{name}” criado: quadros {frame_start}–{frame_end}" + (f", cada um em {pedacos} pedaços" if pedacos > 1 else ""), job_id)
            return job_id

    def cancel(self, job_id: int) -> None:
        with self._tx() as db:
            job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFound
            if job["status"] in ("done", "failed", "canceled"):
                return
            db.execute("UPDATE jobs SET status = 'canceled', finished_at = ? WHERE id = ?", (self.clock(), job_id))
            db.execute("UPDATE tasks SET status = 'canceled', token = NULL WHERE job_id = ? AND status IN ('pending','leased')", (job_id,))
            db.execute("UPDATE workers SET current_task = NULL WHERE current_task IN (SELECT id FROM tasks WHERE job_id = ?)", (job_id,))
            self._log(db, "job", f"Trabalho “{job['name']}” cancelado", job_id)

    def retry_failed(self, job_id: int) -> int:
        with self._tx() as db:
            job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFound
            n = db.execute("UPDATE tasks SET status = 'pending', attempts = 0, error = NULL, last_failed_worker = NULL "
                           "WHERE job_id = ? AND status = 'failed'", (job_id,)).rowcount
            if n:
                db.execute("UPDATE jobs SET status = 'running', finished_at = NULL WHERE id = ?", (job_id,))
                self._log(db, "job", f"{n} tarefa(s) de “{job['name']}” voltaram para a fila", job_id)
            return n

    def register_worker(self, name: str, caps: dict | None = None, maquina: str | None = None) -> str:
        worker_id = secrets.token_hex(4)
        name = (name or "").strip()[:60] or worker_id
        with self._tx() as db:
            now = self.clock()
            db.execute("INSERT INTO workers (id, name, caps, registered_at, last_seen, maquina) VALUES (?,?,?,?,?,?)",
                       (worker_id, name, json.dumps(caps or {}), now, now, maquina))
            self._log(db, "worker", f"{name} entrou na farm")
        return worker_id

    def _da_maquina(self, db, worker_id: str, maquina: str | None) -> bool:
        """Com certificados, uma máquina só mexe nos workers que ela mesma registrou."""
        if maquina is None:
            return True
        w = db.execute("SELECT maquina FROM workers WHERE id = ?", (worker_id,)).fetchone()
        return bool(w) and w["maquina"] == maquina

    def heartbeat(self, worker_id: str, task_id: int | None = None, token: str | None = None, maquina: str | None = None) -> bool:
        """Mantém o worker online e renova o empréstimo da tarefa. Devolve False se a tarefa não é mais dele."""
        with self._tx() as db:
            if (not self._da_maquina(db, worker_id, maquina)
                    or not db.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (self.clock(), worker_id)).rowcount):
                raise NotFound
            if task_id is None:
                return True
            n = db.execute("UPDATE tasks SET lease_expires = ? WHERE id = ? AND token = ? AND status = 'leased' AND worker_id = ?",
                           (self.clock() + self.lease_ttl, task_id, token, worker_id)).rowcount
            return n == 1

    def _online_ids(self, db) -> set[str]:
        limit = self.clock() - self.offline_after
        return {r["id"] for r in db.execute("SELECT id FROM workers WHERE last_seen >= ?", (limit,))}

    def lease(self, worker_id: str, maquina: str | None = None) -> dict | None:
        self.reap()
        with self._tx() as db:
            now = self.clock()
            if (not self._da_maquina(db, worker_id, maquina)
                    or not db.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (now, worker_id)).rowcount):
                raise NotFound
            others_online = len(self._online_ids(db) - {worker_id}) > 0
            rows = db.execute(
                "SELECT t.*, j.simulate, j.blend_sha, j.pedacos, j.frame_start AS de, j.frame_end AS ate, j.name AS job_name FROM tasks t JOIN jobs j ON j.id = t.job_id "
                "WHERE t.status = 'pending' AND j.status IN ('queued','running') "
                "ORDER BY j.priority DESC, j.created_at, j.id, t.frame_start, t.pedaco LIMIT 50").fetchall()
            task = next((r for r in rows if not (r["last_failed_worker"] == worker_id and others_online)), None)
            if task is None:
                return None
            token = secrets.token_urlsafe(12)
            db.execute("UPDATE tasks SET status = 'leased', worker_id = ?, token = ?, lease_expires = ?, attempts = attempts + 1, "
                       "started_at = ? WHERE id = ?", (worker_id, token, now + self.lease_ttl, now, task["id"]))
            db.execute("UPDATE jobs SET status = 'running', started_at = COALESCE(started_at, ?) WHERE id = ?", (now, task["job_id"]))
            db.execute("UPDATE workers SET current_task = ? WHERE id = ?", (task["id"], worker_id))
            return {"task_id": task["id"], "job_id": task["job_id"], "job_name": task["job_name"], "token": token,
                    "frame_start": task["frame_start"], "frame_end": task["frame_end"], "attempt": task["attempts"] + 1,
                    "simulate": bool(task["simulate"]), "blend_sha": task["blend_sha"], "pedaco": task["pedaco"], "pedacos": task["pedacos"], "lease_ttl": self.lease_ttl,
                    "som": [task["de"], task["ate"]] if task["blend_sha"] and task["frame_start"] == task["de"] and task["pedaco"] == 0 else None}

    def _owned(self, db, task_id: int, token: str, maquina: str | None = None):
        task = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise NotFound
        if task["status"] != "leased" or not token or not secrets.compare_digest((task["token"] or "").encode(), token.encode(errors="replace")) \
                or not self._da_maquina(db, task["worker_id"], maquina):
            raise Conflict("esta tarefa não pertence mais a este worker")
        return task

    def conferir_blend(self, sha: str, task_id: int, token: str, maquina: str | None = None) -> None:
        """Uma máquina só baixa o arquivo da tarefa que está com ela agora."""
        with self._tx() as db:
            task = self._owned(db, task_id, token, maquina)
            if db.execute("SELECT blend_sha FROM jobs WHERE id = ?", (task["job_id"],)).fetchone()[0] != sha:
                raise Conflict("este arquivo não é o da sua tarefa")

    def conferir_tarefa(self, task_id: int, token: str, frame: int | None = None, maquina: str | None = None) -> int:
        """Devolve o trabalho da tarefa, se ela ainda está com esta máquina."""
        with self._tx() as db:
            task = self._owned(db, task_id, token, maquina)
            if frame is not None and not task["frame_start"] <= frame <= task["frame_end"]:
                raise ValueError("quadro fora desta tarefa")
            return task["job_id"]

    def add_pedaco(self, task_id: int, token: str, frame: int, path: str, seconds: float, salvar, maquina: str | None = None) -> list[str] | None:
        """Guarda um pedaço. Quando o quadro tem todos, devolve os caminhos deles, de cima para baixo."""
        with self._tx() as db:
            task = self._owned(db, task_id, token, maquina)
            if frame != task["frame_start"]:
                raise ValueError("quadro fora desta tarefa")
            job_id = task["job_id"]
            if db.execute("SELECT 1 FROM frames WHERE job_id = ? AND frame = ?", (job_id, frame)).fetchone():
                return None
            seconds = seconds if 0 <= seconds <= 86400 else 0.0
            salvar()
            antes = db.execute("SELECT seconds FROM pedacos WHERE job_id = ? AND frame = ? AND pedaco = ?", (job_id, frame, task["pedaco"])).fetchone()
            db.execute("INSERT OR REPLACE INTO pedacos (job_id, frame, pedaco, path, seconds) VALUES (?,?,?,?,?)", (job_id, frame, task["pedaco"], path, seconds))
            db.execute("UPDATE workers SET frames_done = frames_done + ?, render_seconds = render_seconds + ? WHERE id = ?",
                       (0 if antes else 1, seconds - (antes[0] if antes else 0), task["worker_id"]))
            todos = [r["path"] for r in db.execute("SELECT path FROM pedacos WHERE job_id = ? AND frame = ? ORDER BY pedaco", (job_id, frame))]
            total = db.execute("SELECT pedacos FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]
            return todos if len(todos) == total else None

    def quadro_montado(self, task_id: int, token: str, frame: int, path: str, salvar, maquina: str | None = None) -> None:
        with self._tx() as db:
            task = self._owned(db, task_id, token, maquina)
            salvar()
            db.execute("INSERT OR REPLACE INTO frames (job_id, frame, path, worker_id, seconds, task_id, done_at) "
                       "SELECT ?, ?, ?, ?, SUM(seconds), ?, ? FROM pedacos WHERE job_id = ? AND frame = ?",
                       (task["job_id"], frame, path, task["worker_id"], task_id, self.clock(), task["job_id"], frame))

    def add_frame(self, task_id: int, token: str, frame: int, path: str, seconds: float, salvar=None, maquina: str | None = None) -> None:
        with self._tx() as db:
            task = self._owned(db, task_id, token, maquina)
            if not task["frame_start"] <= frame <= task["frame_end"]:
                raise ValueError("quadro fora desta tarefa")
            seconds = seconds if 0 <= seconds <= 86400 else 0.0
            if salvar:
                salvar()
            antes = db.execute("SELECT seconds FROM frames WHERE job_id = ? AND frame = ?", (task["job_id"], frame)).fetchone()
            db.execute("INSERT OR REPLACE INTO frames (job_id, frame, path, worker_id, seconds, task_id, done_at) VALUES (?,?,?,?,?,?,?)",
                       (task["job_id"], frame, path, task["worker_id"], seconds, task_id, self.clock()))
            novo = 0 if antes else 1
            db.execute("UPDATE workers SET frames_done = frames_done + ?, render_seconds = render_seconds + ? WHERE id = ?",
                       (novo, seconds - (antes[0] if antes else 0), task["worker_id"]))

    def complete(self, task_id: int, token: str, maquina: str | None = None) -> None:
        with self._tx() as db:
            task = self._owned(db, task_id, token, maquina)
            pedacos = db.execute("SELECT pedacos FROM jobs WHERE id = ?", (task["job_id"],)).fetchone()[0]
            if pedacos > 1:
                have = db.execute("SELECT COUNT(*) FROM pedacos WHERE job_id = ? AND frame = ? AND pedaco = ?",
                                  (task["job_id"], task["frame_start"], task["pedaco"])).fetchone()[0]
            else:
                have = db.execute("SELECT COUNT(*) FROM frames WHERE job_id = ? AND frame BETWEEN ? AND ?",
                                  (task["job_id"], task["frame_start"], task["frame_end"])).fetchone()[0]
            if have < task["frame_end"] - task["frame_start"] + 1:
                raise Conflict("faltam quadros desta tarefa")
            db.execute("UPDATE tasks SET status = 'done', token = NULL, finished_at = ?, error = NULL WHERE id = ?", (self.clock(), task_id))
            db.execute("UPDATE workers SET current_task = NULL WHERE id = ?", (task["worker_id"],))
            self._finish_if_done(db, task["job_id"])

    def fail(self, task_id: int, token: str, error: str, maquina: str | None = None) -> None:
        with self._tx() as db:
            task = self._owned(db, task_id, token, maquina)
            db.execute("UPDATE workers SET current_task = NULL WHERE id = ?", (task["worker_id"],))
            self._failed(db, task, (error or "erro sem detalhes")[:500])

    def release(self, task_id: int, token: str, maquina: str | None = None) -> None:
        """O worker vai desligar com calma: devolve a tarefa sem contar como falha."""
        with self._tx() as db:
            task = self._owned(db, task_id, token, maquina)
            db.execute("UPDATE tasks SET status = 'pending', worker_id = NULL, token = NULL, lease_expires = NULL, "
                       "attempts = MAX(0, attempts - 1) WHERE id = ?", (task_id,))
            db.execute("UPDATE workers SET current_task = NULL WHERE id = ?", (task["worker_id"],))
            self._log(db, "task", f"{self._worker_name(db, task['worker_id'])} devolveu os quadros {task['frame_start']}–{task['frame_end']}", task["job_id"])

    def _failed(self, db, task, error: str) -> None:
        who = self._worker_name(db, task["worker_id"])
        frames = f"{task['frame_start']}–{task['frame_end']}"
        if task["attempts"] >= self.max_attempts:
            db.execute("UPDATE tasks SET status = 'failed', token = NULL, error = ?, last_failed_worker = ?, finished_at = ? WHERE id = ?",
                       (error, task["worker_id"], self.clock(), task["id"]))
            self._log(db, "error", f"Quadros {frames} falharam {task['attempts']} vezes e foram desistidos: {error}", task["job_id"])
            self._finish_if_done(db, task["job_id"])
        else:
            db.execute("UPDATE tasks SET status = 'pending', worker_id = NULL, token = NULL, lease_expires = NULL, "
                       "error = ?, last_failed_worker = ? WHERE id = ?", (error, task["worker_id"], task["id"]))
            self._log(db, "retry", f"Quadros {frames} voltaram para a fila ({who}: {error})", task["job_id"])

    def _finish_if_done(self, db, job_id: int) -> None:
        counts = dict(db.execute("SELECT status, COUNT(*) FROM tasks WHERE job_id = ? GROUP BY status", (job_id,)).fetchall())
        if counts.get("pending") or counts.get("leased"):
            return
        job = db.execute("SELECT name, started_at FROM jobs WHERE id = ?", (job_id,)).fetchone()
        status = "failed" if counts.get("failed") else "done"
        db.execute("UPDATE jobs SET status = ?, finished_at = ? WHERE id = ? AND status NOT IN ('canceled')", (status, self.clock(), job_id))
        took = self.clock() - (job["started_at"] or self.clock())
        self._log(db, "done" if status == "done" else "error",
                  f"Trabalho “{job['name']}” {'concluído' if status == 'done' else 'terminou com falhas'} em {took:.0f} s", job_id)

    def reap(self) -> int:
        """Devolve à fila as tarefas cujo worker parou de dar sinal."""
        with self._tx() as db:
            expired = db.execute("SELECT * FROM tasks WHERE status = 'leased' AND lease_expires < ?", (self.clock(),)).fetchall()
            for task in expired:
                db.execute("UPDATE workers SET current_task = NULL WHERE id = ? AND current_task = ?", (task["worker_id"], task["id"]))
                self._failed(db, task, "o worker parou de responder")
            return len(expired)

    def state(self, dona: int | None = None) -> dict:
        """Com dona, os trabalhos de outras pessoas ficam de fora, e a máquina ocupada com eles aparece sem dizer com quê."""
        with self.lock:
            db, now = self.db, self.clock()
            online = self._online_ids(db)
            workers = []
            for w in db.execute("SELECT w.*, t.frame_start, t.frame_end, t.job_id, j.dona FROM workers w LEFT JOIN tasks t ON t.id = w.current_task "
                                "LEFT JOIN jobs j ON j.id = t.job_id "
                                "ORDER BY w.registered_at"):
                is_on = w["id"] in online
                if not is_on and now - w["last_seen"] > 3600:
                    continue
                workers.append({"id": w["id"], "name": w["name"], "online": is_on, "caps": json.loads(w["caps"]),
                                "frames_done": w["frames_done"], "last_seen": w["last_seen"],
                                "avg_seconds": (w["render_seconds"] / w["frames_done"]) if w["frames_done"] else None,
                                "ocupada": bool(w["current_task"] and is_on),
                                "task": {"job_id": w["job_id"], "frame_start": w["frame_start"], "frame_end": w["frame_end"]}
                                if w["current_task"] and is_on and (dona is None or w["dona"] == dona) else None})
            jobs = []
            for j in db.execute("SELECT * FROM jobs WHERE ? IS NULL OR dona = ? ORDER BY CASE WHEN status IN ('queued','running') THEN 0 ELSE 1 END, priority DESC, id DESC LIMIT 20", (dona, dona)):
                frames_total = j["frame_end"] - j["frame_start"] + 1
                done = db.execute("SELECT COUNT(*), COALESCE(AVG(seconds),0) FROM frames WHERE job_id = ?", (j["id"],)).fetchone()
                counts = dict(db.execute("SELECT status, COUNT(*) FROM tasks WHERE job_id = ? GROUP BY status", (j["id"],)).fetchall())
                failed_frames = db.execute("SELECT CASE WHEN ? > 1 THEN COUNT(DISTINCT frame_start) ELSE COALESCE(SUM(frame_end - frame_start + 1),0) END "
                                           "FROM tasks WHERE job_id = ? AND status = 'failed'", (j["pedacos"], j["id"])).fetchone()[0]
                n_online = max(1, len(online))
                remaining = frames_total - done[0] - failed_frames
                eta = remaining * done[1] / n_online if j["status"] == "running" and done[0] else None
                jobs.append({"id": j["id"], "name": j["name"], "status": j["status"], "simulate": bool(j["simulate"]), "pedacos": j["pedacos"],
                             "frame_start": j["frame_start"], "frame_end": j["frame_end"], "frames_total": frames_total,
                             "frames_done": done[0], "frames_failed": failed_frames, "tasks": counts, "eta_seconds": eta,
                             "created_at": j["created_at"], "started_at": j["started_at"], "finished_at": j["finished_at"]})
            events = [dict(r) for r in db.execute("SELECT ts, kind, message FROM events WHERE ? IS NULL OR job_id IN (SELECT id FROM jobs WHERE dona = ?) "
                                                  "OR kind = 'worker' ORDER BY id DESC LIMIT 30", (dona, dona))]
            return {"now": now, "workers": workers, "jobs": jobs, "events": events, "frames_per_minute": self._frames_per_minute(db, now)}

    @staticmethod
    def _frames_per_minute(db, now: float) -> float:
        since = now - 60
        started = db.execute("SELECT MIN(started_at) FROM jobs WHERE started_at IS NOT NULL AND (finished_at IS NULL OR finished_at > ?)", (since,)).fetchone()[0]
        done = db.execute("SELECT COUNT(*) FROM frames WHERE done_at > ?", (since,)).fetchone()[0]
        window = now - max(since, started if started is not None else since)
        return done * 60 / max(5.0, window)

    def job_detail(self, job_id: int) -> dict:
        with self.lock:
            job = self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFound
            tasks = [dict(r) for r in self.db.execute(
                "SELECT t.id, t.frame_start, t.frame_end, t.pedaco, t.status, t.attempts, t.error, w.name AS worker FROM tasks t "
                "LEFT JOIN workers w ON w.id = t.worker_id WHERE job_id = ? ORDER BY frame_start, pedaco", (job_id,))]
            frames = {r["frame"]: {"worker": r["name"], "seconds": r["seconds"]} for r in self.db.execute(
                "SELECT f.frame, f.seconds, w.name FROM frames f LEFT JOIN workers w ON w.id = f.worker_id WHERE job_id = ?", (job_id,))}
            return {"job": dict(job), "tasks": tasks, "frames": frames}

    def job_detail_for_task(self, task_id: int) -> dict:
        with self.lock:
            row = self.db.execute("SELECT t.job_id, t.pedaco, j.pedacos FROM tasks t JOIN jobs j ON j.id = t.job_id WHERE t.id = ?", (task_id,)).fetchone()
        if not row:
            raise NotFound
        return dict(row)

    def frame_path(self, job_id: int, frame: int) -> str:
        with self.lock:
            row = self.db.execute("SELECT path FROM frames WHERE job_id = ? AND frame = ?", (job_id, frame)).fetchone()
        if not row:
            raise NotFound
        return row["path"]
