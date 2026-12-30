"""Um quadro pesado dividido em faixas, feitas por máquinas diferentes, tem que sair igual ao quadro inteiro."""
import random
import struct
import subprocess
import sys
import threading
import zlib

import pytest
from fastapi.testclient import TestClient

from coordinator import png
from coordinator.api import create_app
from coordinator.scheduler import Farm
from worker.agent import Agent
from worker.png import png_bytes
from worker.renderers import SO_A_FAIXA, SimulatedRenderer, faixa

T = {"X-Farm-Token": "segredo"}


def montar(w, linhas, cor=2, profundidade=8, extras=(), partido=1):
    def parte(tipo, c):
        return struct.pack(">I", len(c)) + tipo + c + struct.pack(">I", zlib.crc32(tipo + c))
    dados = zlib.compress(b"".join(linhas))
    corte = len(dados) // partido + 1
    return (png.ASSINATURA + parte(b"IHDR", struct.pack(">IIBBBBB", w, len(linhas), profundidade, cor, 0, 0, 0)) + b"".join(parte(*e) for e in extras)
            + b"".join(parte(b"IDAT", dados[i:i + corte]) for i in range(0, len(dados), corte)) + parte(b"IEND", b""))


def filtrar(crua, acima, bpp, filtro):
    saida = bytearray([filtro])
    for i, v in enumerate(crua):
        a, b, c = crua[i - bpp] if i >= bpp else 0, acima[i], acima[i - bpp] if i >= bpp else 0
        p = a + b - c
        paeth = min((a, b, c), key=lambda x: (abs(p - x), (a, b, c).index(x)))
        saida.append((v - (0, a, b, (a + b) // 2, paeth)[filtro]) & 255)
    return bytes(saida)


def ler(dados):
    """Decodificador independente do que está sendo testado."""
    partes = list(png._partes(dados))
    w, h, prof, cor, *_ = struct.unpack(">IIBBBBB", partes[0][1])
    bits = png.CANAIS[cor] * prof
    n, bpp = (w * bits + 7) // 8, max(1, bits // 8)
    cru, acima, saida = zlib.decompress(b"".join(c for t, c in partes if t == b"IDAT")), bytes((w * bits + 7) // 8), []
    for y in range(h):
        f, linha = cru[y * (n + 1)], bytearray(cru[y * (n + 1) + 1:(y + 1) * (n + 1)])
        for i in range(n):
            a, b, c = linha[i - bpp] if i >= bpp else 0, acima[i], acima[i - bpp] if i >= bpp else 0
            p = a + b - c
            paeth = min((a, b, c), key=lambda x: (abs(p - x), (a, b, c).index(x)))
            linha[i] = (linha[i] + (0, a, b, (a + b) // 2, paeth)[f]) & 255
        acima = bytes(linha)
        saida.append(acima)
    return (w, h, prof, cor), saida


@pytest.mark.parametrize("cor,profundidade", [(0, 8), (2, 8), (6, 8), (2, 16), (6, 16), (3, 4), (0, 1)])
def test_empilhar_da_o_mesmo_que_a_imagem_inteira(cor, profundidade):
    r = random.Random(cor * 100 + profundidade)
    w, h = 13, 24
    bits = png.CANAIS[cor] * profundidade
    n, bpp = (w * bits + 7) // 8, max(1, bits // 8)
    imagem = [bytes(r.randrange(256) for _ in range(n)) for _ in range(h)]
    for pedacos in (1, 2, 5, 24):
        partes = []
        for k in range(pedacos):
            de, ate = faixa(h, k, pedacos)
            linhas = [filtrar(imagem[y], imagem[y - 1] if y > de else bytes(n), bpp, r.randrange(5)) for y in range(de, ate)]
            partes.append(montar(w, linhas, cor, profundidade, [(b"PLTE", bytes(48))] if cor == 3 else [], partido=r.choice([1, 3])))
        junto = png.empilhar(partes)
        assert png.inteiro(junto)
        assert ler(junto) == ((w, h, profundidade, cor), imagem)


@pytest.mark.parametrize("estrago", ["largura", "linhas a menos", "filtro inventado", "bomba"])
def test_pedaco_que_nao_combina_e_recusado(estrago):
    bom, linha = png_bytes(4, 2, bytes(24)), b"\0" + bytes(12)
    ruim = {"largura": png_bytes(5, 2, bytes(30)), "linhas a menos": montar(4, [linha]).replace(struct.pack(">II", 4, 1), struct.pack(">II", 4, 9)),
            "filtro inventado": montar(4, [b"\x09" + bytes(12)]), "bomba": montar(4, [linha]).replace(struct.pack(">II", 4, 1), struct.pack(">II", 2**31 - 1, 2**31 - 1))}[estrago]
    with pytest.raises(ValueError):
        png.empilhar([bom, ruim])


def test_quadro_so_fica_pronto_com_todos_os_pedacos(tmp_path):
    farm = Farm(str(tmp_path / "f.db"))
    c = TestClient(create_app(farm, tmp_path, token="segredo"))
    assert c.post("/api/jobs?simulate=1&start=7&end=7&pieces=3&chunk=9", headers=T).status_code == 201
    r = SimulatedRenderer(0, w=40, h=25)
    tarefas = [farm.lease(farm.register_worker(f"pc{i}")) for i in range(3)]
    assert [(t["frame_start"], t["pedaco"], t["pedacos"]) for t in tarefas] == [(7, 0, 3), (7, 1, 3), (7, 2, 3)]

    def enviar(t):
        corpo = r.render(None, 7, tmp_path, (t["pedaco"], 3)).read_bytes()
        return c.put(f"/api/tasks/{t['task_id']}/frames/7", content=corpo, headers={**T, "X-Task-Token": t["token"], "X-Render-Seconds": "2"}).status_code
    with pytest.raises(Exception, match="faltam"):
        farm.complete(tarefas[0]["task_id"], tarefas[0]["token"])
    assert [enviar(tarefas[2]), enviar(tarefas[0]), enviar(tarefas[0])] == [200] * 3
    assert farm.state()["jobs"][0]["frames_done"] == 0
    assert c.get("/api/jobs/1/frames/7.png", headers=T).status_code == 404
    assert [enviar(tarefas[1]), enviar(tarefas[1])] == [200] * 2, "repetir o envio depois de montado não pode dar erro"
    for t in tarefas:
        farm.complete(t["task_id"], t["token"])
    j = farm.state()["jobs"][0]
    assert (j["status"], j["frames_done"], j["frames_total"]) == ("done", 1, 1)
    assert farm.job_detail(1)["frames"][7]["seconds"] == 6
    pronto = c.get("/api/jobs/1/frames/7.png", headers=T).content
    assert ler(pronto)[1] == ler(r.render(None, 7, tmp_path).read_bytes())[1]
    assert [p.name for p in (tmp_path / "frames" / "1").iterdir()] == ["00007.png"]


def test_pedaco_que_falha_conta_um_quadro(tmp_path):
    farm = Farm(max_attempts=1)
    farm.create_job("x", 1, 2, simulate=True, pedacos=4)
    w = farm.register_worker("pc")
    for _ in range(3):
        t = farm.lease(w)
        farm.fail(t["task_id"], t["token"], "x")
    assert farm.state()["jobs"][0]["frames_failed"] == 1
    for ruim in (0, 33):
        with pytest.raises(ValueError):
            farm.create_job("x", 1, 1, simulate=True, pedacos=ruim)
    with pytest.raises(ValueError):
        farm.create_job("x", 1, 9000, simulate=True, pedacos=2)


def test_tres_maquinas_no_mesmo_quadro(tmp_path):
    from tests.test_robustez import esperar, ligar, porta_livre
    farm, porta = Farm(str(tmp_path / "f.db")), porta_livre()
    desligar = ligar(create_app(farm, tmp_path, token="segredo"), porta)
    farm.create_job("pesado", 1, 3, simulate=True, pedacos=4)
    ws = [Agent(f"http://127.0.0.1:{porta}", SimulatedRenderer(0.4, w=64, h=36), f"pc{i}", token="segredo", cache_dir=tmp_path / f"c{i}", poll=0.05, heartbeat=0.3, log=lambda *_: None) for i in range(3)]
    for w in ws:
        threading.Thread(target=w.run, daemon=True).start()
    pronto = esperar(lambda: farm.state()["jobs"][0]["status"] == "done")
    for w in ws:
        w.stop.set()
    desligar()
    assert pronto and len({t["worker"] for t in farm.job_detail(1)["tasks"]}) == 3
    for f in (1, 2, 3):
        certo = SimulatedRenderer(0, w=64, h=36).render(None, f, tmp_path).read_bytes()
        assert ler((tmp_path / "frames" / "1" / f"{f:05d}.png").read_bytes()) == ler(certo)


@pytest.mark.parametrize("altura,porcento", [(1080, 100), (1081, 50), (7, 100), (2160, 33)])
def test_faixas_do_blender_cobrem_todas_as_linhas(altura, porcento):
    """Roda o trecho que vai para o Blender com um bpy de mentira, arredondando em 32 bits como ele faz."""
    falso = f"""
import struct, sys, types
r = types.SimpleNamespace(resolution_y={altura}, resolution_percentage={porcento})
sys.modules['bpy'] = types.SimpleNamespace(context=types.SimpleNamespace(scene=types.SimpleNamespace(render=r)))
f32 = lambda x: struct.unpack('f', struct.pack('f', x))[0]
fim, h = None, int({altura} * {porcento} / 100)
for n in (1, 2, 3, 5, 7):
    linhas = []
    for k in range(n):
        exec(TRECHO.format(k=k, n=n))
        baixo, cima = int(f32(r.border_min_y) * h), int(f32(r.border_max_y) * h)
        linhas = list(range(baixo, cima)) + linhas
    assert linhas == list(range(h)), (n, len(linhas), h)
"""
    subprocess.run([sys.executable, "-c", f"TRECHO = {SO_A_FAIXA!r}\n{falso}"], check=True)
