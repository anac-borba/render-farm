(() => {
  const realFetch = window.fetch.bind(window);
  let py, chamar, pronto;
  const esperar = (ms) => new Promise((r) => setTimeout(r, ms));
  const json = (status, corpo) => new Response(JSON.stringify(corpo), { status, headers: { 'Content-Type': 'application/json' } });
  const ARQUIVOS = ['coordinator/scheduler.py', 'coordinator/png.py', 'worker/png.py', 'worker/renderers.py'];

  pronto = (async () => {
    py = await loadPyodide();
    await py.loadPackage('sqlite3');
    py.FS.mkdirTree('/app/worker'); py.FS.mkdirTree('/frames');
    py.FS.writeFile('/app/worker/__init__.py', '');
    for (const a of ARQUIVOS) {
      const texto = await (await realFetch('py/' + a)).text();
      py.FS.writeFile(a.startsWith('coordinator/') ? '/app/' + (a.endsWith('png.py') ? 'montagem.py' : 'scheduler.py') : '/app/' + a, texto);
    }
    await py.runPythonAsync(`
import sys, json
sys.path.insert(0, '/app')
from pathlib import Path
from scheduler import Farm
import montagem
from worker.renderers import SimulatedRenderer
farm = Farm(':memory:', lease_ttl=4, offline_after=4)
def chamar(nome, args):
    try:
        return json.dumps({'ok': getattr(farm, nome)(*json.loads(args))})
    except Exception as e:
        return json.dumps({'erro': str(e)})
def entregar(tarefa, frame, hue, pasta, seg):
    t, pasta = json.loads(tarefa), Path(pasta) / str(json.loads(tarefa)['pedaco'])
    pasta.mkdir(parents=True, exist_ok=True)
    try:
        feito = SimulatedRenderer(0, hue, 160, 90).render(None, frame, pasta, (t['pedaco'], t['pedacos']))
        if t['pedacos'] == 1:
            farm.add_frame(t['task_id'], t['token'], frame, str(feito), seg)
            return True
        guardado = pasta / f"{t['job_id']}-{frame}.png"
        prontos = farm.add_pedaco(t['task_id'], t['token'], frame, str(guardado), seg, lambda: feito.replace(guardado))
        if prontos:
            inteiro = Path('/frames') / f"{t['job_id']}-{frame}.png"
            inteiro.write_bytes(montagem.empilhar([Path(p).read_bytes() for p in prontos]))
            farm.quadro_montado(t['task_id'], t['token'], frame, str(inteiro), lambda: None)
        return True
    except Exception:
        return False
`);
    const f = py.globals.get('chamar');
    chamar = (nome, ...args) => { const r = JSON.parse(f(nome, JSON.stringify(args))); if ('erro' in r) throw new Error(r.erro); return r.ok; };
    window.__entregar = py.globals.get('entregar');
  })();

  window.fetch = async (url, opts = {}) => {
    const u = new URL(url, location.href);
    if (!u.pathname.includes('/api/')) return realFetch(url, opts);
    await pronto;
    const caminho = u.pathname.slice(u.pathname.indexOf('/api/'));
    const metodo = (opts.method || 'GET').toUpperCase();
    try {
      let m;
      if (metodo === 'GET' && caminho === '/api/state') return json(200, chamar('state'));
      if (metodo === 'GET' && (m = caminho.match(/^\/api\/jobs\/(\d+)$/))) return json(200, chamar('job_detail', +m[1]));
      if (metodo === 'POST' && caminho === '/api/jobs') {
        if (opts.body) return json(400, { detail: 'Nesta demonstração, só dá para criar trabalhos simulados.' });
        const q = u.searchParams;
        return json(201, { id: chamar('create_job', q.get('name') || '', +q.get('start'), +q.get('end'), +q.get('chunk') || 5, +q.get('priority') || 0, null, true, null, +q.get('pieces') || 1) });
      }
      if (metodo === 'POST' && (m = caminho.match(/^\/api\/jobs\/(\d+)\/(cancel|retry)$/))) {
        return json(200, m[2] === 'cancel' ? (chamar('cancel', +m[1]), { ok: true }) : { requeued: chamar('retry_failed', +m[1]) });
      }
      return json(404, { detail: 'não encontrado' });
    } catch (e) {
      return json(400, { detail: e.message });
    }
  };

  window.EventSource = class {
    constructor() {
      pronto.then(() => {
        this.onopen?.();
        const enviar = () => { chamar('reap'); this.onmessage?.({ data: JSON.stringify(chamar('state')) }); };
        enviar(); setInterval(enviar, 500);
      });
    }
    close() {}
  };

  const urls = new Map();
  const trocar = (img) => {
    const m = img.getAttribute('src')?.match(/\/api\/jobs\/(\d+)\/frames\/(\d+)\.png$/);
    if (!m || !chamar) return;
    try {
      const p = chamar('frame_path', +m[1], +m[2]);
      if (!urls.has(p)) urls.set(p, URL.createObjectURL(new Blob([py.FS.readFile(p)], { type: 'image/png' })));
      img.src = urls.get(p);
    } catch { /* quadro ainda não chegou */ }
  };
  new MutationObserver((ms) => ms.forEach((m) => m.addedNodes.forEach((n) => n.querySelectorAll?.('img').forEach(trocar)))).observe(document.documentElement, { childList: true, subtree: true });

  const MAQUINAS = [
    { nome: 'PC da Ana · RTX 2060', seg: 0.7, hue: 0.1 },
    { nome: 'MacBook Air M4', seg: 1.0, hue: 0.45 },
    { nome: 'Nuvem · 4 vCPU', seg: 1.4, hue: 0.8 },
  ];
  async function maquina(m) {
    m.id = chamar('register_worker', m.nome, {});
    m.viva = true;
    let tarefa = null;
    (async () => { while (true) { await esperar(1000); if (m.viva) chamar('heartbeat', m.id, tarefa?.task_id ?? null, tarefa?.token ?? null); } })();
    while (true) {
      if (!m.viva) { tarefa = null; await esperar(500); continue; }
      tarefa = chamar('lease', m.id);
      if (!tarefa) { await esperar(600); continue; }
      try {
        for (let f = tarefa.frame_start; f <= tarefa.frame_end; f++) {
          await esperar(m.seg * 1000 / tarefa.pedacos);
          if (!m.viva) throw new Error('caiu');
          if (!window.__entregar(JSON.stringify(tarefa), f, m.hue, `/frames/${m.id}`, m.seg / tarefa.pedacos)) throw new Error('recusado');
        }
        chamar('complete', tarefa.task_id, tarefa.token);
      } catch { /* a máquina caiu, ou a tarefa foi devolvida à fila */ }
      tarefa = null;
    }
  }

  const barra = () => {
    const b = document.createElement('div');
    b.id = 'demo';
    b.setAttribute('role', 'region');
    b.setAttribute('aria-label', 'Sobre a demonstração');
    b.innerHTML = `<span><b>Demonstração</b> · o coordenador de verdade, em Python, roda no seu navegador (Pyodide). As três máquinas são simuladas.</span>
      <button type="button" id="dDerrubar">Derrubar uma máquina</button><button type="button" id="dReligar">Religar todas</button>
      <a href="https://github.com/anac-borba/render-farm">Código no GitHub</a>`;
    document.body.prepend(b);
    const st = document.createElement('style');
    st.textContent = `#demo{display:flex;flex-wrap:wrap;align-items:center;gap:10px 14px;padding:10px 20px;background:#18202a;border-bottom:1px solid var(--line);font-size:13px;color:var(--muted)}
      #demo b{color:var(--acc)} #demo span{flex:1;min-width:240px}
      #demo button{background:transparent;border:1px solid var(--line);color:var(--ink);border-radius:8px;padding:6px 12px;font:inherit;cursor:pointer}
      #demo button:hover{border-color:var(--acc)} #demo a{color:var(--acc)}
      label:has(#fToken),label:has(#fFile),#bVideo{display:none!important}`;
    document.head.append(st);
    document.getElementById('dDerrubar').onclick = () => { const vivas = MAQUINAS.filter((m) => m.viva); if (vivas.length > 1) vivas[Math.floor(Math.random() * vivas.length)].viva = false; };
    document.getElementById('dReligar').onclick = () => MAQUINAS.forEach((m) => (m.viva = true));
  };
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', barra) : barra();

  pronto.then(async () => {
    MAQUINAS.forEach(maquina);
    chamar('create_job', 'Curta de teste', 1, 48, 4, 0, null, true);
    await esperar(9000);
    MAQUINAS[1].viva = false;
  });
})();
