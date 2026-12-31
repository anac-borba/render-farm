"""Quem de fato gera os quadros: o Blender, ou um simulador para testes e demonstrações."""
from __future__ import annotations

import collections
import json
import math
import queue
import secrets
import shutil
import subprocess
import textwrap
import threading
import time
from pathlib import Path

from .png import png_bytes

DIGITS = {"0": "111101101101111", "1": "010110010010111", "2": "111001111100111", "3": "111001111001111",
          "4": "101101111001001", "5": "111100111001111", "6": "111100111101111", "7": "111001001001001",
          "8": "111101111101111", "9": "111101111001111"}

def faixa(altura: int, pedaco: int, pedacos: int) -> tuple[int, int]:
    """As linhas de um pedaço, contando de cima."""
    if altura < pedacos:
        raise RuntimeError(f"a imagem tem {altura} linhas e não se divide em {pedacos} pedaços")
    return altura * pedaco // pedacos, altura * (pedaco + 1) // pedacos

SO_A_FAIXA = """
import bpy
r = bpy.context.scene.render
h = int(r.resolution_y * r.resolution_percentage / 100)
if h < {n}: raise SystemExit("a imagem tem menos linhas do que pedacos")
de, ate = h * {k} // {n}, h * ({k} + 1) // {n}
r.use_border = r.use_crop_to_border = True
r.border_min_x, r.border_max_x = 0, 1
r.border_min_y, r.border_max_y = (h - ate + 0.01) / h, min(1, (h - de + 0.01) / h)
"""

ABERTO = """
import json, sys, bpy
cena = bpy.context.scene
r = cena.render
formato = r.image_settings
if hasattr(formato, "media_type"): formato.media_type = "IMAGE"
formato.file_format = "PNG"
r.use_file_extension = False
if {n} > 1:
{faixa}

def tem_som():
    ed = cena.sequence_editor
    tiras = getattr(ed, "strips_all", None) or getattr(ed, "sequences_all", ()) if ed else ()
    return any(t.type == "SOUND" and not t.mute for t in tiras) or any(o.type == "SPEAKER" and o.data.sound and not o.data.muted for o in cena.objects)

def fazer(p):
    if "quadro" in p:
        cena.frame_set(p["quadro"])
        r.filepath = p["para"]
        bpy.ops.render.render(write_still=True)
        return {{}}
    if not tem_som(): return {{"som": False}}
    antes = cena.frame_start, cena.frame_end
    cena.frame_start, cena.frame_end = p["de"], p["ate"]
    try: bpy.ops.sound.mixdown(filepath=p["para"], container="FLAC", codec="FLAC", format="S16")
    finally: cena.frame_start, cena.frame_end = antes
    return {{"som": True, "fps": r.fps / r.fps_base}}

print("\\n{marca}" + json.dumps({{"pronto": True}}), flush=True)
while linha := sys.stdin.readline():
    try: resposta = fazer(json.loads(linha))
    except Exception as e: resposta = {{"erro": str(e) or type(e).__name__}}
    print("\\n{marca}" + json.dumps(resposta), flush=True)
"""

