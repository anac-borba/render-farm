"""API HTTP do coordenador: workers pedem tarefas e enviam quadros; o painel acompanha tudo ao vivo."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

from . import png, video
from .scheduler import Conflict, Farm, NotFound

STATIC = Path(__file__).parent / "static"
MAX_BLEND = 512 * 1024 * 1024
MAX_FRAME = 64 * 1024 * 1024
MAX_JSON = 64 * 1024
MAX_INTEIRO = 1_000_000_000
SESSAO = 30 * 24 * 3600
BLEND = (b"BLENDER", b"\x28\xb5\x2f\xfd", b"\x1f\x8b")

def politica(html: str) -> str:
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    marca = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    return (f"default-src 'none'; script-src 'sha256-{marca}'; style-src 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; connect-src 'self'; img-src 'self' data:; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")

def create_app(farm: Farm, data_dir: str | Path, token: str | None = None, reap_every: float = 1.0,
               certs: str | Path | None = None) -> FastAPI:
    data = Path(data_dir)
    cancelados = None
    if certs:
        from .certificados import Cancelados
        cancelados = Cancelados(Path(certs))
    (data / "blends").mkdir(parents=True, exist_ok=True)
    (data / "frames").mkdir(parents=True, exist_ok=True)
    for sobra in [*(data / "blends").glob("*.part"), *(data / "frames").glob("*/*.tmp")]:
        sobra.unlink(missing_ok=True)
    pagina = (STATIC / "index.html").read_text(encoding="utf-8")
    cabecalhos = {"Content-Security-Policy": politica(pagina), "X-Content-Type-Options": "nosniff",
                  "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache"}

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

    @app.exception_handler(OverflowError)
    async def numero_grande(request: Request, erro: OverflowError):
        return JSONResponse({"detail": "número grande demais"}, 400)

    @app.exception_handler(UnicodeEncodeError)
    async def texto_quebrado(request: Request, erro: UnicodeEncodeError):
        return JSONResponse({"detail": "texto inválido"}, 400)

    def confere(enviado: str | None) -> bool:
        return not token or secrets.compare_digest((enviado or "").encode(), token.encode())

    def assinatura(ate: str) -> str:
        return hmac.new((token or "").encode(), f"painel:{ate}".encode(), hashlib.sha256).hexdigest()

    def sessao(request: Request) -> bool:
        ate, _, marca = request.cookies.get("farm", "").partition(".")
        return (secrets.compare_digest(marca.encode(errors="replace"), assinatura(ate.encode(errors="replace").decode()).encode())
                and int(ate) > time.time())

    def maquina(request: Request, x_farm_token: str | None = Header(None)) -> str | None:
        """Quem está pedindo. Com certificados, vale o nome no certificado; sem eles, o token da farm."""
        if cancelados is None:
            if not confere(x_farm_token):
                raise HTTPException(401, "token inválido")
            return None
        quem = getattr(request.state, "maquina", None)
        if quem is None:
            raise HTTPException(401, "esta farm só aceita máquinas com certificado")
        if quem[1] in cancelados:
            raise HTTPException(403, "o certificado desta máquina foi cancelado")
        return quem[0]

    def painel(request: Request, x_farm_token: str | None = Header(None)) -> None:
        if not confere(x_farm_token) and not sessao(request):
            raise HTTPException(401, "entre com o token da farm")

    PAINEL = [Depends(painel)]

    async def receber(request: Request, limite: int) -> bytes:
        corpo = bytearray()
        async for parte in request.stream():
            corpo += parte
            if len(corpo) > limite:
                raise HTTPException(413, "arquivo grande demais")
        return bytes(corpo)

    async def ler_json(request: Request) -> dict:
        try:
            b = json.loads(await receber(request, MAX_JSON))
        except ValueError:
            b = None
        if not isinstance(b, dict):
            raise HTTPException(400, "envie um objeto JSON")
        return b

    def texto(valor) -> str:
        return valor if isinstance(valor, str) else ""

    async def receber_blend(request: Request) -> str | None:
        tmp = data / "blends" / f"{secrets.token_hex(8)}.part"
        soma, total, comeco = hashlib.sha256(), 0, b""
        try:
            with tmp.open("wb") as arquivo:
                async for parte in request.stream():
                    total += len(parte)
                    if total > MAX_BLEND:
                        raise HTTPException(413, "arquivo grande demais")
                    if len(comeco) < 7:
                        comeco += parte[:7 - len(comeco)]
                    soma.update(parte)
                    await asyncio.to_thread(arquivo.write, parte)
            if not total:
                return None
            if not comeco.startswith(BLEND):
                raise HTTPException(400, "isso não parece um arquivo .blend")
            tmp.replace(data / "blends" / f"{soma.hexdigest()}.blend")
            return soma.hexdigest()
        finally:
            tmp.unlink(missing_ok=True)

    def guard(fn):
        try:
            return fn()
        except NotFound:
            raise HTTPException(404, "não encontrado")
        except Conflict as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/")
    def index():
        return HTMLResponse(pagina, headers=cabecalhos)

    @app.get("/healthz")
    def saude():
        return {"ok": True}

    @app.post("/api/login")
    async def entrar(request: Request, response: Response):
        if not confere(str((await ler_json(request)).get("token", ""))):
            await asyncio.sleep(0.5)
            raise HTTPException(401, "token inválido")
        ate = str(int(time.time()) + SESSAO)
        response.set_cookie("farm", f"{ate}.{assinatura(ate)}", max_age=SESSAO, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https")
        return {"ok": True}

    @app.get("/api/state", dependencies=PAINEL)
    def state():
        return farm.state()

    @app.get("/api/stream", dependencies=PAINEL)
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

    @app.get("/api/jobs/{job_id}", dependencies=PAINEL)
    def job(job_id: int):
        return guard(lambda: farm.job_detail(job_id))

    @app.get("/api/jobs/{job_id}/frames/{frame}.png", dependencies=PAINEL)
    def frame(job_id: int, frame: int):
        path = guard(lambda: farm.frame_path(job_id, frame))
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/jobs/{job_id}/video.mp4", dependencies=PAINEL)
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

    @app.post("/api/jobs", status_code=201, dependencies=PAINEL)
    async def create_job(request: Request, name: str = "", simulate: bool = False,
                         start: int = Query(1, ge=-MAX_INTEIRO, le=MAX_INTEIRO), end: int = Query(1, ge=-MAX_INTEIRO, le=MAX_INTEIRO),
                         chunk: int = Query(5, ge=1, le=MAX_INTEIRO), priority: int = Query(0, ge=-MAX_INTEIRO, le=MAX_INTEIRO)):
        sha = await receber_blend(request)
        job_id = guard(lambda: farm.create_job(name, start, end, chunk, priority, sha, simulate and not sha))
        return {"id": job_id}

    @app.post("/api/jobs/{job_id}/cancel", dependencies=PAINEL)
    def cancel(job_id: int):
        guard(lambda: farm.cancel(job_id))
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/retry", dependencies=PAINEL)
    def retry(job_id: int):
        return {"requeued": guard(lambda: farm.retry_failed(job_id))}

    @app.get("/api/blends/{sha}")
    def blend(sha: str, quem: str | None = Depends(maquina)):
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise HTTPException(400, "identificador inválido")
        path = data / "blends" / f"{sha}.blend"
        if not path.exists():
            raise HTTPException(404, "não encontrado")
        return FileResponse(path, media_type="application/octet-stream")

    @app.post("/api/workers", status_code=201)
    async def register(request: Request, quem: str | None = Depends(maquina)):
        b = await ler_json(request)
        return {"id": farm.register_worker(quem or texto(b.get("name")), b["caps"] if isinstance(b.get("caps"), dict) else {}, quem)}

    @app.post("/api/workers/{worker_id}/heartbeat")
    async def heartbeat(worker_id: str, request: Request, quem: str | None = Depends(maquina)):
        b = await ler_json(request)
        task_id = b.get("task_id")
        if task_id is not None and type(task_id) is not int:
            raise HTTPException(400, "o número da tarefa precisa ser inteiro")
        valid = guard(lambda: farm.heartbeat(worker_id, task_id, texto(b.get("token")), quem))
        return {"task_valid": valid}

    @app.post("/api/workers/{worker_id}/lease")
    def lease(worker_id: str, quem: str | None = Depends(maquina)):
        task = guard(lambda: farm.lease(worker_id, quem))
        return task if task else Response(status_code=204)

    @app.put("/api/tasks/{task_id}/frames/{frame}")
    async def upload(task_id: int, frame: int, request: Request, quem: str | None = Depends(maquina),
                     x_task_token: str = Header(...), x_render_seconds: float = Header(0)):
        body = await receber(request, MAX_FRAME)
        if not await asyncio.to_thread(png.inteiro, body):
            raise HTTPException(400, "o quadro precisa ser um PNG inteiro")
        detail = guard(lambda: farm.job_detail_for_task(task_id))
        folder = data / "frames" / str(detail)
        folder.mkdir(exist_ok=True)
        path = folder / f"{frame:05d}.png"
        tmp = path.with_suffix(f".{secrets.token_hex(3)}.tmp")
        try:
            await asyncio.to_thread(tmp.write_bytes, body)
            guard(lambda: farm.add_frame(task_id, x_task_token, frame, str(path), x_render_seconds, lambda: tmp.replace(path), quem))
        finally:
            tmp.unlink(missing_ok=True)
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/{action}")
    async def finish(task_id: int, action: str, request: Request, quem: str | None = Depends(maquina)):
        b = await ler_json(request)
        tok = texto(b.get("token"))
        if action == "complete":
            guard(lambda: farm.complete(task_id, tok, quem))
        elif action == "fail":
            guard(lambda: farm.fail(task_id, tok, texto(b.get("error")), quem))
        elif action == "release":
            guard(lambda: farm.release(task_id, tok, quem))
        else:
            raise HTTPException(404, "ação desconhecida")
        return {"ok": True}

    return app
