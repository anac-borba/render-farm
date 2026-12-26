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
"""

MAX_FRAMES = 10_000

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
        if "done_at" not in {c["name"] for c in self.db.execute("PRAGMA table_info(frames)")}:
            self.db.execute("ALTER TABLE frames ADD COLUMN done_at REAL")
        if "maquina" not in {c["name"] for c in self.db.execute("PRAGMA table_info(workers)")}:
            self.db.execute("ALTER TABLE workers ADD COLUMN maquina TEXT")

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

    def _log(self, db, kind: str, message: str) -> None:
        db.execute("INSERT INTO events (ts, kind, message) VALUES (?, ?, ?)", (self.clock(), kind, message))

    def _worker_name(self, db, worker_id) -> str:
        row = db.execute("SELECT name FROM workers WHERE id = ?", (worker_id,)).fetchone()
        return row["name"] if row else str(worker_id)

    def create_job(self, name: str, frame_start: int, frame_end: int, chunk: int = 5, priority: int = 0,
                   blend_sha: str | None = None, simulate: bool = False) -> int:
        if frame_end < frame_start:
            raise ValueError("o quadro final vem antes do inicial")
        if frame_end - frame_start + 1 > MAX_FRAMES:
            raise ValueError(f"no máximo {MAX_FRAMES} quadros por trabalho")
        if chunk < 1:
            raise ValueError("cada tarefa precisa de pelo menos 1 quadro")
        if not simulate and not blend_sha:
            raise ValueError("envie um arquivo .blend ou marque simulação")
        name = (name or "").strip()[:80] or "Sem nome"
        with self._tx() as db:
            cur = db.execute(
                "INSERT INTO jobs (name, blend_sha, simulate, frame_start, frame_end, chunk, priority, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (name, blend_sha, int(simulate), frame_start, frame_end, chunk, priority, self.clock()))
            job_id = cur.lastrowid
            for s in range(frame_start, frame_end + 1, chunk):
                db.execute("INSERT INTO tasks (job_id, frame_start, frame_end) VALUES (?, ?, ?)",
                           (job_id, s, min(frame_end, s + chunk - 1)))
            self._log(db, "job", f"Trabalho “{name}” criado: quadros {frame_start}–{frame_end}")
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
            self._log(db, "job", f"Trabalho “{job['name']}” cancelado")

    def retry_failed(self, job_id: int) -> int:
        with self._tx() as db:
            job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFound
            n = db.execute("UPDATE tasks SET status = 'pending', attempts = 0, error = NULL, last_failed_worker = NULL "
                           "WHERE job_id = ? AND status = 'failed'", (job_id,)).rowcount
            if n:
                db.execute("UPDATE jobs SET status = 'running', finished_at = NULL WHERE id = ?", (job_id,))
                self._log(db, "job", f"{n} tarefa(s) de “{job['name']}” voltaram para a fila")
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
                "SELECT t.*, j.simulate, j.blend_sha, j.name AS job_name FROM tasks t JOIN jobs j ON j.id = t.job_id "
                "WHERE t.status = 'pending' AND j.status IN ('queued','running') "
                "ORDER BY j.priority DESC, j.created_at, j.id, t.frame_start LIMIT 50").fetchall()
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
                    "simulate": bool(task["simulate"]), "blend_sha": task["blend_sha"], "lease_ttl": self.lease_ttl}

    def _owned(self, db, task_id: int, token: str, maquina: str | None = None):
        task = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise NotFound
        if task["status"] != "leased" or not token or not secrets.compare_digest((task["token"] or "").encode(), token.encode(errors="replace")) \
                or not self._da_maquina(db, task["worker_id"], maquina):
            raise Conflict("esta tarefa não pertence mais a este worker")
        return task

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
            self._log(db, "task", f"{self._worker_name(db, task['worker_id'])} devolveu os quadros {task['frame_start']}–{task['frame_end']}")

    def _failed(self, db, task, error: str) -> None:
        who = self._worker_name(db, task["worker_id"])
        frames = f"{task['frame_start']}–{task['frame_end']}"
        if task["attempts"] >= self.max_attempts:
            db.execute("UPDATE tasks SET status = 'failed', token = NULL, error = ?, last_failed_worker = ?, finished_at = ? WHERE id = ?",
                       (error, task["worker_id"], self.clock(), task["id"]))
            self._log(db, "error", f"Quadros {frames} falharam {task['attempts']} vezes e foram desistidos: {error}")
            self._finish_if_done(db, task["job_id"])
        else:
            db.execute("UPDATE tasks SET status = 'pending', worker_id = NULL, token = NULL, lease_expires = NULL, "
                       "error = ?, last_failed_worker = ? WHERE id = ?", (error, task["worker_id"], task["id"]))
            self._log(db, "retry", f"Quadros {frames} voltaram para a fila ({who}: {error})")

    def _finish_if_done(self, db, job_id: int) -> None:
        counts = dict(db.execute("SELECT status, COUNT(*) FROM tasks WHERE job_id = ? GROUP BY status", (job_id,)).fetchall())
        if counts.get("pending") or counts.get("leased"):
            return
        job = db.execute("SELECT name, started_at FROM jobs WHERE id = ?", (job_id,)).fetchone()
        status = "failed" if counts.get("failed") else "done"
        db.execute("UPDATE jobs SET status = ?, finished_at = ? WHERE id = ? AND status NOT IN ('canceled')", (status, self.clock(), job_id))
        took = self.clock() - (job["started_at"] or self.clock())
        self._log(db, "done" if status == "done" else "error",
                  f"Trabalho “{job['name']}” {'concluído' if status == 'done' else 'terminou com falhas'} em {took:.0f} s")

    def reap(self) -> int:
        """Devolve à fila as tarefas cujo worker parou de dar sinal."""
        with self._tx() as db:
            expired = db.execute("SELECT * FROM tasks WHERE status = 'leased' AND lease_expires < ?", (self.clock(),)).fetchall()
            for task in expired:
                db.execute("UPDATE workers SET current_task = NULL WHERE id = ? AND current_task = ?", (task["worker_id"], task["id"]))
                self._failed(db, task, "o worker parou de responder")
            return len(expired)

    def state(self) -> dict:
        with self.lock:
            db, now = self.db, self.clock()
            online = self._online_ids(db)
            workers = []
            for w in db.execute("SELECT w.*, t.frame_start, t.frame_end, t.job_id FROM workers w LEFT JOIN tasks t ON t.id = w.current_task "
                                "ORDER BY w.registered_at"):
                is_on = w["id"] in online
                if not is_on and now - w["last_seen"] > 3600:
                    continue
                workers.append({"id": w["id"], "name": w["name"], "online": is_on, "caps": json.loads(w["caps"]),
                                "frames_done": w["frames_done"], "last_seen": w["last_seen"],
                                "avg_seconds": (w["render_seconds"] / w["frames_done"]) if w["frames_done"] else None,
                                "task": {"job_id": w["job_id"], "frame_start": w["frame_start"], "frame_end": w["frame_end"]}
                                if w["current_task"] and is_on else None})
            jobs = []
            for j in db.execute("SELECT * FROM jobs ORDER BY CASE WHEN status IN ('queued','running') THEN 0 ELSE 1 END, priority DESC, id DESC LIMIT 20"):
                frames_total = j["frame_end"] - j["frame_start"] + 1
                done = db.execute("SELECT COUNT(*), COALESCE(AVG(seconds),0) FROM frames WHERE job_id = ?", (j["id"],)).fetchone()
                counts = dict(db.execute("SELECT status, COUNT(*) FROM tasks WHERE job_id = ? GROUP BY status", (j["id"],)).fetchall())
                failed_frames = db.execute("SELECT COALESCE(SUM(frame_end - frame_start + 1),0) FROM tasks WHERE job_id = ? AND status = 'failed'",
                                           (j["id"],)).fetchone()[0]
                n_online = max(1, len(online))
                remaining = frames_total - done[0] - failed_frames
                eta = remaining * done[1] / n_online if j["status"] == "running" and done[0] else None
                jobs.append({"id": j["id"], "name": j["name"], "status": j["status"], "simulate": bool(j["simulate"]),
                             "frame_start": j["frame_start"], "frame_end": j["frame_end"], "frames_total": frames_total,
                             "frames_done": done[0], "frames_failed": failed_frames, "tasks": counts, "eta_seconds": eta,
                             "created_at": j["created_at"], "started_at": j["started_at"], "finished_at": j["finished_at"]})
            events = [dict(r) for r in db.execute("SELECT ts, kind, message FROM events ORDER BY id DESC LIMIT 30")]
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
                "SELECT t.id, t.frame_start, t.frame_end, t.status, t.attempts, t.error, w.name AS worker FROM tasks t "
                "LEFT JOIN workers w ON w.id = t.worker_id WHERE job_id = ? ORDER BY frame_start", (job_id,))]
            frames = {r["frame"]: {"worker": r["name"], "seconds": r["seconds"]} for r in self.db.execute(
                "SELECT f.frame, f.seconds, w.name FROM frames f LEFT JOIN workers w ON w.id = f.worker_id WHERE job_id = ?", (job_id,))}
            return {"job": dict(job), "tasks": tasks, "frames": frames}

    def job_detail_for_task(self, task_id: int) -> int:
        with self.lock:
            row = self.db.execute("SELECT job_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            raise NotFound
        return row["job_id"]

    def frame_path(self, job_id: int, frame: int) -> str:
        with self.lock:
            row = self.db.execute("SELECT path FROM frames WHERE job_id = ? AND frame = ?", (job_id, frame)).fetchone()
        if not row:
            raise NotFound
        return row["path"]
