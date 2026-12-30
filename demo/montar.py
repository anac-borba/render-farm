"""Monta a demonstração estática em _site/: o painel de verdade + o shim que roda o coordenador no navegador."""
import shutil
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
SAIDA = RAIZ / "_site"
shutil.rmtree(SAIDA, ignore_errors=True)
(SAIDA / "py" / "coordinator").mkdir(parents=True)
(SAIDA / "py" / "worker").mkdir(parents=True)
for a in ["coordinator/scheduler.py", "coordinator/png.py", "worker/png.py", "worker/renderers.py"]:
    shutil.copy(RAIZ / a, SAIDA / "py" / a)
for a in ["shim.js", "monitor.js"]:
    shutil.copy(RAIZ / "demo" / a, SAIDA / a)
html = (RAIZ / "coordinator" / "static" / "index.html").read_text(encoding="utf-8")
cabeca = ('<script src="monitor.js"></script>\n'
          '<script src="https://cdn.jsdelivr.net/pyodide/v0.27.2/full/pyodide.js"></script>\n'
          '<script src="shim.js"></script>\n<title>')
assert "<title>" in html
html = html.replace("<title>", cabeca, 1)
(SAIDA / "index.html").write_text(html, encoding="utf-8")
print("demonstração montada em", SAIDA)
