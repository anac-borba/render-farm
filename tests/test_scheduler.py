import pytest

from coordinator.scheduler import Conflict, Farm

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

@pytest.fixture
def farm():
    clock = Clock()
    f = Farm(clock=clock, lease_ttl=30, max_attempts=3, offline_after=15)
    f.clock_ = clock
    return f

def done_task(farm, task):
    for fr in range(task["frame_start"], task["frame_end"] + 1):
        farm.add_frame(task["task_id"], task["token"], fr, f"/tmp/{fr}.png", 1.0)
    farm.complete(task["task_id"], task["token"])

def test_divide_o_trabalho_em_tarefas(farm):
    job = farm.create_job("Teste", 1, 12, chunk=5, simulate=True)
    tasks = farm.job_detail(job)["tasks"]
    assert [(t["frame_start"], t["frame_end"]) for t in tasks] == [(1, 5), (6, 10), (11, 12)]

@pytest.mark.parametrize("args", [(5, 1, 1), (1, 20000, 5), (1, 10, 0)])
def test_recusa_trabalho_invalido(farm, args):
    with pytest.raises(ValueError):
        farm.create_job("x", *args, simulate=True)

def test_nunca_entrega_a_mesma_tarefa_para_dois_workers(farm):
    farm.create_job("Teste", 1, 10, chunk=5, simulate=True)
    a, b, c = (farm.register_worker(n) for n in "abc")
    ta, tb = farm.lease(a), farm.lease(b)
    assert ta["task_id"] != tb["task_id"]
    assert farm.lease(c) is None

def test_trabalho_conclui_quando_todas_as_tarefas_terminam(farm):
    job = farm.create_job("Teste", 1, 6, chunk=3, simulate=True)
    w = farm.register_worker("w")
    done_task(farm, farm.lease(w))
    assert farm.state()["jobs"][0]["status"] == "running"
    done_task(farm, farm.lease(w))
    assert farm.state()["jobs"][0]["status"] == "done"
    assert farm.state()["jobs"][0]["frames_done"] == 6

def test_nao_conclui_sem_todos_os_quadros(farm):
    farm.create_job("Teste", 1, 3, chunk=3, simulate=True)
    w = farm.register_worker("w")
    t = farm.lease(w)
    farm.add_frame(t["task_id"], t["token"], 1, "/tmp/1.png", 1)
    with pytest.raises(Conflict):
        farm.complete(t["task_id"], t["token"])

def test_worker_que_some_tem_a_tarefa_devolvida(farm):
    farm.create_job("Teste", 1, 5, chunk=5, simulate=True)
    a, b = farm.register_worker("a"), farm.register_worker("b")
    first = farm.lease(a)
    farm.clock_.t += 31
    farm.heartbeat(b)
    second = farm.lease(b)
    assert second["task_id"] == first["task_id"] and second["attempt"] == 2

def test_batimento_renova_o_emprestimo(farm):
    farm.create_job("Teste", 1, 5, chunk=5, simulate=True)
    a = farm.register_worker("a")
    t = farm.lease(a)
    for _ in range(4):
        farm.clock_.t += 20
        assert farm.heartbeat(a, t["task_id"], t["token"]) is True
    assert farm.reap() == 0

def test_worker_atrasado_nao_sobrescreve_quem_assumiu(farm):
    """Ficha de posse: o worker antigo volta depois do vencimento e é recusado."""
    farm.create_job("Teste", 1, 1, chunk=1, simulate=True)
    a, b = farm.register_worker("a"), farm.register_worker("b")
    old = farm.lease(a)
    farm.clock_.t += 31
    new = farm.lease(b)
    with pytest.raises(Conflict):
        farm.add_frame(old["task_id"], old["token"], 1, "/tmp/velho.png", 1)
    with pytest.raises(Conflict):
        farm.complete(old["task_id"], old["token"])
    assert farm.heartbeat(a, old["task_id"], old["token"]) is False
    done_task(farm, new)

def test_falha_tenta_outra_maquina_e_desiste_no_limite(farm):
    job = farm.create_job("Teste", 1, 1, chunk=1, simulate=True)
    a, b = farm.register_worker("a"), farm.register_worker("b")
    t = farm.lease(a)
    farm.fail(t["task_id"], t["token"], "sem memória")
    assert farm.lease(a) is None
    for w in (b, a):
        t = farm.lease(w)
        farm.fail(t["task_id"], t["token"], "erro")
    st = farm.state()["jobs"][0]
    assert st["status"] == "failed" and st["frames_failed"] == 1
    assert farm.retry_failed(job) == 1
    assert farm.lease(b) is not None