class SimulatedRenderer:
    """Desenha um quadro de teste e espera um tempo, como se estivesse renderizando."""

    name = "simulado"

    def __init__(self, seconds_per_frame: float = 1.0, hue: float = 0.6, w: int = 320, h: int = 180):
        self.seconds, self.hue, self.w, self.h = seconds_per_frame, hue, w, h

    def render(self, blend: Path | None, frame: int, out_dir: Path, pedaco: tuple[int, int] = (0, 1)) -> Path:
        time.sleep(self.seconds / pedaco[1])
        w, h, t = self.w, self.h, frame / 24
        px = bytearray(w * h * 3)
        cx, cy = w * (0.5 + 0.3 * math.cos(t)), h * (0.5 + 0.25 * math.sin(t * 1.3))
        for y in range(h):
            for x in range(w):
                d = math.hypot(x - cx, y - cy) / w
                glow = max(0.0, 1 - d * 3.2)
                i = (y * w + x) * 3
                r = 20 + 60 * (y / h) + 200 * glow * (0.6 + 0.4 * math.sin(self.hue * 6))
                g = 24 + 40 * (x / w) + 170 * glow
                b = 40 + 90 * (1 - y / h) + 120 * glow * (0.6 + 0.4 * math.cos(self.hue * 6))
                px[i], px[i + 1], px[i + 2] = min(255, int(r)), min(255, int(g)), min(255, int(b))
        for k, ch in enumerate(f"{frame:04d}"):
            for b, on in enumerate(DIGITS[ch]):
                if on == "1":
                    for yy in range(4):
                        for xx in range(4):
                            X, Y = 12 + k * 16 + (b % 3) * 4 + xx, 12 + (b // 3) * 4 + yy
                            px[(Y * w + X) * 3:(Y * w + X) * 3 + 3] = b"\xff\xff\xff"
        out = out_dir / f"{frame:05d}.png"
        de, ate = faixa(h, *pedaco)
        out.write_bytes(png_bytes(w, ate - de, bytes(px[de * w * 3:ate * w * 3])))
        return out

class BlenderRenderer:
    """Mantém um Blender aberto por arquivo e pede um quadro de cada vez."""

    name = "blender"

    def __init__(self, blender: str | None = None, timeout: float = 3600, threads: int | None = None):
        self.blender = blender or shutil.which("blender")
        self.threads = threads
        if not self.blender:
            raise RuntimeError("Blender não encontrado. Instale ou passe --blender /caminho/do/blender")
        self.timeout = timeout
        self._processo, self._aberto = None, None

    def _abrir(self, blend: Path, pedaco: tuple[int, int]) -> None:
        self.fechar()
        self._marca = f"FARM-{secrets.token_hex(8)}:"
        cmd = [self.blender, "--disable-autoexec", "-b", str(blend)]
        if self.threads:
            cmd += ["-t", str(self.threads)]
        cmd += ["--python-exit-code", "1", "--python-expr", ABERTO.format(n=pedaco[1], marca=self._marca, faixa=textwrap.indent(SO_A_FAIXA.format(k=pedaco[0], n=pedaco[1]), "    "))]
        self._processo = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          text=True, encoding="utf-8", errors="replace")
        self._respostas, self._final = queue.Queue(), collections.deque(maxlen=3)
        threading.Thread(target=self._ler, args=(self._processo, self._respostas, self._final, self._marca), daemon=True).start()
        self._aberto = (str(blend), pedaco)
        self._responder()

    @staticmethod
    def _ler(processo, respostas, final, marca) -> None:
        for linha in processo.stdout:
            if linha.startswith(marca):
                respostas.put(json.loads(linha[len(marca):]))
            elif linha.strip():
                final.append(linha.strip())
        respostas.put(None)

    def _responder(self) -> dict:
        try:
            r = self._respostas.get(timeout=self.timeout)
        except queue.Empty:
            self.fechar()
            raise RuntimeError(f"o Blender passou de {self.timeout:g} s") from None
        if r is None or "erro" in r:
            motivo = r["erro"] if r else " | ".join(self._final)
            self.fechar()
            raise RuntimeError("Blender falhou: " + (motivo or "fechou sozinho"))
        return r

    def _pedir(self, pedido: dict) -> dict:
        try:
            self._processo.stdin.write(json.dumps(pedido) + "\n")
            self._processo.stdin.flush()
        except OSError:
            pass
        return self._responder()

    def _garantir(self, blend: Path | None, pedaco: tuple[int, int]) -> None:
        if blend is None:
            raise RuntimeError("tarefa sem arquivo .blend")
        if self._processo is None or self._processo.poll() is not None or self._aberto != (str(blend), pedaco):
            self._abrir(blend, pedaco)

    def render(self, blend: Path | None, frame: int, out_dir: Path, pedaco: tuple[int, int] = (0, 1)) -> Path:
        self._garantir(blend, tuple(pedaco))
        out = out_dir / f"f_{frame:05d}.png"
        self._pedir({"quadro": frame, "para": str(out.resolve())})
        if not out.exists():
            raise RuntimeError("o Blender terminou sem salvar o quadro")
        return out

    def som(self, blend: Path | None, de: int, ate: int, out_dir: Path) -> tuple[Path, float] | None:
        """O áudio da cena no trecho do trabalho, e a taxa de quadros dela. Sem áudio, devolve None."""
        self._garantir(blend, self._aberto[1] if self._aberto and self._aberto[0] == str(blend) else (0, 1))
        out = out_dir / "som.flac"
        r = self._pedir({"de": de, "ate": ate, "para": str(out.resolve())})
        return (out, r["fps"]) if r["som"] and out.exists() else None

    def fechar(self) -> None:
        p, self._processo, self._aberto = self._processo, None, None
        if p is None:
            return
        p.kill()
        p.wait()
        try:
            p.stdin.close()
        except OSError:
            pass
