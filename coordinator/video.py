"""Junta os quadros de um trabalho concluído num MP4, com o FFmpeg."""
from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

_trava = threading.Lock()


class SemFFmpeg(RuntimeError):
    """O FFmpeg não está instalado na máquina que coordena."""


def montar(pasta: Path, primeiro: int, fps: int, destino: Path, timeout: float = 1800) -> Path:
    """Gera o vídeo uma vez por taxa de quadros; nas próximas, devolve o que já existe."""
    with _trava:  # dois cliques ao mesmo tempo não codificam duas vezes
        if destino.exists():
            return destino
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise SemFFmpeg("instale o FFmpeg na máquina que coordena para gerar o vídeo")
        destino.parent.mkdir(parents=True, exist_ok=True)
        tmp = destino.with_suffix(".parcial.mp4")
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-framerate", str(fps), "-start_number", str(primeiro),
               "-i", str(pasta / "%05d.png"),
               "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",  # o H.264 exige lados pares
               "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if r.returncode != 0:
                raise RuntimeError("o FFmpeg falhou: " + " | ".join(r.stderr.strip().splitlines()[-2:]))
            tmp.replace(destino)  # um vídeo interrompido no meio nunca é servido
        except subprocess.TimeoutExpired:
            raise RuntimeError("o FFmpeg demorou demais")
        finally:
            tmp.unlink(missing_ok=True)
        return destino