def test_sozinho_o_worker_pode_tentar_de_novo(farm):
    farm.create_job("Teste", 1, 1, chunk=1, simulate=True)
    a = farm.register_worker("a")
    t = farm.lease(a)
    farm.fail(t["task_id"], t["token"], "erro")
    assert farm.lease(a) is not None

def test_devolver_ao_desligar_nao_conta_como_falha(farm):
    farm.create_job("Teste", 1, 1, chunk=1, simulate=True)
    a = farm.register_worker("a")
    t = farm.lease(a)
    farm.release(t["task_id"], t["token"])
    assert farm.lease(a)["attempt"] == 1

def test_cancelar_invalida_o_trabalho_em_andamento(farm):
    job = farm.create_job("Teste", 1, 10, chunk=5, simulate=True)
    a = farm.register_worker("a")
    t = farm.lease(a)
    farm.cancel(job)
    assert farm.heartbeat(a, t["task_id"], t["token"]) is False
    assert farm.lease(a) is None
    assert farm.state()["jobs"][0]["status"] == "canceled"

def test_prioridade_passa_na_frente(farm):
    farm.create_job("Comum", 1, 5, chunk=5, simulate=True)
    urgente = farm.create_job("Urgente", 1, 5, chunk=5, priority=10, simulate=True)
    assert farm.lease(farm.register_worker("a"))["job_id"] == urgente

def test_estado_mostra_workers_offline_e_previsao(farm):
    farm.create_job("Teste", 1, 10, chunk=5, simulate=True)
    a, b = farm.register_worker("a"), farm.register_worker("b")
    done_task(farm, farm.lease(a))
    farm.clock_.t += 20
    farm.heartbeat(a)
    st = farm.state()
    on = {w["name"]: w["online"] for w in st["workers"]}
    assert on == {"a": True, "b": False}
    assert st["jobs"][0]["eta_seconds"] == pytest.approx(5.0)

def test_quadro_simulado_vale_para_qualquer_nome_de_maquina(tmp_path):
    from worker.renderers import SimulatedRenderer
    for hue in (0.0, 0.26, 0.5, 0.77, 0.99):
        assert SimulatedRenderer(0, hue=hue, w=64, h=36).render(None, 3, tmp_path).read_bytes().startswith(b"\x89PNG")

def test_reenvio_do_mesmo_quadro_nao_conta_duas_vezes(farm):
    farm.create_job("Teste", 1, 2, chunk=2, simulate=True)
    w = farm.register_worker("pc")
    t = farm.lease(w)
    farm.add_frame(t["task_id"], t["token"], 1, "/tmp/1.png", 2.0)
    farm.add_frame(t["task_id"], t["token"], 1, "/tmp/1.png", 2.0)
    farm.add_frame(t["task_id"], t["token"], 2, "/tmp/2.png", -50.0)
    maquina = farm.state()["workers"][0]
    assert maquina["frames_done"] == 2
    assert maquina["avg_seconds"] == 1.0

def test_quadros_por_minuto_nao_depende_de_quando_o_painel_abriu(farm):
    w = farm.register_worker("a")
    assert farm.state()["frames_per_minute"] == 0
    farm.create_job("Teste", 1, 10, chunk=5, simulate=True)
    task = farm.lease(w)
    farm.clock_.t += 10
    done_task(farm, task)
    assert farm.state()["frames_per_minute"] == 30
    farm.clock_.t += 120
    assert farm.state()["frames_per_minute"] == 0

def test_banco_de_uma_versao_anterior_ganha_a_coluna_nova(tmp_path):
    import sqlite3
    caminho = tmp_path / "farm.db"
    velho = sqlite3.connect(caminho)
    velho.execute("CREATE TABLE frames (job_id INTEGER NOT NULL, frame INTEGER NOT NULL, path TEXT NOT NULL, worker_id TEXT, seconds REAL, task_id INTEGER, PRIMARY KEY (job_id, frame))")
    velho.execute("INSERT INTO frames VALUES (1, 1, '/tmp/1.png', 'w', 1.0, 1)")
    velho.commit()
    velho.close()
    assert Farm(str(caminho)).state()["frames_per_minute"] == 0
