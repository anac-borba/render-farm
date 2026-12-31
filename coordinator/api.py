"""API HTTP do coordenador: workers pedem tarefas e enviam quadros; o painel acompanha tudo ao vivo."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

from . import png, video
from .scheduler import MAX_PEDACOS, Conflict, Farm, NotFound

STATIC = Path(__file__).parent / "static"
MAX_BLEND = 512 * 1024 * 1024
MAX_FRAME = 64 * 1024 * 1024
MAX_SOM = 256 * 1024 * 1024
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
               certs: str | Path | None = None, armazem=None) -> FastAPI:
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
                  "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache",
                  "Permissions-Policy": "camera=(), geolocation=(), microphone=()"}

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

    @app.middleware("http")
    async def isolar(request: Request, seguir):
        r = await seguir(request)
        r.headers.setdefault("X-Content-Type-Options", "nosniff")
        r.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        r.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        return r

    @app.exception_handler(OverflowError)
    async def numero_grande(request: Request, erro: OverflowError):
        return JSONResponse({"detail": "número grande demais"}, 400)

    @app.exception_handler(UnicodeEncodeError)
    async def texto_quebrado(request: Request, erro: UnicodeEncodeError):
        return JSONResponse({"detail": "texto inválido"}, 400)

    def confere(enviado: str | None) -> bool:
        return not token or secrets.compare_digest((enviado or "").encode(), token.encode())

    CHEFE = {"id": None, "nome": None, "admin": 1, "marca": ""}

    def quem_entrou(enviado: str | None) -> dict | None:
        """Quem administra usa o token da farm. As outras pessoas têm um token cada uma."""
        return CHEFE if confere(enviado) else farm.pessoa(token=enviado) if enviado else None

    def assinatura(ate: str, p: dict) -> str:
        return hmac.new((token or "").encode(), f"painel:{ate}:{p['id']}:{p['marca']}".encode(), hashlib.sha256).hexdigest()

    def sessao(request: Request) -> dict | None:
        partes = request.cookies.get("farm", "").split(".")
        if len(partes) != 3 or not all(re.fullmatch(r"[0-9]{1,12}", x) for x in partes[:2]):
            return None
        ate, quem, marca = partes
        p = CHEFE if quem == "0" else farm.pessoa(id=int(quem))
        valida = p and secrets.compare_digest(marca.encode(errors="replace"), assinatura(ate, p).encode()) and int(ate) > time.time()
        return p if valida else None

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

    def painel(request: Request, x_farm_token: str | None = Header(None)) -> dict:
        p = quem_entrou(x_farm_token) or sessao(request)
        if not p:
            raise HTTPException(401, "entre com o seu token")
        return p

    def dona(p: dict) -> int | None:
        return None if p["admin"] else p["id"]

    def do_trabalho(job_id: int, p: dict = Depends(painel)) -> dict:
        guard(lambda: farm.conferir_dona(job_id, dona(p)))
        return p

    PAINEL = [Depends(do_trabalho)]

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
        p = quem_entrou(str((await ler_json(request)).get("token", "")))
        if not p:
            await asyncio.sleep(0.5)
            raise HTTPException(401, "token inválido")
        ate = str(int(time.time()) + SESSAO)
        response.set_cookie("farm", f"{ate}.{p['id'] or 0}.{assinatura(ate, p)}", max_age=SESSAO, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https")
        return {"ok": True}

    def estado(p: dict) -> dict:
        return {**farm.state(dona(p)), "eu": {"nome": p["nome"], "admin": bool(p["admin"])}}

    @app.get("/api/state")
    def state(p: dict = Depends(painel)):
        return estado(p)

    @app.get("/api/stream")
    async def stream(request: Request, p: dict = Depends(painel)):
        def agora():
            return estado(p) if p["id"] is None or farm.pessoa(id=p["id"]) == p else None

        async def gen():
            last = None
            while not await request.is_disconnected():
                e = await asyncio.to_thread(agora)
                if e is None:
                    return
                s = json.dumps(e)
                if s != last:
                    yield f"data: {s}\n\n"
                    last = s
                await asyncio.sleep(0.5)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.get("/api/jobs/{job_id}", dependencies=PAINEL)
    def job(job_id: int):
        return guard(lambda: farm.job_detail(job_id))

    def aqui(job_id: int, frame: int, onde: str) -> Path:
        if not onde.startswith("s3:"):
            return Path(onde)
        if armazem is None:
            raise HTTPException(503, "este quadro está no armazenamento externo, e o coordenador foi ligado sem ele")
        return armazem.trazer(onde[3:], data / "frames" / str(job_id) / f"{frame:05d}.png")

    @app.get("/api/jobs/{job_id}/frames/{frame}.png", dependencies=PAINEL)
    def frame(job_id: int, frame: int):
        path = guard(lambda: farm.frame_path(job_id, frame))
        return FileResponse(aqui(job_id, frame, path), media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/jobs/{job_id}/video.mp4", dependencies=PAINEL)
    def video_final(job_id: int, fps: int | None = Query(None, ge=1, le=60)):
        j = guard(lambda: farm.job_detail(job_id))["job"]
        if j["status"] != "done":
            raise HTTPException(409, "o vídeo só sai quando todos os quadros estiverem prontos")
        pasta = data / "frames" / str(job_id)
        som = video.Som.da_pasta(pasta)
        taxa = fps or (som.fps if som else 24)
        destino = data / "videos" / f"{job_id}-{taxa:g}fps{'-som' if som else ''}.mp4"
        try:
            if armazem is not None and not destino.exists():
                with ThreadPoolExecutor(8) as varios:
                    list(varios.map(lambda f: aqui(job_id, f, farm.frame_path(job_id, f)), range(j["frame_start"], j["frame_end"] + 1)))
            video.montar(pasta, j["frame_start"], taxa, destino, som=som)
        except video.SemFFmpeg as e:
            raise HTTPException(503, str(e))
        except RuntimeError as e:
            raise HTTPException(500, str(e))
        return FileResponse(destino, media_type="video/mp4", filename=f"trabalho-{job_id}.mp4")

    @app.post("/api/jobs", status_code=201)
    async def create_job(request: Request, p: dict = Depends(painel), name: str = "", simulate: bool = False,
                         start: int = Query(1, ge=-MAX_INTEIRO, le=MAX_INTEIRO), end: int = Query(1, ge=-MAX_INTEIRO, le=MAX_INTEIRO),
                         chunk: int = Query(5, ge=1, le=MAX_INTEIRO), priority: int = Query(0, ge=-MAX_INTEIRO, le=MAX_INTEIRO),
                         pieces: int = Query(1, ge=1, le=MAX_PEDACOS)):
        if priority > 0 and not p["admin"]:
            raise HTTPException(403, "só quem administra a farm passa um trabalho na frente")
        sha = await receber_blend(request)
        job_id = guard(lambda: farm.create_job(name, start, end, chunk, priority, sha, simulate and not sha, p["id"], pieces))
        return {"id": job_id}

    @app.post("/api/jobs/{job_id}/cancel", dependencies=PAINEL)
    def cancel(job_id: int):
        guard(lambda: farm.cancel(job_id))
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/retry", dependencies=PAINEL)
    def retry(job_id: int):
        return {"requeued": guard(lambda: farm.retry_failed(job_id))}

    @app.get("/api/blends/{sha}")
    def blend(sha: str, quem: str | None = Depends(maquina), x_task_id: int = Header(...), x_task_token: str = Header(...)):
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise HTTPException(400, "identificador inválido")
        guard(lambda: farm.conferir_blend(sha, x_task_id, x_task_token, quem))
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
        if not task:
            return Response(status_code=204)
        return {**task, "direto": armazem is not None and task["pedacos"] == 1}

    @app.post("/api/tasks/{task_id}/frames/{frame}/envio")
    async def vaga(task_id: int, frame: int, request: Request, quem: str | None = Depends(maquina), x_task_token: str = Header(...)):
        b = await ler_json(request)
        soma, tamanho = texto(b.get("soma")), b.get("tamanho")
        if armazem is None:
            raise HTTPException(409, "esta farm não usa armazenamento externo")
        if type(tamanho) is not int or not 0 < tamanho <= MAX_FRAME or not re.fullmatch(r"[A-Za-z0-9+/]{43}=", soma):
            raise HTTPException(400, "envie a soma e o tamanho do quadro")
        job_id = guard(lambda: farm.conferir_tarefa(task_id, x_task_token, frame, quem))
        return armazem.vaga(chave_do_quadro(job_id, frame, x_task_token), soma, tamanho)

    def chave_do_quadro(job_id: int, frame: int, ficha: str) -> str:
        return armazem.nome(str(job_id), f"{frame:05d}-{hashlib.sha256(ficha.encode()).hexdigest()[:16]}.png")

    @app.post("/api/tasks/{task_id}/frames/{frame}/pronto")
    async def pronto(task_id: int, frame: int, request: Request, quem: str | None = Depends(maquina),
                     x_task_token: str = Header(...), x_render_seconds: float = Header(0)):
        b = await ler_json(request)
        job_id = guard(lambda: farm.conferir_tarefa(task_id, x_task_token, frame, quem))
        if armazem is None or b.get("chave") != chave_do_quadro(job_id, frame, x_task_token):
            raise HTTPException(400, "este quadro não é o da sua tarefa")
        if await asyncio.to_thread(armazem.tamanho, b["chave"]) != b.get("tamanho"):
            raise HTTPException(400, "o quadro não chegou inteiro ao armazenamento")
        antigo = data / "frames" / str(job_id) / f"{frame:05d}.png"
        guard(lambda: farm.add_frame(task_id, x_task_token, frame, "s3:" + b["chave"], x_render_seconds, lambda: antigo.unlink(missing_ok=True), quem))
        return {"ok": True}

    @app.put("/api/tasks/{task_id}/som")
    async def som(task_id: int, request: Request, quem: str | None = Depends(maquina), x_task_token: str = Header(...),
                  x_fps: float = Header(..., ge=1, le=240)):
        corpo = await receber(request, MAX_SOM)
        if not corpo.startswith(b"fLaC"):
            raise HTTPException(400, "o som precisa ser um FLAC")
        job_id = guard(lambda: farm.conferir_tarefa(task_id, x_task_token, None, quem))
        await asyncio.to_thread(video.Som.guardar, data / "frames" / str(job_id), corpo, x_fps)
        return {"ok": True}

    @app.put("/api/tasks/{task_id}/frames/{frame}")
    async def upload(task_id: int, frame: int, request: Request, quem: str | None = Depends(maquina),
                     x_task_token: str = Header(...), x_render_seconds: float = Header(0)):
        body = await receber(request, MAX_FRAME)
        if not await asyncio.to_thread(png.inteiro, body):
            raise HTTPException(400, "o quadro precisa ser um PNG inteiro")
        detail = guard(lambda: farm.job_detail_for_task(task_id))
        folder = data / "frames" / str(detail["job_id"])
        folder.mkdir(exist_ok=True)
        inteiro, dividido = folder / f"{frame:05d}.png", detail["pedacos"] > 1
        path = folder / f"{frame:05d}.p{detail['pedaco']}.png" if dividido else inteiro
        tmp = path.with_suffix(f".{secrets.token_hex(3)}.tmp")
        try:
            await asyncio.to_thread(tmp.write_bytes, body)
            if not dividido:
                guard(lambda: farm.add_frame(task_id, x_task_token, frame, str(path), x_render_seconds, lambda: tmp.replace(path), quem))
                return {"ok": True}
            pedacos = guard(lambda: farm.add_pedaco(task_id, x_task_token, frame, str(path), x_render_seconds, lambda: tmp.replace(path), quem))
            if pedacos:
                montado = await asyncio.to_thread(lambda: guard(lambda: png.empilhar([Path(p).read_bytes() for p in pedacos])))
                await asyncio.to_thread(tmp.write_bytes, montado)
                guard(lambda: farm.quadro_montado(task_id, x_task_token, frame, str(inteiro), lambda: tmp.replace(inteiro), quem))
                for p in pedacos:
                    Path(p).unlink(missing_ok=True)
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
