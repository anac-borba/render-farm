"""Quem de fato gera os quadros: o Blender, ou um simulador para testes e demonstrações."""
from __future__ import annotations

import math
import shutil
import subprocess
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
    """Chama o Blender em modo sem tela para renderizar um quadro."""

    name = "blender"

    def __init__(self, blender: str | None = None, timeout: float = 3600, threads: int | None = None):
        self.blender = blender or shutil.which("blender")
        self.threads = threads
        if not self.blender:
            raise RuntimeError("Blender não encontrado. Instale ou passe --blender /caminho/do/blender")
        self.timeout = timeout

    def render(self, blend: Path | None, frame: int, out_dir: Path, pedaco: tuple[int, int] = (0, 1)) -> Path:
        if blend is None:
            raise RuntimeError("tarefa sem arquivo .blend")
        pattern = out_dir / "f_#####"
        cmd = [self.blender, "--disable-autoexec", "-b", str(blend), "-o", str(pattern), "-F", "PNG", "-x", "1"]
        if self.threads:
            cmd += ["-t", str(self.threads)]
        if pedaco[1] > 1:
            cmd += ["--python-exit-code", "1", "--python-expr", SO_A_FAIXA.format(k=pedaco[0], n=pedaco[1])]
        cmd += ["-f", str(frame)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
        out = out_dir / f"f_{frame:05d}.png"
        if r.returncode != 0 or not out.exists():
            tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
            raise RuntimeError("Blender falhou: " + " | ".join(tail))
        return out
