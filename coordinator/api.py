"""API HTTP do coordenador: workers pedem tarefas e enviam quadros; o painel acompanha tudo ao vivo."""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from . import video
from .scheduler import Conflict, Farm, NotFound

STATIC = Path(__file__).parent / "static"
MAX_BLEND = 512 * 1024 * 1024
MAX_FRAME = 64 * 1024 * 1024


def create_app(farm: Farm, data_dir: str | Path, token: str | None = None, reap_every: float = 1.0) -> FastAPI:
    data = Path(data_dir)
    (data / "blends").mkdir(parents=True, exist_ok=True)
    (data / "frames").mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app):
        async def reaper():
            while True:
                await asyncio.to_thread(farm.reap)
                await asyncio.sleep(reap_every)
        task = asyncio.create_task(reaper())
        yield
        task.cancel()

    app = FastAPI(title="Render farm", lifespan=lifespan)

    def auth(x_farm_token: str | None) -> None:
        if token and not secrets.compare_digest(x_farm_token or "", token):
            raise HTTPException(401, "token inválido")

    def guard(fn):
        try:
            return fn()
        except NotFound:
            raise HTTPException(404, "não encontrado")
        except Conflict as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))

    # ---------- painel ----------

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/state")
    def state():
        return farm.state()

    @app.get("/api/stream")
    async def stream(request: Request):
        async def gen():
            last = None
            while not await request.is_disconnected():
                s = json.dumps(await asyncio.to_thread(farm.state))
                if s != last:
                    yield f"data: {s}\n\n"
                    last = s
                await asyncio.sleep(0.5)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.get("/api/jobs/{job_id}")
    def job(job_id: int):
        return guard(lambda: farm.job_detail(job_id))

    @app.get("/api/jobs/{job_id}/frames/{frame}.png")
    def frame(job_id: int, frame: int):
        path = guard(lambda: farm.frame_path(job_id, frame))
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "max-age=3600"})

    @app.get("/api/jobs/{job_id}/video.mp4")
    def video_final(job_id: int, fps: int = Query(24, ge=1, le=60)):
        j = guard(lambda: farm.job_detail(job_id))["job"]
        if j["status"] != "done":
            raise HTTPException(409, "o vídeo só sai quando todos os quadros estiverem prontos")
        destino = data / "videos" / f"{job_id}-{fps}fps.mp4"
        try:
            video.montar(data / "frames" / str(job_id), j["frame_start"], fps, destino)
        except video.SemFFmpeg as e:
            raise HTTPException(503, str(e))
        except RuntimeError as e:
            raise HTTPException(500, str(e))
        return FileResponse(destino, media_type="video/mp4", filename=f"trabalho-{job_id}.mp4")

    # ---------- trabalhos ----------

    @app.post("/api/jobs", status_code=201)
    async def create_job(request: Request, name: str = "", start: int = 1, end: int = 1, chunk: int = 5,
                         priority: int = 0, simulate: bool = False, x_farm_token: str | None = Header(None)):
        auth(x_farm_token)
        body = await request.body()
        sha = None
        if body:
            if len(body) > MAX_BLEND:
                raise HTTPException(413, "arquivo grande demais")
            if not body.startswith(b"BLENDER"):
                raise HTTPException(400, "isso não parece um arquivo .blend")
            sha = hashlib.sha256(body).hexdigest()
            (data / "blends" / f"{sha}.blend").write_bytes(body)
        job_id = guard(lambda: farm.create_job(name, start, end, chunk, priority, sha, simulate and not body))
        return {"id": job_id}

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: int, x_farm_token: str | None = Header(None)):
        auth(x_farm_token)
        guard(lambda: farm.cancel(job_id))
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/retry")
    def retry(job_id: int, x_farm_token: str | None = Header(None)):
        auth(x_farm_token)
        return {"requeued": guard(lambda: farm.retry_failed(job_id))}

    @app.get("/api/blends/{sha}")
    def blend(sha: str, x_farm_token: str | None = Header(None)):
        auth(x_farm_token)
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise HTTPException(400, "identificador inválido")
        path = data / "blends" / f"{sha}.blend"
        if not path.exists():
            raise HTTPException(404, "não encontrado")
        return FileResponse(path, media_type="application/octet-stream")

    # ---------- workers ----------

    @app.post("/api/workers", status_code=201)
    async def register(request: Request, x_farm_token: str | None = Header(None)):
        auth(x_farm_token)
        b = await request.json()
        return {"id": farm.register_worker(str(b.get("name", "")), b.get("caps") or {})}

    @app.post("/api/workers/{worker_id}/heartbeat")
    async def heartbeat(worker_id: str, request: Request, x_farm_token: str | None = Header(None)):
        auth(x_farm_token)
        b = await request.json()
        valid = guard(lambda: farm.heartbeat(worker_id, b.get("task_id"), b.get("token")))
        return {"task_valid": valid}

    @app.post("/api/workers/{worker_id}/lease")
    def lease(worker_id: str, x_farm_token: str | None = Header(None)):
        auth(x_farm_token)
        task = guard(lambda: farm.lease(worker_id))
        return task if task else Response(status_code=204)

    @app.put("/api/tasks/{task_id}/frames/{frame}")
    async def upload(task_id: int, frame: int, request: Request, x_farm_token: str | None = Header(None),
                     x_task_token: str = Header(...), x_render_seconds: float = Header(0)):
        auth(x_farm_token)
        body = await request.body()
        if not body.startswith(b"\x89PNG") or len(body) > MAX_FRAME:
            raise HTTPException(400, "envie o quadro em PNG")
        detail = guard(lambda: farm.job_detail_for_task(task_id))
        folder = data / "frames" / str(detail)
        folder.mkdir(exist_ok=True)
        path = folder / f"{frame:05d}.png"
        tmp = path.with_suffix(f".{secrets.token_hex(3)}.tmp")
        tmp.write_bytes(body)
        try:
            guard(lambda: farm.add_frame(task_id, x_task_token, frame, str(path), x_render_seconds))
        except HTTPException:
            tmp.unlink(missing_ok=True)
            raise
        tmp.replace(path)  # só troca o arquivo depois que a ficha foi aceita
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/{action}")
    async def finish(task_id: int, action: str, request: Request, x_farm_token: str | None = Header(None)):
        auth(x_farm_token)
        b = await request.json()
        tok = b.get("token", "")
        if action == "complete":
            guard(lambda: farm.complete(task_id, tok))
        elif action == "fail":
            guard(lambda: farm.fail(task_id, tok, str(b.get("error", ""))))
        elif action == "release":
            guard(lambda: farm.release(task_id, tok))
        else:
            raise HTTPException(404, "ação desconhecida")
        return {"ok": True}

    return app
