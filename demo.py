"""Demonstração: sobe a farm com três máquinas simuladas e derruba uma no meio do trabalho.

Uso: python demo.py   e abra http://localhost:8000
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

PORT, TOKEN = 8000, "demo"
URL = f"http://localhost:{PORT}"
py = sys.executable
procs = []

def start(*args):
    p = subprocess.Popen([py, "-m", *args], env={**os.environ, "FARM_TOKEN": TOKEN})
    procs.append(p)
    return p

def post(path, body=None):
    req = urllib.request.Request(URL + path, data=json.dumps(body).encode() if body else b"", method="POST",
                                 headers={"X-Farm-Token": TOKEN, "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req).read() or b"{}")

def job_status():
    return json.loads(urllib.request.urlopen(urllib.request.Request(URL + "/api/state", headers={"X-Farm-Token": TOKEN})).read())["jobs"][0]

try:
    start("coordinator", "--port", str(PORT), "--data", "dados-demo", "--lease-ttl", "8")
    time.sleep(2)
    print(f"Painel: {URL}   (token: {TOKEN})")
    workers = {
        "PC da Ana · RTX 2060": start("worker", "--server", URL, "--name", "PC da Ana · RTX 2060", "--simulate", "0.6"),
        "MacBook Air M4": start("worker", "--server", URL, "--name", "MacBook Air M4", "--simulate", "0.9"),
        "Nuvem · 4 vCPU": start("worker", "--server", URL, "--name", "Nuvem · 4 vCPU", "--simulate", "1.4"),
    }
    post("/api/jobs?name=Curta%20de%20teste&start=1&end=120&chunk=5&simulate=true")
    killed = False
    while (j := job_status())["status"] not in ("done", "failed"):
        if not killed and j["frames_done"] >= 40:
            print("Derrubando o MacBook sem aviso (kill -9)…")
            workers["MacBook Air M4"].send_signal(signal.SIGKILL)
            killed = True
        time.sleep(1)
    print(f"Fim: {j['frames_done']}/{j['frames_total']} quadros. O painel continua aberto; Ctrl+C para sair.")
    while True:
        time.sleep(1)
except KeyboardInterrupt:
    pass
finally:
    for p in reversed(procs):
        p.terminate()
        p.wait(timeout=10)
