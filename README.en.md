# Render farm

[![Tests](https://github.com/anac-borba/render-farm/actions/workflows/testes.yml/badge.svg)](https://github.com/anac-borba/render-farm/actions/workflows/testes.yml)
![Coverage 74%](https://img.shields.io/badge/coverage-74%25-a3b130)

*Leia em português: [README.md](README.md)*

Splits the rendering of a Blender animation across several computers. One machine coordinates the queue; the others pick up chunks of work, render them and send the frames back. If a machine dies halfway, its work goes back to the queue and another machine finishes it.

**[Open the demo](https://anac-borba.github.io/render-farm/)**: the real Python coordinator runs in the browser with Pyodide, while three simulated machines render frames and drop out.

<img src="docs/demo.gif" alt="Live dashboard: three machines render frames, one drops out midway and its frames go back to the queue" width="100%">

In the picture, the MacBook was killed with `kill -9` in the middle of a task. After 8 seconds without a signal, frames 36 to 40 went back to the queue and were rendered by another machine.

## The problem

Rendering an animation takes hours on one computer, yet most people have other idle machines. Putting them together looks simple until one shuts down midway, the network drops, or a late worker tries to deliver a frame that someone else already redid. This project is about handling those failures without losing or duplicating work.

## How it works

1. A job is split into tasks of a few frames each.
2. Each worker asks for a task and receives a **lease** with a deadline (30 s by default) and a unique **token**.
3. While rendering, the worker sends heartbeats that renew the lease.
4. If the heartbeats stop, the lease expires and the task returns to the queue, preferably for a different machine.
5. Frames and completion are only accepted with the current token (a *fencing token*), so a late worker is rejected and cannot overwrite the work of whoever took over.
6. A task that fails 3 times is marked as failed without blocking the rest of the job, and can be resubmitted from the dashboard.

## How much faster

Real measurement with Blender 4.0 ([`benchmark/medir.py`](benchmark/medir.py)): a 16-frame Cycles animation, with each worker limited to 1 core (`--threads 1`), as if each one were a separate machine.

| Workers | Total time | Speedup | Efficiency |
| --- | --- | --- | --- |
| 1 | 14.1 s | 1.00× | 100% |
| 2 | 7.5 s | 1.88× | 94% |
| 4 | 6.6 s | 2.14× | 53% |

Blender stays open between frames. It used to start again for each one: on a light 24-frame scene, one worker went from 11.4 s to 1.8 s. With four workers, the test machine no longer has a physical core for each.

The 11% missing from a perfect 2× is the cost of coordination: Blender starts from scratch for every frame, the worker downloads the `.blend` once and uploads each PNG to the coordinator. To measure more workers, run the "Medição de ganho" job in Actions (4-core machine, 1, 2 and 4 workers).

## Decisions

| Decision | Reason | Cost |
|---|---|---|
| Lease with a deadline instead of asking whether the worker is alive | Works even when a machine vanishes without notice, with no open connection | A machine that dies holds its task until the lease expires |
| New token on every lease (fencing token) | Stops a late worker from overwriting frames from whoever took the task | One extra column and one check on every upload |
| SQLite with locked transactions | One coordinator, no database server to install, no task handed out twice | The coordinator is a single point of failure; for several I would use Postgres with `SELECT … FOR UPDATE SKIP LOCKED` |
| Worker uses only the Python standard library | Installs on any machine with Python, no `pip` | A bit more hand-written HTTP code |
| Workers pull tasks instead of the coordinator pushing | Each machine pulls at its own pace, so faster ones naturally do more | One query every 2 s while the queue is empty |

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

105 tests. The scheduler tests use a fake clock to simulate time passing. The integration test starts the real coordinator, connects three workers, kills one midway and checks that all 60 frames arrive, none missing and none repeated.

One last test uses **real Blender**: it builds a scene with a spinning cube, uploads the `.blend` through the API, and two workers render the 6 frames with Cycles. In CI it runs in its own job that installs Blender; on machines without Blender it is skipped.

## Run

```bash
pip install -r requirements.txt
python demo.py   # three simulated machines, one is killed midway; open http://localhost:8000
```

With real Blender on several computers of the same network:

```bash
python -m coordinator --token a-secret                                   # on the coordinating machine
python -m worker --server http://COORDINATOR-IP:8000 --name "Living room PC" --token a-secret   # on each worker
```

### With Docker

```bash
FARM_TOKEN=secret docker compose up --build    # coordinator + 2 workers on one machine
```

On several machines, run the coordinator on one and, on each of the others, `docker run -e FARM_TOKEN=secret render-farm python -m worker --server http://COORDINATOR-IP:8000`. The image includes Blender. CI starts the compose setup and checks that both workers connect.

## Known limits

- Without `--s3`, frames pass through the coordinator. With it, each worker uploads straight to S3-compatible storage, except for frames split into pieces.
- Without `--certs`, machines share one token over plain HTTP. People can have separate accounts (`python -m coordinator.pessoas`), and each one only sees their own jobs. Outside your home network, put an HTTPS proxy in front.
- The final video carries the scene's sound and needs FFmpeg on the coordinating machine. For another frame rate, use `/api/jobs/1/video.mp4?fps=30`.

MIT license.
