"""Junta os quadros de um trabalho concluído num MP4, com o FFmpeg."""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

_trava = threading.Lock()

class SemFFmpeg(RuntimeError):
    """O FFmpeg não está instalado na máquina que coordena."""

@dataclass
class Som:
    arquivo: Path
    fps: float

    @classmethod
    def da_pasta(cls, pasta: Path) -> Som | None:
        try:
            return cls(pasta / "som.flac", float(json.loads((pasta / "som.json").read_text())["fps"]))
        except FileNotFoundError:
            return None

    @staticmethod
    def guardar(pasta: Path, corpo: bytes, fps: float) -> None:
        pasta.mkdir(parents=True, exist_ok=True)
        for nome, dados in (("som.flac", corpo), ("som.json", json.dumps({"fps": round(fps, 6)}).encode())):
            tmp = pasta / f"{nome}.tmp"
            tmp.write_bytes(dados)
            tmp.replace(pasta / nome)

def _entrada_de_som(som: Som | None, fps: float) -> tuple[list[str], list[str]]:
    """Em outra taxa de quadros, o som acelera ou desacelera junto, sem mudar de tom."""
    if som is None:
        return [], []
    ritmo, filtros = fps / som.fps, []
    while abs(ritmo - 1) > 1e-6:
        passo = min(2.0, max(0.5, ritmo))
        filtros.append(f"atempo={passo:.6f}")
        ritmo /= passo
    return (["-i", str(som.arquivo)],
            ["-map", "0:v", "-map", "1:a", "-af", ",".join([*filtros, "apad"]), "-c:a", "aac", "-b:a", "192k", "-shortest"])

def montar(pasta: Path, primeiro: int, fps: float, destino: Path, timeout: float = 1800, som: Som | None = None) -> Path:
    """Gera o vídeo uma vez por taxa de quadros; nas próximas, devolve o que já existe."""
    with _trava:
        if destino.exists():
            return destino
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise SemFFmpeg("instale o FFmpeg na máquina que coordena para gerar o vídeo")
        destino.parent.mkdir(parents=True, exist_ok=True)
        tmp = destino.with_suffix(".parcial.mp4")
        entrada, saida = _entrada_de_som(som, fps)
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-framerate", f"{fps:g}", "-start_number", str(primeiro),
               "-i", str(pasta / "%05d.png"), *entrada, *saida,
               "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
               "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if r.returncode != 0:
                raise RuntimeError("o FFmpeg falhou: " + " | ".join(r.stderr.strip().splitlines()[-2:]))
            tmp.replace(destino)
        except subprocess.TimeoutExpired:
            raise RuntimeError("o FFmpeg demorou demais")
        finally:
            tmp.unlink(missing_ok=True)
        return destino
