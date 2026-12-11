'use strict';

// Ponte com o app Android (só existe dentro do APK).
const NATIVE = window.PControlApp || null;

// App novo: a tela do PC chega como vídeo, que o app mostra atrás da página (bem menos atraso).
// Navegadores e o app antigo continuam com as imagens de sempre.
const NATIVE_VIDEO = (() => {
  try {
    return ['videoStart', 'videoConfig', 'videoStop', 'videoRect'].every(m => typeof NATIVE?.[m] === 'function')
      && !!NATIVE.videoSupported?.();
  } catch {
    return false;
  }
})();

const $ = (sel, el = document) => el.querySelector(sel);
const $$ = (sel, el = document) => [...el.querySelectorAll(sel)];
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const SVG_NS = 'http://www.w3.org/2000/svg';

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

function icon(name, cls = '') {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', `i ${cls}`);
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', `#i-${name}`);
  svg.append(use);
  return svg;
}

const store = {
  get(key, fallback) {
    try { const v = localStorage.getItem(`pc.${key}`); return v == null ? fallback : JSON.parse(v); } catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(`pc.${key}`, JSON.stringify(value)); } catch { /* sem armazenamento */ }
  },
};

function fmtBytes(n) {
  if (n == null) return '';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n >= 100 || i === 0 ? 0 : 1).replace('.', ',')} ${units[i]}`;
}

function fmtDuration(sec) {
  const d = Math.floor(sec / 86400), hrs = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
  if (d) return `${d}d ${hrs}h`;
  if (hrs) return `${hrs}h ${m}min`;
  return `${m}min`;
}

function vibrate(ms = 12) { try { navigator.vibrate?.(ms); } catch { /* sem vibração */ } }

// --- API ---------------------------------------------------------------

// Sem tempo limite, um pedido feito na hora em que o celular troca de rede pode ficar parado
// para sempre (e com ele a reconexão).
async function api(path, { method = 'GET', body, timeout = 10000 } = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeout);
  const opts = { method, headers: {}, credentials: 'same-origin', signal: ctrl.signal };
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  let res, data;
  try {
    res = await fetch(path, opts);
    data = await res.json().catch(err => { if (ctrl.signal.aborted) throw err; return {}; });
  } catch {
    throw new Error(ctrl.signal.aborted ? 'O PC demorou para responder.' : 'Sem conexão com o PC.');
  } finally {
    clearTimeout(timer);
  }
  if (res.status === 401) {
    showLogin();
    throw new Error('Entre de novo.');
  }
  if (!res.ok) throw new Error(data.error || `Erro ${res.status}`);
  return data;
}
const post = (path, body = {}, opts = {}) => api(path, { ...opts, method: 'POST', body });

// --- toast, folhas e páginas ---------------------------------------------

let toastTimer = 0;
function toast(msg, kind = '') {
  const el = $('#toast');
  el.textContent = msg;
  el.className = `toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = 'toast'; }, 2600);
}

async function attempt(fn, okMsg) {
  try {
    const result = await fn();
    if (okMsg) toast(okMsg);
    return result;
  } catch (err) {
    toast(err.message, 'err');
    return undefined;
  }
}

function sheet({ title, message, actions = [], input = null, extra = null }) {
  return new Promise(resolve => {
    const root = $('#sheet');
    root.innerHTML = '';
    const panel = h('div', { class: 'sheet-panel' });
    let field = null;
    const close = value => {
      root.classList.remove('open');
      setTimeout(() => { root.hidden = true; root.innerHTML = ''; }, 200);
      resolve(value);
    };
    if (title) panel.append(h('div', { class: 'sheet-title', text: title }));
    if (message) panel.append(h('div', { class: 'sheet-msg', text: message }));
    if (extra) panel.append(extra);
    if (input) {
      field = h('input', { class: 'field', value: input.value || '', placeholder: input.placeholder || '', enterkeyhint: 'done' });
      field.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); close(field.value); } });
      panel.append(field);
    }
    for (const a of actions) {
      const cls = `sheet-btn${a.danger ? ' danger' : ''}${a.primary ? ' primary' : ''}`;
      panel.append(h('button', { class: cls, onclick: () => close(input ? field.value : a.id) },
        a.icon ? icon(a.icon) : null, a.label));
    }
    panel.append(h('button', { class: 'sheet-btn cancel', onclick: () => close(null) }, 'Cancelar'));
    root.append(h('div', { class: 'sheet-backdrop', onclick: () => close(null) }), panel);
    root.hidden = false;
    requestAnimationFrame(() => root.classList.add('open'));
    if (field) setTimeout(() => { field.focus(); field.select(); }, 80);
  });
}

const confirmSheet = (title, message, label, danger = true) =>
  sheet({ title, message, actions: [{ id: 'ok', label, danger, primary: !danger }] }).then(v => v === 'ok');

const promptSheet = (title, value = '', placeholder = '', okLabel = 'Salvar') =>
  sheet({ title, input: { value, placeholder }, actions: [{ id: 'ok', label: okLabel, primary: true }] });

function openPage(title, { center = false, onClose } = {}) {
  const body = h('div', { class: `page-body${center ? ' center' : ''}` });
  const page = h('div', { class: 'page' },
    h('div', { class: 'page-head' },
      h('h2', { text: title }),
      h('button', { class: 'icon-btn', 'aria-label': 'Fechar', onclick: () => close() }, icon('x'))),
    body);
  const close = () => { page.remove(); onClose?.(); };
  document.body.append(page);
  return { body, close, page };
}

// --- login e inicialização -------------------------------------------------

let loggedIn = false;
let info = null;

function showLogin(errorMsg) {
  loggedIn = false;
  NATIVE?.setLowLatency?.(false);
  Conn.close();
  Screen.syncVideo();
  $('#app').hidden = true;
  $('#login').hidden = false;
  $('#login-error').hidden = !errorMsg;
  $('#login-error').textContent = errorMsg || '';
  $('#login-native-settings').hidden = !NATIVE;
  setTimeout(() => $('#login-pass').focus(), 100);
}

$('#login-form').addEventListener('submit', async e => {
  e.preventDefault();
  const btn = $('#login-form button[type=submit]');
  btn.disabled = true;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 15000);
  try {
    const headers = { 'Content-Type': 'application/json' };
    if (NATIVE) headers['X-PControl-App'] = '1';
    let res;
    try {
      res = await fetch('/api/login', {
        method: 'POST', headers, credentials: 'same-origin', signal: ctrl.signal,
        body: JSON.stringify({ password: $('#login-pass').value }),
      });
    } catch {
      throw new Error(ctrl.signal.aborted ? 'O PC demorou para responder.' : 'Sem conexão com o PC.');
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || 'Não deu para entrar.');
    if (NATIVE && data.token) NATIVE.saveToken(data.token);
    $('#login-pass').value = '';
    await start();
  } catch (err) {
    $('#login-error').hidden = false;
    $('#login-error').textContent = err.message;
  } finally {
    clearTimeout(timer);
    btn.disabled = false;
  }
});

$('#login-native-settings').addEventListener('click', () => NATIVE?.openSettings());
$('#native-settings').addEventListener('click', () => NATIVE?.openSettings());

async function start() {
  try {
    info = await api('/api/info');
  } catch (err) {
    if (!loggedIn && $('#login').hidden) showLogin();
    return;
  }
  loggedIn = true;
  $('#login').hidden = true;
  $('#app').hidden = false;
  $('#native-settings').hidden = !NATIVE;
  $('#host-name').textContent = info.host;
  document.title = `PControl · ${info.host}`;
  $('#conn-via').textContent = { lan: 'Wi-Fi', tailscale: 'Tailscale', local: 'Neste PC' }[info.via] || '';
  NATIVE?.connected?.(JSON.stringify({ lan: info.lan, tailscale: info.tailscale, host: info.host }));
  Conn.connect();
  showTab(store.get('tab', 'screen'));
}

// --- conexão em tempo real (WebSocket) -------------------------------------

const Conn = {
  ws: null,
  open: false,
  retry: 0,
  timer: 0,
  startedAt: 0,
  lastMsg: 0,
  connect() {
    if (this.ws || !loggedIn) return;
    clearTimeout(this.timer);
    const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
    ws.binaryType = 'blob';
    this.ws = ws;
    this.startedAt = performance.now();
    ws.onopen = () => {
      this.open = true;
      this.retry = 0;
      this.lastMsg = performance.now();
      $('#conn-dot').className = 'dot online';
    };
    ws.onmessage = e => {
      this.lastMsg = performance.now();
      if (typeof e.data === 'string') Screen.onMessage(JSON.parse(e.data));
      else Screen.onFrame(e.data);
    };
    ws.onclose = () => this.lost(ws);
  },
  lost(ws) {
    if (this.ws !== ws) return;
    ws.onopen = ws.onmessage = ws.onclose = null;
    this.ws = null;
    this.open = false;
    $('#conn-dot').className = 'dot offline';
    Screen.onClose();
    if (!loggedIn) return;
    const delay = Math.min(800 * 2 ** this.retry, 8000);
    this.retry++;
    this.timer = setTimeout(() => this.check(), delay);
  },
  // O PC manda sinal de vida a cada 2 s. Quando o celular troca de rede, a conexão antiga pode
  // ficar "aberta" por muito tempo sem passar nada: aqui ela é derrubada e refeita.
  watchdog() {
    const ws = this.ws;
    if (!ws || document.hidden) return;
    const now = performance.now();
    const dead = this.open ? now - this.lastMsg > 7000 : now - this.startedAt > 8000;
    if (dead) this.drop();
  },
  drop() {
    const ws = this.ws;
    if (!ws) return;
    try { ws.close(); } catch { /* já fechada */ }
    this.lost(ws);
  },
  // O app avisa quando o celular troca de rede: a conexão velha morreu junto, refaz já.
  networkChanged() {
    if (!loggedIn) return;
    this.drop();
    clearTimeout(this.timer);
    this.retry = 0;
    this.check();
  },
  fails: 0,
  async check() {
    try {
      await api('/api/info', { timeout: 6000 });
      this.fails = 0;
      this.connect();
    } catch {
      // No app, se o caminho atual caiu (saiu do Wi-Fi, por exemplo), ele tenta o outro.
      if (++this.fails >= 2) NATIVE?.reconnect?.();
      if (loggedIn) this.timer = setTimeout(() => this.check(), 3000);
    }
  },
  send(msg) {
    if (this.open) this.ws.send(JSON.stringify(msg));
  },
  close() {
    clearTimeout(this.timer);
    if (this.ws) {
      this.ws.onclose = null;
      this.ws.close();
      this.ws = null;
      this.open = false;
    }
  },
};

setInterval(() => Conn.watchdog(), 2000);

document.addEventListener('visibilitychange', () => {
  if (document.hidden || !loggedIn) return;
  // Mensagens que chegaram com o app em segundo plano ainda podem estar na fila: dá um tempo ao vigia.
  Conn.lastMsg = Conn.startedAt = performance.now();
  if (!Conn.ws) { Conn.retry = 0; Conn.check(); }
  Screen.requestFrame();
});

// --- abas ------------------------------------------------------------------

let currentTab = null;
function showTab(name) {
  if (!Tabs[name]) name = 'screen';
  if (currentTab && currentTab !== name) Tabs[currentTab].hide?.();
  currentTab = name;
  for (const tab of $$('.tab')) tab.hidden = tab.dataset.tab !== name;
  for (const btn of $$('.tabbar button')) btn.classList.toggle('active', btn.dataset.tab === name);
  store.set('tab', name);
  Tabs[name].show?.();
}
for (const btn of $$('.tabbar button')) btn.addEventListener('click', () => showTab(btn.dataset.tab));

// --- Tela --------------------------------------------------------------------

const QUALITY = {
  baixa: { label: 'Econômica', scale: 0.4, quality: 40 },
  media: { label: 'Normal', scale: 0.6, quality: 55 },
  alta: { label: 'Alta', scale: 0.8, quality: 68 },
  max: { label: 'Máxima', scale: 1, quality: 80 },
};
// Vídeo: "Internet boa" deixa o PC subir até 50 Mbps e acompanhar a rede; "ruim" segura em 6 Mbps,
// 720p e 60 quadros (o PC decide os detalhes pelo cfg.net).
const VIDEO_NET = { good: 50e6, bad: 6e6 };
// Quadros por segundo que o celular dá conta de mostrar (o app diz o máximo).
const VIDEO_FPS = (() => {
  let max = 60;
  if (NATIVE_VIDEO) {
    try { max = Number(JSON.parse(NATIVE.videoInfo?.() || '{}').maxFps) || 60; } catch { /* sem info: 60 */ }
  }
  const list = [30, 60, 90, 120].filter(v => v <= max);
  return list.length ? list : [30];
})();
const ZOOMS = [1, 1.5, 2, 3, 4];

const Screen = (() => {
  const viewport = $('#viewport');
  const canvas = $('#screen-img');
  const ctx = canvas.getContext('2d', { alpha: false });
  const cursorEl = $('#cursor');
  const statusEl = $('#screen-status');
  const hintEl = $('#gesture-hint');
  const holeEl = $('#video-hole');
  const fpsEl = $('#fps');
  const settings = Object.assign({ quality: 'media', fps: 15, sens: 2, mode: 'touchpad', monitor: 0, fit: 'ajustar', floatBtns: false }, store.get('screen', {}));
  if (!['ajustar', 'preencher', 'esticar'].includes(settings.fit)) settings.fit = 'ajustar';
  // Vídeo rápido. fps 0 = o máximo que o celular aguenta.
  const video = Object.assign({ mode: 'fast', net: 'good', audio: true, fps: 0 }, store.get('video', {}));
  // Versão 3: a lista de qualidades virou "Internet boa/ruim". Só "Econômica" vira "ruim"
  // (a antiga "Alta" era o padrão gravado sem escolha; as outras eram tetos altos).
  if (!(video.v >= 3)) {
    video.net = video.quality === 'baixa' ? 'bad' : 'good';
    delete video.quality;
    video.v = 3;
    if (store.get('video', null)) store.set('video', video);
  }
  if (!(video.net in VIDEO_NET)) video.net = 'good';
  video.audio = video.audio !== false;
  const UNAVAILABLE = 'O PC está na tela de bloqueio ou num aviso do Windows. Não dá para ver a tela agora.';

  let monitors = [];
  let natural = { w: 16, h: 9 };
  let base = { w: 0, h: 0 };
  let cursor = { x: 0.5, y: 0.5 };
  let cursorHidden = false;
  let zoomIdx = 0;
  let tx = 0, ty = 0;
  let freezePan = false;
  let active = false;
  // Quadros pedidos e ainda não recebidos. Pedir vários de uma vez deixa o PC capturar o próximo
  // enquanto o anterior viaja: a ida e volta da rede (Tailscale, 4G) deixa de limitar o FPS.
  const WINDOW = 3;
  let outstanding = 0;
  let recvSeq = 0, drawSeq = 0;
  // Movimentos já mandados que o PC ainda não confirmou: o cursor anda na hora, sem esperar a rede.
  let pending = [];
  let moveSeq = 0;
  let frames = 0, bytes = 0, lastFps = 0;
  let holding = false;
  // Vídeo ligado: o app mostra o vídeo atrás da página e a área da tela fica transparente.
  let videoOn = false;
  let videoFailed = false;  // o vídeo não funcionou nesta sessão: fica nas imagens
  let videoReason = '';
  let videoState = '';
  let videoMonitor = -1, videoCfg = '';
  let videoStatsAt = 0;
  let videoSize = '';  // tamanho do vídeo que chega (o PC pode baixar a resolução)
  let rectRaf = 0, lastRect = '', layoutSize = '';
  let refreshSheet = null;

  const save = () => store.set('screen', settings);
  const zoom = () => ZOOMS[zoomIdx];

  function sendConfig() {
    const q = QUALITY[settings.quality] || QUALITY.media;
    Conn.send({ t: 'cfg', monitor: settings.monitor, scale: q.scale, quality: q.quality, fps: settings.fps, net: video.net, audio: video.audio });
  }

  // --- vídeo rápido (app Android) ---

  const videoWanted = () => NATIVE_VIDEO && video.mode !== 'compat' && !videoFailed;
  const videoFps = () => (VIDEO_FPS.includes(video.fps) ? video.fps : VIDEO_FPS[VIDEO_FPS.length - 1]);
  const videoBitrate = () => VIDEO_NET[video.net] || VIDEO_NET.good;
  // O que o app repassa ao PC no cfg do vídeo (net e audio são do PC; o app só leva).
  const videoParams = () => ({ fps: videoFps(), bitrate: videoBitrate(), net: video.net, audio: video.audio });
  const saveVideo = () => store.set('video', video);

  // Um erro do lado do app não pode travar a página.
  function callNative(name, ...args) {
    try {
      NATIVE[name](...args);
      return true;
    } catch {
      return false;
    }
  }

  // Liga ou desliga o vídeo conforme a aba, o login e a escolha nas configurações.
  function syncVideo() {
    const want = active && loggedIn && videoWanted();
    if (want === videoOn) return;
    videoOn = want;
    document.documentElement.classList.toggle('native-video', want);
    fpsEl.textContent = '';
    fpsEl.title = '';
    videoStatsAt = 0;
    videoSize = '';
    if (want) {
      videoState = 'connecting';
      lastRect = '';
      sendRect();  // o app já põe o vídeo no lugar certo antes do primeiro quadro
      if (!startVideo()) return;
      if (Conn.open) renderVideoStatus();
    } else {
      if (rectRaf) cancelAnimationFrame(rectRaf);
      rectRaf = 0;
      callNative('videoStop');
      frames = 0; bytes = 0; lastFps = performance.now();
      setStatus(!loggedIn ? '' : Conn.open ? 'Carregando a tela…' : 'Reconectando…');
      // A última imagem ficou parada durante o vídeo: o PC manda a tela atual, mesmo sem mudança.
      sendConfig();
      requestFrame();
    }
  }

  function startVideo() {
    videoMonitor = settings.monitor;
    videoCfg = JSON.stringify(videoParams());
    if (callNative('videoStart', JSON.stringify({ monitor: settings.monitor, ...videoParams() }))) return true;
    fallback();
    return false;
  }

  // Outro monitor: o vídeo recomeça nele.
  function restartVideo() {
    if (videoOn && settings.monitor !== videoMonitor) startVideo();
  }

  // Mudou a qualidade ou os quadros por segundo: ajusta sem recomeçar.
  function configVideo() {
    const cfg = JSON.stringify(videoParams());
    if (!videoOn || cfg === videoCfg) return;
    videoCfg = cfg;
    callNative('videoConfig', cfg);
  }

  // O vídeo não funciona aqui (PC ou celular sem suporte, por exemplo): volta para as imagens.
  function fallback(reason) {
    if (!videoWanted()) return;
    videoFailed = true;
    videoReason = typeof reason === 'string' ? reason.trim().replace(/[.\s]+$/, '').slice(0, 120) : '';
    syncVideo();
    toast('Vídeo rápido indisponível: usando o modo de imagens.');
    refreshSheet?.();
  }

  function renderVideoStatus() {
    if (!videoOn || !Conn.open) return;  // sem conexão, vale o "Reconectando…"
    setStatus(videoState === 'connecting' ? 'Conectando o vídeo…' : videoState === 'unavailable' ? UNAVAILABLE : '');
  }

  // Diz ao app onde a imagem está (px da página); ele põe o vídeo exatamente atrás dela.
  function sendRect() {
    if (rectRaf) cancelAnimationFrame(rectRaf);
    rectRaf = 0;
    if (!videoOn) return;
    // A área mudou de tamanho e a imagem ainda não foi recentralizada: arruma antes de avisar.
    if (`${viewport.clientWidth}x${viewport.clientHeight}` !== layoutSize) {
      layout();
      return;
    }
    const r = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const key = `${r.left} ${r.top} ${r.width} ${r.height} ${dpr}`;
    if (key === lastRect) return;
    lastRect = key;
    callNative('videoRect', r.left, r.top, r.width, r.height, dpr);
  }
  // No máximo uma vez por quadro de tela.
  const reportRect = () => { if (videoOn && !rectRaf) rectRaf = requestAnimationFrame(sendRect); };

  // Som: o app mede o atraso até sair no alto-falante (ms) e a reserva (buf); o PC manda kbps e perdas.
  function audioStats(a) {
    if (!a || typeof a !== 'object') return '';
    const v = k => (Number.isFinite(+a[k]) && +a[k] >= 0 ? Math.round(+a[k]) : null);
    const ms = v('ms'), buf = v('buf'), kbps = v('kbps'), drop = v('drop');
    const parts = [];
    if (ms != null) parts.push(`${ms} ms`);
    if (buf != null) parts.push(`reserva ${buf} ms`);
    if (ms == null && kbps) parts.push(`${kbps} kbps`);
    if (drop) parts.push(`${drop} perdidos`);
    return parts.length ? `som ${parts.join(', ')}` : '';
  }

  function showVideoStats(s) {
    if (typeof s.fps !== 'number' || !Number.isFinite(s.fps)) return;
    const n = k => (Number.isFinite(+s[k]) ? Math.max(0, +s[k]) : 0);
    const ms = v => `${v.toFixed(1).replace('.', ',')} ms`;
    // O PC manda kbps e bw em kbps; target em bits por segundo.
    const mbps = (k, div = 1e3) => `${(n(k) / div).toFixed(1).replace('.', ',')} Mbps`;
    const net = n('rtt') / 2;
    fpsEl.textContent = `${Math.round(n('fps'))} fps · ≈${Math.round(n('cap') + n('enc') + net + n('dec'))} ms`;
    fpsEl.title = [
      `captura ${ms(n('cap'))} · codificação ${ms(n('enc'))} · rede ${ms(net)} · decodificação ${ms(n('dec'))}`,
      videoSize,
      n('target') ? `alvo ${mbps('target', 1e6)}` : n('kbps') ? mbps('kbps') : '',
      n('bw') ? `banda ${mbps('bw')}` : '',
      audioStats(s.aud),
    ].filter(Boolean).join(' · ');
    videoStatsAt = performance.now();
  }

  // Chamado pelo app Android com notícias do vídeo.
  window.pcontrolVideo = msg => {
    if (!msg || typeof msg !== 'object') return;
    if (msg.t === 'fallback') {
      fallback(msg.msg);
      return;
    }
    if (msg.t === 'rumble') {
      // Pelo vídeo só chega a vibração do controle físico (o app vibra o controle): o celular para.
      padSource = 'fisico';
      rumble(0, 0);
      return;
    }
    if (!videoOn) return;  // aviso atrasado de um vídeo que já foi desligado
    if (msg.t === 'state') {
      if (!['connecting', 'playing', 'unavailable', 'stopped'].includes(msg.state)) return;
      videoState = msg.state;
      renderVideoStatus();
    } else if (msg.t === 'size') {
      const w = Math.round(+msg.w), hgt = Math.round(+msg.h);
      if (!(w > 0 && hgt > 0 && w <= 16384 && hgt <= 16384)) return;
      natural = { w, h: hgt };
      videoSize = `${w}×${hgt}`;
      layout();
    } else if (msg.t === 'stats') {
      showVideoStats(msg);
    }
  };

  // No celular não há "passar o mouse": um toque nos números mostra o detalhe do atraso.
  fpsEl.addEventListener('click', () => { if (videoOn && fpsEl.title) toast(fpsEl.title); });

  window.addEventListener('resize', reportRect);
  window.addEventListener('orientationchange', reportRect);

  // Altura da área sem o teclado aberto: com ele aberto a imagem não encolhe (só desliza).
  let fullArea = { w: 0, h: 0 };
  const keyboardOpen = () => !$('#kbd-panel').hidden || document.activeElement?.id === 'kbd-input';

  // Ajustar: imagem inteira com faixas pretas. Preencher: cobre a área e corta as bordas (a vista
  // segue o cursor). Esticar: ocupa tudo, deformando. Os toques usam o retângulo real da imagem,
  // então o mouse cai sempre no ponto certo nos três modos.
  function layout() {
    const vw = viewport.clientWidth, vh = viewport.clientHeight;
    if (!vw || !vh) return;
    layoutSize = `${vw}x${vh}`;
    let fh = vh;
    if (!keyboardOpen()) fullArea = { w: vw, h: vh };
    else if (fullArea.w === vw && fullArea.h > vh) fh = fullArea.h;
    const ratio = natural.w / natural.h;
    let bw = vw, bh = vw / ratio;
    if (settings.fit === 'esticar') bh = fh;
    else if (settings.fit === 'preencher' ? bh < fh : bh > fh) { bh = fh; bw = fh * ratio; }
    const changed = Math.abs(bw - base.w) > 0.5 || Math.abs(bh - base.h) > 0.5;
    base = { w: bw, h: bh };
    canvas.style.width = holeEl.style.width = `${bw}px`;
    canvas.style.height = holeEl.style.height = `${bh}px`;
    // Imagem maior que a área (Preencher, teclado aberto): começa com o cursor no meio.
    if (changed && zoom() === 1) {
      tx = vw / 2 - cursor.x * bw;
      ty = vh / 2 - cursor.y * bh;
    }
    place(true);
    sendRect();
  }

  // Posiciona a imagem; com zoom, a vista acompanha o cursor quando ele chega perto da borda.
  function place(follow) {
    const vw = viewport.clientWidth, vh = viewport.clientHeight;
    const z = zoom();
    const sw = base.w * z, sh = base.h * z;
    if (follow && !freezePan && (sw > vw + 1 || sh > vh + 1)) {
      const cx = tx + cursor.x * sw, cy = ty + cursor.y * sh;
      const mx = vw * 0.22, my = vh * 0.22;
      if (cx < mx) tx += mx - cx; else if (cx > vw - mx) tx -= cx - (vw - mx);
      if (cy < my) ty += my - cy; else if (cy > vh - my) ty -= cy - (vh - my);
    }
    tx = sw <= vw ? (vw - sw) / 2 : clamp(tx, vw - sw, 0);
    ty = sh <= vh ? (vh - sh) / 2 : clamp(ty, vh - sh, 0);
    canvas.style.transform = holeEl.style.transform = `translate(${tx}px, ${ty}px) scale(${z})`;
    const visible = !cursorHidden && cursor.x >= 0 && cursor.x <= 1 && cursor.y >= 0 && cursor.y <= 1;
    cursorEl.style.display = visible ? '' : 'none';
    cursorEl.style.transform = `translate(${tx + cursor.x * sw}px, ${ty + cursor.y * sh}px)`;
    reportRect();
  }

  function setZoom(idx) {
    zoomIdx = clamp(idx, 0, ZOOMS.length - 1);
    const z = zoom();
    const vw = viewport.clientWidth, vh = viewport.clientHeight;
    tx = vw / 2 - cursor.x * base.w * z;
    ty = vh / 2 - cursor.y * base.h * z;
    $('#zoom-label').textContent = `${z}x`.replace('.', ',');
    place(false);
  }

  function setStatus(text) {
    statusEl.textContent = text || '';
    statusEl.hidden = !text;
  }

  function requestFrame() {
    if (!active || videoOn || document.hidden || !Conn.open) return;
    const n = WINDOW - outstanding;
    if (n <= 0) return;
    outstanding += n;
    Conn.send({ t: 'frame', n });
  }

  setInterval(() => {
    if (!active) return;
    if (videoOn) {
      // Sem números novos do vídeo: não deixa valores velhos na tela.
      if (videoStatsAt && performance.now() - videoStatsAt > 3000) {
        fpsEl.textContent = '';
        fpsEl.title = '';
        videoStatsAt = 0;
      }
      reportRect();  // garantia extra: confere a posição do vídeo de vez em quando
      return;
    }
    const now = performance.now();
    const secs = (now - lastFps) / 1000 || 1;
    fpsEl.textContent = frames ? `${Math.round(frames / secs)} fps` : '';
    fpsEl.title = frames ? `${fmtBytes(bytes / frames)} por quadro` : '';
    frames = 0; bytes = 0; lastFps = now;
  }, 1000);

  // createImageBitmap decodifica o JPEG fora da thread principal (os toques não engasgam).
  const decode = typeof createImageBitmap === 'function'
    ? blob => createImageBitmap(blob)
    : blob => new Promise((resolve, reject) => {
      const im = new Image();
      const url = URL.createObjectURL(blob);
      im.onload = () => { URL.revokeObjectURL(url); resolve(im); };
      im.onerror = () => { URL.revokeObjectURL(url); reject(new Error('quadro inválido')); };
      im.src = url;
    });

  function onFrame(blob) {
    outstanding = Math.max(0, outstanding - 1);
    if (videoOn) return;  // sobra do modo de imagens: o vídeo já está na tela
    const seq = ++recvSeq;
    frames++;
    bytes += blob.size;
    decode(blob).then(bmp => {
      // Com vários quadros a caminho, um mais velho pode terminar de decodificar depois.
      if (seq > drawSeq) {
        drawSeq = seq;
        if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
          canvas.width = bmp.width;
          canvas.height = bmp.height;
        }
        ctx.drawImage(bmp, 0, 0);
        if (!videoOn) setStatus('');
      }
      bmp.close?.();
    }, () => { /* quadro ruim: só pede o próximo */ }).finally(requestFrame);
  }

  function setMonitors(list) {
    monitors = list || [];
    settings.monitor = clamp(settings.monitor, 0, Math.max(monitors.length - 1, 0));
    const mon = monitors[settings.monitor];
    if (mon) natural = { w: mon.width, h: mon.height };
    layout();
    restartVideo();
  }

  // Aplica um movimento no cursor desenhado aqui antes de o PC confirmar.
  function predict(p) {
    pending.push(p);
    if (pending.length > 60) pending.shift();
    cursor = p.abs ? { x: p.x, y: p.y } : { x: cursor.x + p.x, y: cursor.y + p.y };
    place(true);
  }

  function onMessage(msg) {
    if (msg.t === 'hello') {
      outstanding = 0;
      pending = [];
      setMonitors(msg.monitors);
      sendConfig();
      if (padOn || physPad) Conn.send({ t: 'pad-on', on: true });
      if (videoOn) renderVideoStatus();
      else if (!drawSeq) setStatus('Carregando a tela…');
      requestFrame();
    } else if (msg.t === 'monitors') {
      setMonitors(msg.monitors);
    } else if (msg.t === 'cursor') {
      // Posição do PC + os movimentos que ele ainda não tinha recebido quando mandou.
      if (msg.s == null) pending = [];
      else while (pending.length && pending[0].s <= msg.s) pending.shift();
      cursor = { x: msg.x, y: msg.y };
      for (const p of pending) cursor = p.abs ? { x: p.x, y: p.y } : { x: cursor.x + p.x, y: cursor.y + p.y };
      if ('v' in msg) cursorHidden = msg.v === 0;  // jogo que esconde o mouse: aqui também some
      place(true);
    } else if (msg.t === 'rumble') {
      rumble(msg.l, msg.r);
    } else if (msg.t === 'pad') {
      if (!msg.ok) {
        toast(msg.msg, 'err');
        setPad(false, false);
      } else if (msg.on) {
        toast('Controle de Xbox conectado no PC.');
      }
    } else if (msg.t === 'status' && msg.msg === 'unavailable') {
      if (!videoOn) setStatus(UNAVAILABLE);  // no vídeo, o aviso vem pelo app
    }
  }

  function onClose() {
    outstanding = 0;
    pending = [];
    rumble(0, 0);
    releaseKeys(false);  // o PC já soltou ao fechar a conexão
    setStatus(loggedIn ? 'Reconectando…' : '');
  }

  // --- gestos ---

  const pointers = new Map();
  let g = null;
  let lastTap = 0;
  let moveAcc = { x: 0, y: 0 }, moveTo = null, scrollAcc = { x: 0, y: 0 }, raf = 0;

  function flush() {
    raf = 0;
    const mx = Math.trunc(moveAcc.x), my = Math.trunc(moveAcc.y);
    if (mx || my) {
      const s = ++moveSeq;
      Conn.send({ t: 'move', dx: mx, dy: my, s });
      if (Conn.open) predict({ s, x: mx / natural.w, y: my / natural.h });
      moveAcc.x -= mx; moveAcc.y -= my;
    }
    if (moveTo) {
      const s = ++moveSeq;
      Conn.send({ t: 'moveto', x: moveTo.x, y: moveTo.y, s });
      if (Conn.open) predict({ s, abs: true, x: moveTo.x, y: moveTo.y });
      moveTo = null;
    }
    const sy = Math.trunc(scrollAcc.y * 4), sx = Math.trunc(-scrollAcc.x * 4);
    if (sy || sx) {
      Conn.send({ t: 'scroll', dy: sy, dx: sx });
      scrollAcc.y -= sy / 4; scrollAcc.x += sx / 4;
    }
  }
  const schedule = () => { if (!raf) raf = requestAnimationFrame(flush); };
  function button(b, a) {
    if (raf) { cancelAnimationFrame(raf); flush(); }
    Conn.send({ t: 'btn', b, a });
  }

  function toScreen(x, y) {
    const r = canvas.getBoundingClientRect();
    if (!r.width) return { x: 0.5, y: 0.5 };
    return { x: clamp((x - r.left) / r.width, 0, 1), y: clamp((y - r.top) / r.height, 0, 1) };
  }

  function hint(text) {
    hintEl.textContent = text;
    hintEl.hidden = false;
    clearTimeout(hint.t);
    hint.t = setTimeout(() => { hintEl.hidden = true; }, 900);
  }

  viewport.addEventListener('contextmenu', e => e.preventDefault());

  viewport.addEventListener('pointerdown', e => {
    e.preventDefault();
    if (padOn) return;
    if (e.pointerType === 'mouse' && e.button === 2) {
      Conn.send({ t: 'moveto', ...toScreen(e.clientX, e.clientY) });
      button('right', 'click');
      return;
    }
    try { viewport.setPointerCapture(e.pointerId); } catch { /* ok */ }
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY, t: performance.now() });
    const now = performance.now();
    if (pointers.size === 1) {
      g = { start: now, sx: e.clientX, sy: e.clientY, max: 1, moved: false, dragging: false, consumed: false, scrolled: 0, longTimer: 0 };
      if (settings.mode === 'touchpad') {
        g.tapDrag = now - lastTap < 320;
      } else {
        freezePan = true;
        g.longTimer = setTimeout(() => {
          if (g && !g.moved && pointers.size === 1) {
            g.consumed = true;
            Conn.send({ t: 'moveto', ...toScreen(g.sx, g.sy) });
            button('right', 'click');
            vibrate(25);
            hint('Clique direito');
          }
        }, 550);
      }
    } else if (g) {
      g.max = Math.max(g.max, pointers.size);
      clearTimeout(g.longTimer);
      if (g.dragging) { button('left', 'up'); g.dragging = false; }
    }
  });

  viewport.addEventListener('pointermove', e => {
    const p = pointers.get(e.pointerId);
    if (!p || !g) return;
    const now = performance.now();
    const dx = e.clientX - p.x, dy = e.clientY - p.y;
    const dt = Math.max(1, now - p.t);
    p.x = e.clientX; p.y = e.clientY; p.t = now;

    if (pointers.size === 1 && g.max === 1) {
      if (!g.moved && Math.hypot(e.clientX - g.sx, e.clientY - g.sy) > 7) {
        g.moved = true;
        clearTimeout(g.longTimer);
      }
      if (!g.moved) return;
      if (settings.mode === 'touchpad') {
        if (g.tapDrag && !g.dragging) { g.dragging = true; button('left', 'down'); hint('Arrastando'); }
        const speed = Math.hypot(dx, dy) / dt;
        const gain = settings.sens * (1 + Math.min(speed, 2.5) * 1.1);
        moveAcc.x += dx * gain;
        moveAcc.y += dy * gain;
      } else {
        if (g.consumed) return;
        if (!g.dragging) {
          g.dragging = true;
          Conn.send({ t: 'moveto', ...toScreen(g.sx, g.sy) });
          button('left', 'down');
        }
        moveTo = toScreen(e.clientX, e.clientY);
      }
      schedule();
    } else if (pointers.size >= 2) {
      const n = pointers.size;
      scrollAcc.x += dx / n;
      scrollAcc.y += dy / n;
      g.scrolled += Math.hypot(dx, dy) / n;
      schedule();
    }
  });

  function endPointer(e) {
    if (!pointers.delete(e.pointerId) || pointers.size > 0 || !g) return;
    clearTimeout(g.longTimer);
    const dur = performance.now() - g.start;
    if (g.max === 1) {
      if (g.dragging) {
        button('left', 'up');
        lastTap = 0;
      } else if (!g.moved && !g.consumed && e.type === 'pointerup') {
        if (settings.mode === 'touchpad') {
          if (dur < 320) { button('left', 'click'); lastTap = performance.now(); }
        } else {
          Conn.send({ t: 'moveto', ...toScreen(g.sx, g.sy) });
          button('left', 'click');
        }
      }
    } else if (g.scrolled < 12 && dur < 400) {
      button(g.max === 2 ? 'right' : 'middle', 'click');
      hint(g.max === 2 ? 'Clique direito' : 'Clique do meio');
    }
    g = null;
    freezePan = false;
    place(true);
  }
  viewport.addEventListener('pointerup', endPointer);
  viewport.addEventListener('pointercancel', endPointer);

  viewport.addEventListener('wheel', e => {
    e.preventDefault();
    const factor = e.deltaMode === 1 ? 40 : 1;
    Conn.send({ t: 'scroll', dy: Math.round(-e.deltaY * factor * 1.2), dx: Math.round(e.deltaX * factor * 1.2) });
  }, { passive: false });

  new ResizeObserver(() => layout()).observe(viewport);

  // --- barra de cima ---

  function renderMode() {
    const tp = settings.mode === 'touchpad';
    const btn = $('#mode-btn');
    btn.replaceChildren(icon(tp ? 'touchpad' : 'hand'), h('span', { text: tp ? 'Touchpad' : 'Toque direto' }));
  }
  renderMode();

  $('#mode-btn').addEventListener('click', () => {
    settings.mode = settings.mode === 'touchpad' ? 'direct' : 'touchpad';
    save();
    renderMode();
    toast(settings.mode === 'touchpad'
      ? 'Touchpad: arraste para mover, toque para clicar, 2 dedos rolam.'
      : 'Toque direto: toque onde quer clicar. Segure para clique direito.');
  });
  $('#zoom-in').addEventListener('click', () => setZoom(zoomIdx + 1));
  $('#zoom-out').addEventListener('click', () => setZoom(zoomIdx - 1));

  $('#screen-settings').addEventListener('click', () => {
    const extra = h('div');
    const group = (label, options, current, onPick, cls = '') => {
      const row = h('div', { class: `sheet-options ${cls}`.trim() });
      for (const [value, text] of options) {
        const b = h('button', { class: value === current ? 'on' : '', text });
        b.addEventListener('click', () => {
          for (const x of row.children) x.classList.remove('on');
          b.classList.add('on');
          onPick(value);
        });
        row.append(b);
      }
      extra.append(h('div', { class: 'sheet-label', text: label }), row);
    };
    // Monta de novo quando o modo muda (vídeo e imagens têm opções diferentes).
    const fill = () => {
      extra.replaceChildren();
      group('Internet', [['good', 'Boa'], ['bad', 'Ruim']], video.net, v => {
        video.net = v;
        saveVideo();
        // No modo de imagens o PC não se adapta sozinho: a escolha já acerta qualidade e quadros.
        if (!videoWanted()) {
          settings.quality = v === 'bad' ? 'baixa' : 'media';
          settings.fps = v === 'bad' ? 10 : 15;
          save();
        }
        configVideo();
        sendConfig();
        if (!videoWanted()) fill();
      }, 'big');
      if (NATIVE_VIDEO) {
        group('Modo da tela', [['fast', 'Rápido (vídeo)'], ['compat', 'Compatível (imagens)']], videoWanted() ? 'fast' : 'compat', v => {
          video.mode = v;
          saveVideo();
          if (v === 'fast') videoFailed = false;  // tentar de novo
          syncVideo();
          fill();
        });
        if (videoFailed && video.mode !== 'compat') {
          extra.append(h('p', { class: 'sheet-msg', text: `O vídeo rápido não funcionou agora${videoReason ? ` (${videoReason})` : ''}. Toque em "Rápido (vídeo)" para tentar de novo.` }));
        }
      }
      if (videoWanted()) {
        group('Som no celular', [[true, 'Ligado'], [false, 'Desligado']], video.audio, v => { video.audio = v; saveVideo(); configVideo(); sendConfig(); });
        group('Quadros por segundo', VIDEO_FPS.map(v => [v, String(v)]), videoFps(), v => { video.fps = v; saveVideo(); configVideo(); });
      } else {
        group('Qualidade da imagem', Object.entries(QUALITY).map(([k, v]) => [k, v.label]), settings.quality, v => { settings.quality = v; save(); sendConfig(); });
        group('Quadros por segundo', [[5, '5'], [10, '10'], [15, '15'], [24, '24'], [30, '30']], settings.fps, v => { settings.fps = v; save(); sendConfig(); });
      }
      group('Ajuste da imagem', [['ajustar', 'Ajustar'], ['preencher', 'Preencher'], ['esticar', 'Esticar']], settings.fit, v => { settings.fit = v; save(); layout(); });
      group('Velocidade do touchpad', [[1, 'Lenta'], [2, 'Normal'], [3, 'Rápida'], [4.5, 'Muito rápida']], settings.sens, v => { settings.sens = v; save(); });
      group('Botões do mouse na tela cheia', [[false, 'Não'], [true, 'Sim']], settings.floatBtns, v => { settings.floatBtns = v; save(); syncFloat(); });
      if (keysOn) {
        const field = h('input', { class: 'field', type: 'text', value: keysText, autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false', 'aria-label': 'Teclas de jogo' });
        const apply = () => {
          const list = parseKeys(field.value);
          keysText = list.length ? list.join(' ') : KEYS_DEFAULT;
          field.value = keysText;
          store.set('keys', keysText);
          renderKeys();
        };
        field.addEventListener('change', apply);
        field.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); field.blur(); } });
        const reset = h('button', { class: 'chip', text: 'Padrão', onclick: () => { field.value = KEYS_DEFAULT; apply(); } });
        extra.append(h('div', { class: 'sheet-label', text: 'Teclas de jogo (separe com espaço)' }), h('div', { class: 'keys-edit' }, field, reset),
          h('p', { class: 'sheet-msg', text: 'Ex.: w a s d espaço shift ctrl e q r f esc tab 1 2 3 f1 cima baixo' }));
      }
      if (padOn) {
        group('Tamanho do controle', [['p', 'Pequeno'], ['m', 'Médio'], ['g', 'Grande']], padCfg.size, v => { padCfg.size = v; savePad(); applyPadLook(); });
        group('Botões do controle sobre o jogo', [[35, '35 %'], [60, '60 %'], [85, '85 %']], padCfg.opacity, v => { padCfg.opacity = v; savePad(); applyPadLook(); });
        group('Vibrar com o jogo', [[true, 'Sim'], [false, 'Não']], padCfg.rumble, v => { padCfg.rumble = v; savePad(); if (!v) rumble(0, 0); });
      }
      if (monitors.length > 1) {
        group('Monitor', monitors.map((m, i) => [i, `${i + 1}${m.primary ? ' (principal)' : ''}`]), settings.monitor, v => {
          settings.monitor = v; save();
          if (monitors[v]) natural = { w: monitors[v].width, h: monitors[v].height };
          sendConfig(); layout(); restartVideo();
        });
      }
      extra.append(h('p', { class: 'sheet-msg', text: 'Fora de casa, no 4G ou com a imagem travando, use "Internet: Ruim".' }));
    };
    fill();
    refreshSheet = fill;
    sheet({ title: 'Imagem da tela', extra }).then(() => { if (refreshSheet === fill) refreshSheet = null; });
  });

  function setImmersive(on) {
    document.body.classList.toggle('immersive', on);
    $('#exit-immersive').hidden = !on;
    if (on) closeKeyboard();  // na tela cheia o teclado só abre pelo botão flutuante
    syncFloat();
    if (NATIVE?.setImmersive) NATIVE.setImmersive(on);
    else if (on) document.documentElement.requestFullscreen?.().catch(() => {});
    else if (document.fullscreenElement) document.exitFullscreen?.().catch(() => {});
    reportRect();
  }
  $('#immersive-btn').addEventListener('click', () => setImmersive(true));

  // Botões do mouse flutuantes (só na tela cheia, se ligados nas configurações).
  const floatEl = $('#float-mouse');
  function syncFloat() {
    floatEl.hidden = !(document.body.classList.contains('immersive') && settings.floatBtns && !padOn);
  }
  floatEl.addEventListener('pointerdown', e => { e.stopPropagation(); });
  for (const b of $$('[data-fbtn]', floatEl)) {
    b.addEventListener('click', () => { button(b.dataset.fbtn, 'click'); vibrate(); });
  }
  $('#float-kbd').addEventListener('click', () => $('#kbd-toggle').click());
  $('#exit-immersive').addEventListener('click', () => setImmersive(false));
  document.addEventListener('fullscreenchange', () => { if (!document.fullscreenElement && !NATIVE) setImmersive(false); });

  // --- botões do mouse ---

  for (const b of $$('.mouse-bar [data-btn]')) {
    b.addEventListener('click', () => { button(b.dataset.btn, 'click'); vibrate(); });
  }
  $('#hold-btn').addEventListener('click', () => {
    holding = !holding;
    $('#hold-btn').classList.toggle('on', holding);
    button('left', holding ? 'down' : 'up');
    vibrate();
  });

  // --- teclado ---

  const kin = $('#kbd-input');
  const SENTINEL = ' ';
  const mods = new Set();
  let kPrev = SENTINEL;
  let composing = false;

  function clearMods() {
    mods.clear();
    for (const m of $$('.key.mod')) m.classList.remove('on');
  }
  function pressKey(key) {
    Conn.send({ t: 'key', keys: [...mods, key] });
    clearMods();
    vibrate(8);
  }
  function resetInput() { kin.value = SENTINEL; kPrev = SENTINEL; }

  // Letras "de verdade" (um emoji com vários códigos é uma só): um ⌫ no PC apaga uma delas.
  const graphemes = (() => {
    try {
      const seg = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
      return t => Array.from(seg.segment(t), x => x.segment);
    } catch {
      return t => Array.from(t);
    }
  })();
  function sendText(chars) {
    for (let i = 0; i < chars.length; i += 1000) Conn.send({ t: 'text', s: chars.slice(i, i + 1000).join('') });
  }

  // Compara o texto do campo com o que o PC já recebeu e manda só a diferença. Enquanto o teclado
  // (Gboard e outros) está montando uma palavra, nada sai: o corretor troca letras no meio e o PC
  // veria letras e apagões piscando. A palavra sai quando o teclado confirma (espaço, Enter,
  // sugestão escolhida) ou quando o campo perde o foco. Só apagar sai na hora, mesmo montando.
  function syncInput(force = false) {
    const cur = graphemes(kin.value), prev = graphemes(kPrev);
    let i = 0;
    while (i < cur.length && i < prev.length && cur[i] === prev[i]) i++;
    let removed = prev.length - i;
    const added = cur.slice(i);
    // A sentinela não existe no PC: sumir junto com texto (selecionar tudo e apagar ou digitar
    // por cima) não vale um ⌫. Sozinha, apagada com o campo "vazio", ela é o ⌫ de verdade.
    if (i === 0 && prev[0] === SENTINEL && (prev.length > 1 || added.length)) removed--;
    if (composing && !force && added.length) return;
    if (removed > 0) Conn.send({ t: 'key', keys: ['backspace'], n: Math.min(removed, 200) });
    if (added.length) {
      if (mods.size && added.length === 1) pressKey(added[0].toLowerCase());
      else sendText(added);
    }
    kPrev = kin.value;
    if (!composing && (cur.length === 0 || cur.length > 40)) resetInput();
  }
  const commitInput = () => syncInput(true);

  resetInput();
  kin.addEventListener('compositionstart', () => { composing = true; });
  kin.addEventListener('compositionend', () => { composing = false; syncInput(); });
  kin.addEventListener('input', e => {
    // Vale o que o próprio evento diz: um teclado que não avisou o começo ou perdeu o
    // compositionend não deixa o campo preso em "montando".
    if (typeof e.isComposing === 'boolean') composing = e.isComposing;
    syncInput();
  });
  kin.addEventListener('blur', () => { composing = false; commitInput(); });
  kin.addEventListener('beforeinput', e => {
    // Alguns teclados mandam o Enter só assim (sem keydown com "Enter").
    if (e.inputType === 'insertLineBreak' || e.inputType === 'insertParagraph') {
      e.preventDefault();
      composing = false;
      commitInput();
      pressKey('enter');
      resetInput();
    }
  });
  kin.addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); composing = false; commitInput(); pressKey('enter'); resetInput(); }
    else if (e.key === 'Tab') { e.preventDefault(); pressKey('tab'); }
    else if (e.key === 'Escape') { e.preventDefault(); pressKey('esc'); }
    else if (!composing && e.key && e.key.startsWith('Arrow')) { e.preventDefault(); pressKey(e.key.slice(5).toLowerCase()); }
  });

  for (const m of $$('.key.mod')) {
    m.addEventListener('click', () => {
      const k = m.dataset.mod;
      if (mods.has(k)) mods.delete(k); else mods.add(k);
      m.classList.toggle('on', mods.has(k));
    });
  }
  for (const k of $$('.key[data-key]')) k.addEventListener('click', () => pressKey(k.dataset.key));
  for (const k of $$('.key[data-combo]')) {
    k.addEventListener('click', () => { Conn.send({ t: 'key', keys: k.dataset.combo.split('+') }); clearMods(); vibrate(8); });
  }
  // Evita que os botões roubem o foco do campo (o teclado do celular fecharia).
  for (const k of $$('.kbd-panel .key')) k.addEventListener('pointerdown', e => e.preventDefault());

  // --- teclas de jogo ---
  // Teclas que ficam apertadas enquanto o dedo segura (W para andar, Shift para correr). Vários
  // dedos ao mesmo tempo; o resto da tela continua sendo o touchpad. Manda {"t":"keystate"}.

  const KEY_NAMED = new Set(['space', 'shift', 'ctrl', 'alt', 'tab', 'esc', 'enter', 'backspace', 'capslock',
    'up', 'down', 'left', 'right', 'insert', 'delete', 'home', 'end', 'pageup', 'pagedown',
    ...Array.from({ length: 12 }, (_, i) => `f${i + 1}`)]);
  const KEY_ALIAS = {
    espaço: 'space', espaco: 'space', barra: 'space', control: 'ctrl', escape: 'esc', return: 'enter',
    del: 'delete', ins: 'insert', caps: 'capslock', cima: 'up', baixo: 'down', esquerda: 'left', direita: 'right',
    '↑': 'up', '↓': 'down', '←': 'left', '→': 'right', '⌫': 'backspace',
  };
  const KEY_LABEL = {
    space: 'Espaço', shift: 'Shift', ctrl: 'Ctrl', alt: 'Alt', tab: 'Tab', esc: 'Esc', enter: 'Enter',
    backspace: '⌫', capslock: 'Caps', up: '↑', down: '↓', left: '←', right: '→', insert: 'Ins',
    delete: 'Del', home: 'Home', end: 'End', pageup: 'PgUp', pagedown: 'PgDn',
  };
  const KEYS_DEFAULT = 'w a s d space shift ctrl e q r f esc tab';
  const KEYS_MAX = 20;

  // "w a s d espaço shift" -> ['w','a','s','d','space','shift'] (repetidas e desconhecidas saem).
  function parseKeys(text) {
    const out = [];
    for (let word of String(text || '').toLowerCase().split(/\s+/)) {
      word = KEY_ALIAS[word] || word;
      const ok = KEY_NAMED.has(word) || (Array.from(word).length === 1 && /\S/.test(word));
      if (ok && !out.includes(word)) out.push(word);
      if (out.length >= KEYS_MAX) break;
    }
    return out;
  }
  let keysText = String(store.get('keys', KEYS_DEFAULT) || '');
  if (!parseKeys(keysText).length) keysText = KEYS_DEFAULT;
  let keysOn = false;
  const keysEl = $('#game-keys');
  const heldKeys = new Map();  // nome -> botão

  function keyDown(name, el) {
    if (heldKeys.has(name)) return;
    heldKeys.set(name, el);
    el.classList.add('on');
    vibrate(8);
    Conn.send({ t: 'keystate', k: name, down: true });
  }
  function keyUp(name) {
    const el = heldKeys.get(name);
    if (!el) return;
    heldKeys.delete(name);
    el.classList.remove('on');
    el.fingers?.clear();
    Conn.send({ t: 'keystate', k: name, down: false });
  }
  // Solta tudo (esconder, trocar de aba, app em segundo plano, desligar as teclas).
  function releaseKeys(tell = true) {
    for (const [name, el] of [...heldKeys]) {
      if (tell) keyUp(name);
      else { heldKeys.delete(name); el.classList.remove('on'); el.fingers?.clear(); }
    }
  }

  function keyButton(name) {
    const label = KEY_LABEL[name] || name.toUpperCase();
    const el = h('button', { class: `gk${name === 'space' ? ' wide' : ''}`, text: label, 'aria-label': label });
    el.fingers = new Set();
    el.addEventListener('pointerdown', e => {
      e.preventDefault();
      e.stopPropagation();
      try { el.setPointerCapture(e.pointerId); } catch { /* ok */ }
      el.fingers.add(e.pointerId);
      keyDown(name, el);
    });
    const lift = e => {
      e.stopPropagation();
      if (!el.fingers.delete(e.pointerId)) return;
      if (!el.fingers.size) keyUp(name);
    };
    el.addEventListener('pointerup', lift);
    el.addEventListener('pointercancel', lift);
    el.addEventListener('lostpointercapture', lift);
    el.addEventListener('contextmenu', e => e.preventDefault());
    return el;
  }

  function renderKeys() {
    releaseKeys();
    const list = parseKeys(keysText);
    const wasd = ['w', 'a', 's', 'd'].every(k => list.includes(k));
    const left = h('div', { class: 'gk-wasd' });
    const right = h('div', { class: 'gk-rest' });
    if (wasd) {
      for (const k of ['w', 'a', 's', 'd']) left.append(Object.assign(keyButton(k), { style: `grid-area:${k}` }));
    }
    for (const k of list) if (!(wasd && 'wasd'.includes(k))) right.append(keyButton(k));
    keysEl.replaceChildren(...(wasd ? [left] : []), right);
  }

  function setKeys(on) {
    if (on && padOn) setPad(false);
    keysOn = on;
    if (!on) releaseKeys();
    else renderKeys();
    keysEl.hidden = !on;
    $('#keys-btn').classList.toggle('on', on);
  }
  $('#keys-btn').addEventListener('click', () => setKeys(!keysOn));
  keysEl.addEventListener('pointerdown', e => { if (e.target === keysEl) return; e.stopPropagation(); });

  // App em segundo plano ou a janela perdeu o foco: nada pode ficar apertado no PC.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) return;
    releaseKeys();
    padReleaseAll();
  });
  window.addEventListener('blur', () => releaseKeys());

  // --- controle de videogame ---

  let padOn = false;
  let physPad = false;  // controle Bluetooth/USB ligado no celular (o app Android repassa)
  let padSource = '';   // quem mexeu por último: 'tela' (controle na tela) ou 'fisico'
  const padEl = $('#pad');
  const PAD_SIZES = { p: 0.8, m: 1, g: 1.25 };
  const padCfg = Object.assign({ size: 'm', opacity: 60, rumble: true }, store.get('pad', {}));
  if (!Object.keys(PAD_SIZES).includes(padCfg.size)) padCfg.size = 'm';
  if (![35, 60, 85].includes(padCfg.opacity)) padCfg.opacity = 60;
  padCfg.rumble = padCfg.rumble !== false;
  const savePad = () => store.set('pad', padCfg);
  function applyPadLook() {
    padEl.style.setProperty('--pad-scale', PAD_SIZES[padCfg.size]);
    padEl.style.setProperty('--pad-alpha', padCfg.opacity / 100);
  }
  applyPadLook();

  // Envio: botões e gatilhos saem na hora; analógicos no máximo a cada 8 ms (o último valor
  // sempre sai). O que muda junto vai numa mensagem só: {"t":"pad","m":[...]}.
  const STICK_MS = 8;
  const padQ = [];
  const stickQ = new Map();
  const held = new Map();  // o que está apertado/fora do centro agora (para soltar tudo de uma vez)
  let padTask = false, stickTimer = 0, stickSentAt = -1e9;

  const padKey = e => (e.btn ? `btn:${e.btn}` : e.trigger ? `trigger:${e.trigger}` : `stick:${e.stick}`);
  const padNeutral = e => (e.btn ? !e.down : e.trigger ? !e.v : !e.x && !e.y);
  // Um lote vira um só update no PC: se o mesmo botão/gatilho aparece de novo (aperta e solta),
  // o que veio antes sai numa mensagem própria, senão o jogo nunca vê o aperto.
  function sendPad(list) {
    let part = [];
    const seen = new Set();
    const out = () => { if (part.length) Conn.send(part.length === 1 ? { t: 'pad', ...part[0] } : { t: 'pad', m: part }); part = []; seen.clear(); };
    for (const e of list) {
      const key = e.stick ? '' : padKey(e);
      if ((key && seen.has(key)) || part.length === 32) out();
      if (key) seen.add(key);
      part.push(e);
    }
    out();
  }
  function padFlush() {
    padTask = false;
    const now = performance.now();
    if (!padQ.length && stickQ.size && now - stickSentAt < STICK_MS) {
      if (!stickTimer) stickTimer = setTimeout(() => { stickTimer = 0; padFlush(); }, STICK_MS - (now - stickSentAt));
      return;
    }
    const list = padQ.splice(0);
    if (stickQ.size) {
      for (const [stick, v] of stickQ) list.push({ stick, ...v });
      stickQ.clear();
      stickSentAt = now;
      clearTimeout(stickTimer);
      stickTimer = 0;
    }
    if (list.length) sendPad(list);
  }
  const padSoon = () => { if (!padTask) { padTask = true; queueMicrotask(padFlush); } };
  function padInput(entry) {
    padSource = 'tela';
    const key = padKey(entry), neutral = padNeutral(entry);
    if (neutral) held.delete(key); else held.set(key, entry);
    if (entry.stick && !neutral) stickQ.set(entry.stick, { x: entry.x, y: entry.y });
    else {
      if (entry.stick) stickQ.delete(entry.stick);  // voltar ao centro sai na hora, sem esperar
      padQ.push(entry);
    }
    padSoon();
  }

  // Solta tudo o que o controle da tela estiver segurando (desligar o controle, trocar de aba).
  function padReleaseAll() {
    for (const [key, entry] of held) {
      if (entry.btn) padQ.push({ btn: entry.btn, down: false });
      else if (entry.trigger) padQ.push({ trigger: entry.trigger, v: 0 });
      else padQ.push({ stick: key.slice(6), x: 0, y: 0 });
    }
    held.clear();
    stickQ.clear();
    padFlush();
    for (const el of $$('.on', padEl)) el.classList.remove('on');
    for (const stick of $$('[data-stick]', padEl)) stick.reset();
    rumble(0, 0);
  }

  function setPad(on, tell = true) {
    if (!on) padReleaseAll();
    if (on && keysOn) setKeys(false);
    padOn = on;
    padEl.hidden = !on;
    $('#pad-btn').classList.toggle('on', on);
    $('.mouse-bar').hidden = on;
    if (on) closeKeyboard();
    syncFloat();
    if (tell) Conn.send({ t: 'pad-on', on: on || physPad });
    if (on && window.innerHeight > window.innerWidth) toast('Dica: deite o celular para o controle ficar maior.');
    layout();
  }
  $('#pad-btn').addEventListener('click', () => setPad(!padOn));

  function holdable(el, onDown, onUp) {
    el.addEventListener('pointerdown', e => {
      e.preventDefault();
      e.stopPropagation();
      try { el.setPointerCapture(e.pointerId); } catch { /* ok */ }
      if (el.classList.contains('on')) return;  // segundo dedo no mesmo botão
      el.classList.add('on');
      vibrate(8);
      onDown();
    });
    const release = e => {
      e.stopPropagation();
      if (!el.classList.contains('on')) return;
      el.classList.remove('on');
      onUp();
    };
    el.addEventListener('pointerup', release);
    el.addEventListener('pointercancel', release);
  }

  for (const b of $$('[data-pad]', padEl)) {
    holdable(b, () => padInput({ btn: b.dataset.pad, down: true }), () => padInput({ btn: b.dataset.pad, down: false }));
  }
  for (const b of $$('[data-trigger]', padEl)) {
    holdable(b, () => padInput({ trigger: b.dataset.trigger, v: 1 }), () => padInput({ trigger: b.dataset.trigger, v: 0 }));
  }

  // Analógico com centro móvel: o centro é onde o dedo encosta (a área de toque é maior que o
  // desenho) e a base aparece embaixo do dedo enquanto ele segura.
  const DEADZONE = 0.08;
  for (const stick of $$('[data-stick]', padEl)) {
    const knob = $('.knob', stick);
    const side = stick.dataset.stick;
    let pointer = null, cx0 = 0, cy0 = 0, last = '0,0';
    const moveTo = (cx, cy) => {
      const radius = stick.offsetWidth / 2 || 1;
      let x = (cx - cx0) / radius, y = (cy - cy0) / radius;
      const len = Math.hypot(x, y);
      if (len > 1) { x /= len; y /= len; }
      knob.style.transform = `translate(${x * radius * 0.6}px, ${y * radius * 0.6}px)`;
      // Zona morta: tremidas pequenas não mexem o jogo; fora dela o valor recomeça do zero.
      const k = Math.min(len, 1);
      const s = k < DEADZONE ? 0 : (k - DEADZONE) / (1 - DEADZONE) / k;
      const vx = Math.round(x * s * 100) / 100 || 0, vy = Math.round(y * s * 100) / 100 || 0;
      if (`${vx},${vy}` === last) return;
      last = `${vx},${vy}`;
      padInput({ stick: side, x: vx, y: vy });
    };
    stick.reset = () => {
      pointer = null;
      knob.style.transform = '';
      stick.style.transform = '';
      stick.classList.remove('held');
      last = '0,0';
    };
    stick.addEventListener('pointerdown', e => {
      e.preventDefault();
      e.stopPropagation();
      if (pointer != null) return;  // já tem um dedo neste analógico
      pointer = e.pointerId;
      try { stick.setPointerCapture(e.pointerId); } catch { /* ok */ }
      const r = stick.getBoundingClientRect();
      cx0 = e.clientX;
      cy0 = e.clientY;
      stick.style.transform = `translate(${cx0 - (r.left + r.width / 2)}px, ${cy0 - (r.top + r.height / 2)}px)`;
      stick.classList.add('held');
      moveTo(cx0, cy0);
    });
    stick.addEventListener('pointermove', e => {
      if (e.pointerId !== pointer) return;
      e.stopPropagation();
      moveTo(e.clientX, e.clientY);
    });
    const release = e => {
      if (e.pointerId !== pointer) return;
      e.stopPropagation();
      const wasOff = last !== '0,0';
      stick.reset();
      if (wasOff || held.has(`stick:${side}`) || stickQ.has(side)) padInput({ stick: side, x: 0, y: 0 });
    };
    stick.addEventListener('pointerup', release);
    stick.addEventListener('pointercancel', release);
  }

  // Vibração do jogo (motores do controle) no celular, só para o controle da tela.
  let rumbleTimer = 0, rumbleUntil = 0, rumbleLevel = 0;
  function rumble(l, r) {
    const level = Math.max(Number(l) || 0, Number(r) || 0);
    rumbleLevel = level;
    rumbleUntil = performance.now() + 5000;  // sem notícia por 5 s: para (como o app faz)
    const want = level > 0.15 && padOn && padSource === 'tela' && padCfg.rumble && active;
    if (!want) {
      if (rumbleTimer) { clearInterval(rumbleTimer); rumbleTimer = 0; vibrate(0); }
      return;
    }
    const pulse = () => {
      if (performance.now() > rumbleUntil) { rumble(0, 0); return; }
      vibrate(Math.round(40 + 80 * Math.min(rumbleLevel, 1)));  // mais forte = pulso mais longo
    };
    if (!rumbleTimer) {
      pulse();
      rumbleTimer = setInterval(pulse, 130);
    }
  }

  function closeKeyboard() {
    const panel = $('#kbd-panel');
    if (panel.hidden) return;
    commitInput();
    panel.hidden = true;
    $('#kbd-toggle').classList.remove('on');
    kin.blur();
  }
  $('#kbd-toggle').addEventListener('click', () => {
    const panel = $('#kbd-panel');
    if (!panel.hidden) { closeKeyboard(); return; }
    panel.hidden = false;
    $('#kbd-toggle').classList.add('on');
    kin.focus();
  });

  // Chamado pelo app Android com os botões/analógicos do controle físico.
  const physHeld = new Map();  // o que o controle físico está segurando agora
  window.pcontrolPad = msgs => {
    if (!Array.isArray(msgs)) return;
    let list = msgs.filter(m => m && typeof m === 'object' && (m.btn || m.trigger || m.stick));
    // Fora da aba Tela só passa o que solta (botão solto, gatilho 0, analógico no centro):
    // assim nada fica preso no PC se o app soltar depois de a aba sair.
    if (!active) list = list.filter(padNeutral);
    if (!list.length) return;
    for (const m of list) { if (padNeutral(m)) physHeld.delete(padKey(m)); else physHeld.set(padKey(m), m); }
    if (!active) { sendPad(list); return; }
    if (!physPad) {
      physPad = true;
      if (!padOn) Conn.send({ t: 'pad-on', on: true });
    }
    padSource = 'fisico';
    rumble(0, 0);  // o app vibra o próprio controle
    padFlush();  // o que o controle da tela tinha na fila sai antes
    sendPad(list);
  };

  // Ao sair da aba: solta o que os dois controles seguram e só depois muda o estado.
  function padLeave() {
    padReleaseAll();
    const rel = [...physHeld.values()].map(e => (e.btn ? { btn: e.btn, down: false } : e.trigger ? { trigger: e.trigger, v: 0 } : { stick: e.stick, x: 0, y: 0 }));
    physHeld.clear();
    if (rel.length) sendPad(rel);
    if (physPad && !padOn) {  // com o controle da tela ligado, o do PC continua ligado
      physPad = false;  // volta a ligar no próximo toque do controle físico
      Conn.send({ t: 'pad-on', on: false });
    }
  }

  return {
    show() { active = true; NATIVE?.setLowLatency?.(true); layout(); syncVideo(); requestFrame(); },
    hide() { releaseKeys(); padLeave(); active = false; NATIVE?.setLowLatency?.(false); syncVideo(); },
    onFrame, onMessage, onClose, requestFrame, syncVideo,
  };
})();

// --- Apps --------------------------------------------------------------------

const Apps = (() => {
  let data = null;
  let windowsTimer = 0;
  let editingFavs = false;

  const iconUrl = app => `/api/apps/icon?app=${encodeURIComponent(app.id)}`;
  const fileIconUrl = path => `/api/apps/icon?file=${encodeURIComponent(path)}`;

  function appIcon(src, name) {
    const box = h('div', { class: 'app-icon' });
    const img = h('img', { src, alt: '', loading: 'lazy', decoding: 'async' });
    img.addEventListener('error', () => box.replaceChildren(h('span', { class: 'letter', text: (name[0] || '?').toUpperCase() })));
    box.append(img);
    return box;
  }

  async function launch(body, name) {
    vibrate();
    await attempt(() => post('/api/apps/launch', body, { timeout: 30000 }), `Abrindo ${name} no PC…`);
  }

  function tile(name, src, onClick) {
    return h('button', { class: 'app-tile', onclick: onClick }, appIcon(src, name), h('span', { class: 'app-name', text: name }));
  }

  function matches(name, q) {
    return !q || name.toLowerCase().normalize('NFD').replace(/\p{M}/gu, '').includes(q);
  }

  function render() {
    if (!data) return;
    const q = $('#apps-search').value.trim().toLowerCase().normalize('NFD').replace(/\p{M}/gu, '');

    const favs = data.favorites.filter(f => matches(f.name, q));
    $('#favorites-wrap').hidden = !favs.length;
    $('#favorites').classList.toggle('favorites-editing', editingFavs);
    $('#favorites').replaceChildren(...favs.map(f => tile(f.name, fileIconUrl(f.path), async () => {
      if (!editingFavs) return launch({ kind: 'file', path: f.path }, f.name);
      if (await confirmSheet(`Remover "${f.name}" dos favoritos?`, 'O arquivo continua no PC.', 'Remover')) {
        const res = await attempt(() => post('/api/apps/favorites', { action: 'remove', id: f.id }));
        if (res) { data.favorites = res.favorites; render(); }
      }
    })));

    const games = data.steam.filter(g => matches(g.name, q));
    $('#steam-wrap').hidden = !games.length;
    $('#steam').replaceChildren(...games.map(game => {
      const img = h('img', { src: `/api/apps/steam/${game.appid}/cover`, alt: '', loading: 'lazy' });
      img.addEventListener('error', () => img.remove());
      return h('button', { class: 'game', onclick: () => launch({ kind: 'steam', id: game.appid }, game.name) },
        img, h('span', { text: game.name }));
    }));

    const apps = data.apps.filter(a => matches(a.name, q));
    $('#apps').replaceChildren(...(apps.length
      ? apps.map(a => tile(a.name, iconUrl(a), () => launch({ kind: 'app', id: a.id }, a.name)))
      : [h('p', { class: 'muted pad', text: q ? 'Nada encontrado.' : 'Nenhum app encontrado.' })]));
  }

  async function load(refresh = false) {
    const res = await attempt(() => api(`/api/apps${refresh ? '?refresh=1' : ''}`, { timeout: 70000 }));
    if (res) { data = res; render(); }
  }

  async function loadWindows() {
    let wins;
    try { wins = await api('/api/windows'); } catch { return; }
    const strip = $('#open-windows');
    $('#open-windows-wrap').hidden = !wins.length;
    strip.replaceChildren(...wins.map(w => {
      const label = w.process.replace(/\.exe$/i, '') || w.title;
      return h('button', { class: `win-chip${w.active ? ' active' : ''}`, onclick: () => windowMenu(w) },
        icon('window'), h('span', { text: w.title || label }));
    }));
  }

  async function windowMenu(w) {
    const choice = await sheet({
      title: w.title,
      message: w.process,
      actions: [
        { id: 'focus', label: 'Mostrar na tela', icon: 'eye' },
        { id: 'minimize', label: 'Minimizar', icon: 'minimize' },
        { id: 'close', label: 'Fechar janela', icon: 'x' },
        { id: 'kill', label: 'Forçar fechamento', icon: 'trash', danger: true },
      ],
    });
    if (!choice) return;
    if (choice === 'kill') {
      if (!await confirmSheet(`Forçar o fechamento de ${w.process}?`, 'O que não estiver salvo nele será perdido.', 'Forçar fechamento')) return;
      await attempt(() => post('/api/processes/kill', { pids: [w.pid] }), 'Processo encerrado.');
    } else {
      await attempt(() => post('/api/windows/action', { hwnd: w.hwnd, action: choice }));
    }
    setTimeout(loadWindows, 400);
  }

  // Moonlight: jogo com pouco atraso (o Sunshine transmite do PC e o app Moonlight recebe no celular).
  const canOpenMoonlight = () => !!NATIVE?.openMoonlight;

  async function moonlightHelp() {
    const pc = info.moonlight?.name || info.host;
    const ts = info.tailscale ? new URL(info.tailscale).hostname : null;
    // O Sunshine aceita o endereço com que o celular já fala com o PC (Wi-Fi ou Tailscale).
    const pinUrl = `https://${location.hostname}:47990/pin`;
    const steps = h('ol', { class: 'steps' },
      h('li', {}, 'Instale o Moonlight (grátis, na Play Store) e abra ele.'),
      h('li', {}, 'Toque em ', h('b', { text: pc }), '. Ele mostra um PIN de 4 números.',
        ts ? [' Fora de casa, toque no + e digite ', h('code', { text: ts }), '.'] : null),
      h('li', {}, 'Abra ', h('code', { text: pinUrl }), ', entre com o usuário e a senha do Sunshine e digite o PIN. ',
        'Se aparecer um aviso de segurança, toque em Avançado e Continuar.'),
      h('li', {}, 'Pronto. Nas próximas vezes é só tocar em Jogar no Moonlight.'));
    const actions = [];
    if (canOpenMoonlight()) {
      actions.push({ id: 'moonlight', label: NATIVE.hasMoonlight() ? 'Abrir o Moonlight' : 'Instalar o Moonlight', icon: 'gamepad', primary: true });
    } else if (NATIVE?.download) {
      actions.push({ id: 'update', label: 'Atualizar o PControl', icon: 'download', primary: true });
    }
    actions.push({ id: 'pin', label: 'Abrir a página do PIN', icon: 'external' });
    const choice = await sheet({
      title: 'Primeira vez no Moonlight',
      message: NATIVE && !canOpenMoonlight() ? 'Atualize o PControl para abrir o Moonlight direto daqui.' : null,
      extra: steps,
      actions,
    });
    if (choice === 'moonlight') NATIVE.openMoonlight('', '');
    else if (choice === 'update') NATIVE.download(new URL('/app.apk', location.href).href, 'PControl.apk');
    else if (choice === 'pin') {
      // No app, links de fora abrem no navegador do celular.
      if (NATIVE) location.href = pinUrl; else window.open(pinUrl, '_blank');
    }
  }

  $('#moonlight').addEventListener('click', () => {
    vibrate();
    if (!canOpenMoonlight()) return moonlightHelp();
    const pc = info.moonlight || {};
    NATIVE.openMoonlight(pc.uuid || '', pc.name || info.host);
  });
  $('#moonlight-help').addEventListener('click', moonlightHelp);

  $('#apps-search').addEventListener('input', render);
  $('#apps-refresh').addEventListener('click', () => { toast('Atualizando lista…'); load(true); loadWindows(); });
  $('#fav-edit').addEventListener('click', () => {
    editingFavs = !editingFavs;
    $('#fav-edit').textContent = editingFavs ? 'Pronto' : 'Editar';
    render();
  });

  return {
    show() {
      $('#moonlight-wrap').hidden = !info?.moonlight;
      if (canOpenMoonlight() && !NATIVE.hasMoonlight()) $('#moonlight-sub').textContent = 'Toque para instalar o Moonlight (grátis)';
      if (!data) load();
      loadWindows();
      clearInterval(windowsTimer);
      windowsTimer = setInterval(loadWindows, 4000);
    },
    hide() { clearInterval(windowsTimer); },
    async addFavorite(path, name) {
      const res = await attempt(() => post('/api/apps/favorites', { action: 'add', path, name }), `"${name}" fixado em Apps.`);
      if (res && data) { data.favorites = res.favorites; render(); }
    },
  };
})();

// --- YouTube -----------------------------------------------------------------

const YouTube = (() => {
  const results = $('#yt-results');
  const isLink = q => /(youtube\.com|youtu\.be)\//i.test(q);

  async function play(body, title) {
    vibrate();
    await attempt(() => post('/api/youtube/play', body), title ? `Tocando no PC: ${title}` : 'Abrindo no PC…');
  }

  function render(items) {
    if (!items.length) {
      results.replaceChildren(h('div', { class: 'empty' }, h('p', { text: 'Nenhum vídeo encontrado.' })));
      return;
    }
    results.replaceChildren(...items.map(v => {
      const meta = [v.channel, v.views, v.published].filter(Boolean).join(' · ');
      return h('button', { class: 'yt-item', onclick: () => play({ id: v.id }, v.title) },
        h('div', { class: 'yt-thumb' },
          h('img', { src: `https://i.ytimg.com/vi/${v.id}/mqdefault.jpg`, alt: '', loading: 'lazy' }),
          v.duration ? h('span', { class: 'dur', text: v.duration }) : null),
        h('div', {}, h('div', { class: 'yt-title', text: v.title }), h('div', { class: 'yt-meta', text: meta })));
    }));
    results.scrollTop = 0;
  }

  $('#yt-form').addEventListener('submit', async e => {
    e.preventDefault();
    const q = $('#yt-q').value.trim();
    if (!q) return;
    $('#yt-q').blur();
    if (isLink(q)) {
      await play({ url: q });
      return;
    }
    results.replaceChildren(h('div', { class: 'empty' }, h('p', { text: 'Buscando…' })));
    const res = await attempt(() => api(`/api/youtube/search?q=${encodeURIComponent(q)}`, { timeout: 20000 }));
    if (!res) return;
    if (res.error) {
      results.replaceChildren(h('div', { class: 'empty' },
        h('p', { text: res.error }),
        h('button', { class: 'btn', text: 'Abrir a busca no PC', onclick: () => attempt(() => post('/api/open', { url: `https://www.youtube.com/results?search_query=${encodeURIComponent(q)}` }), 'Abrindo no PC…') })));
      return;
    }
    render(res.results);
  });

  for (const b of $$('.yt-remote [data-yt]')) {
    b.addEventListener('click', () => {
      vibrate(8);
      attempt(() => post('/api/key', { keys: b.dataset.yt.split('+') }));
    });
  }

  return {};
})();

// --- Controles ---------------------------------------------------------------

const Control = (() => {
  let statsTimer = 0;
  let volTimer = 0;
  let muted = false;

  function renderVolume(v) {
    if (v.level == null) { $('#vol-value').textContent = '–'; return; }
    $('#vol-slider').value = v.level;
    $('#vol-value').textContent = v.level;
    muted = v.muted;
    $('#vol-mute').replaceChildren(icon(muted ? 'mute' : 'volume'));
    $('#vol-mute').classList.toggle('primary', muted);
  }

  async function loadVolume() {
    try { renderVolume(await api('/api/volume')); } catch { /* ignorado */ }
  }

  $('#vol-slider').addEventListener('input', () => {
    const level = Number($('#vol-slider').value);
    $('#vol-value').textContent = level;
    clearTimeout(volTimer);
    volTimer = setTimeout(() => attempt(() => post('/api/volume', { level })), 120);
  });
  $('#vol-mute').addEventListener('click', async () => {
    const v = await attempt(() => post('/api/volume', { muted: !muted }));
    if (v) renderVolume(v);
  });
  for (const b of $$('[data-media]')) {
    b.addEventListener('click', () => { vibrate(); attempt(() => post('/api/key', { keys: [b.dataset.media] })); });
  }

  $('#type-send').addEventListener('click', async () => {
    const text = $('#type-text').value;
    if (!text) return;
    await attempt(() => post('/api/type', { text: $('#type-enter').checked ? `${text}\n` : text }), 'Digitado no PC.');
  });
  $('#clip-send').addEventListener('click', async () => {
    const text = $('#type-text').value;
    if (!text) return;
    await attempt(() => post('/api/clipboard', { text }), 'Copiado no PC. É só dar Ctrl+V lá.');
  });
  $('#clip-get').addEventListener('click', async () => {
    const res = await attempt(() => api('/api/clipboard'));
    if (!res) return;
    $('#type-text').value = res.text;
    $('#type-text').select();
    let copied = false;
    try { await navigator.clipboard.writeText(res.text); copied = true; } catch {
      try { copied = document.execCommand('copy'); } catch { /* sem cópia */ }
    }
    toast(res.text ? (copied ? 'Copiado para o celular.' : 'Texto do PC está no campo.') : 'A área de transferência do PC está vazia.');
  });

  $('#open-form').addEventListener('submit', async e => {
    e.preventDefault();
    const url = $('#open-url').value.trim();
    if (!url) return;
    await attempt(() => post('/api/open', { url }), 'Abrindo no PC…');
  });

  const POWER = {
    lock: { title: 'Bloquear o PC?', msg: 'Depois de bloquear, não dá para desbloquear pelo celular: alguém precisa digitar a senha no PC.', label: 'Bloquear' },
    screen_off: { title: 'Desligar a tela?', msg: 'O monitor apaga, mas o PC continua ligado. Mexer no mouse liga de novo.', label: 'Desligar tela', safe: true },
    sleep: { title: 'Suspender o PC?', msg: 'Ele fica fora do alcance do celular até alguém acordá-lo.', label: 'Suspender' },
    restart: { title: 'Reiniciar o PC?', msg: 'Salve o que estiver aberto. O PControl volta sozinho quando o Windows entrar na sua conta.', label: 'Reiniciar', delay: true },
    shutdown: { title: 'Desligar o PC?', msg: 'Ele só volta se alguém ligar. Salve o que estiver aberto.', label: 'Desligar', delay: true },
  };

  for (const b of $$('[data-power]')) {
    b.addEventListener('click', async () => {
      const action = b.dataset.power;
      if (action === 'cancel') {
        await attempt(() => post('/api/power', { action }), 'Desligamento agendado cancelado.');
        return;
      }
      const p = POWER[action];
      let delay = 0;
      let choice;
      if (p.delay) {
        choice = await sheet({
          title: p.title, message: p.msg,
          actions: [
            { id: '0', label: `${p.label} agora`, danger: true },
            { id: '60', label: 'Daqui a 1 minuto' },
            { id: '600', label: 'Daqui a 10 minutos' },
            { id: '1800', label: 'Daqui a 30 minutos' },
            { id: '3600', label: 'Daqui a 1 hora' },
          ],
        });
        if (choice == null) return;
        delay = Number(choice);
      } else if (!await confirmSheet(p.title, p.msg, p.label, !p.safe)) {
        return;
      }
      await attempt(() => post('/api/power', { action, delay }),
        delay ? `${p.label} agendado. Dá para cancelar aqui.` : 'Feito.');
    });
  }

  $('#keep-awake').addEventListener('change', async e => {
    const on = e.target.checked;
    const res = await attempt(() => post('/api/keep-awake', { on }));
    if (!res) e.target.checked = !on;
  });

  function statBox(label, value, sub, percent) {
    return h('div', { class: 'stat' },
      h('small', { text: label }), h('b', { text: value }),
      sub ? h('small', { text: sub }) : null,
      percent != null ? h('div', { class: `bar${percent > 90 ? ' hot' : ''}` }, h('i', { style: `width:${percent}%` })) : null);
  }

  async function loadStats() {
    let s;
    try { s = await api('/api/stats'); } catch { return; }
    const boxes = [
      statBox('Processador', `${Math.round(s.cpu)}%`, null, s.cpu),
      statBox('Memória', `${Math.round(s.memory.percent)}%`, `${fmtBytes(s.memory.used)} de ${fmtBytes(s.memory.total)}`, s.memory.percent),
      ...s.disks.map(d => statBox(`Disco ${d.name}`, `${Math.round(d.percent)}%`, `${fmtBytes(d.total - d.used)} livres`, d.percent)),
      statBox('Ligado há', fmtDuration(s.uptime)),
    ];
    if (s.battery) boxes.push(statBox('Bateria', `${s.battery.percent}%`, s.battery.plugged ? 'Na tomada' : 'Na bateria', s.battery.percent));
    $('#stats').replaceChildren(...boxes);
  }

  function renderConnInfo() {
    const rows = [];
    const via = { lan: 'Wi-Fi de casa', tailscale: 'Tailscale (de qualquer lugar)', local: 'Neste PC' }[info.via] || info.via;
    rows.push(h('div', {}, 'Conectado por: ', h('b', { text: via })));
    if (info.lan) rows.push(h('div', {}, 'Wi-Fi: ', h('code', { text: info.lan })));
    rows.push(h('div', {}, 'Fora de casa: ', info.tailscale ? h('code', { text: info.tailscale }) : h('span', { class: 'muted', text: 'instale o Tailscale no PC' })));
    $('#conn-info').replaceChildren(...rows);
  }

  $('#logout').addEventListener('click', async () => {
    if (!await confirmSheet('Sair deste aparelho?', 'Vai precisar da senha para entrar de novo.', 'Sair')) return;
    await attempt(() => post('/api/logout'));
    NATIVE?.clearToken?.();
    showLogin();
  });

  $('#open-tasks').addEventListener('click', () => openTasks());

  function openTasks() {
    let timer = 0;
    let list = [];
    const search = h('input', { class: 'field', type: 'search', placeholder: 'Buscar processo' });
    const rows = h('div');
    const page = openPage('Gerenciador de tarefas', { onClose: () => clearInterval(timer) });
    page.body.append(search, rows);

    function render() {
      const q = search.value.trim().toLowerCase();
      rows.replaceChildren(...list.filter(p => !q || p.name.toLowerCase().includes(q)).slice(0, 150).map(p =>
        h('button', { class: 'proc-row', onclick: () => kill(p) },
          h('div', { class: 'file-main' },
            h('div', { class: 'file-name', text: p.name.replace(/\.exe$/i, '') }),
            h('small', { text: p.count > 1 ? `${p.count} processos` : `PID ${p.pids[0]}` })),
          h('div', { class: 'proc-num' }, `${fmtBytes(p.memory)}`, h('small', { text: `${p.cpu}% CPU` })))));
    }
    async function load() {
      try { list = await api('/api/processes'); render(); } catch { /* tenta de novo no próximo ciclo */ }
    }
    async function kill(p) {
      const ok = await confirmSheet(`Encerrar ${p.name}?`,
        `${p.count > 1 ? `São ${p.count} processos. ` : ''}O que não estiver salvo nele será perdido.`, 'Encerrar');
      if (!ok) return;
      const res = await attempt(() => post('/api/processes/kill', { pids: p.pids }));
      if (res) toast(res.denied ? `Encerrados ${res.killed}; ${res.denied} sem permissão.` : 'Encerrado.');
      load();
    }
    search.addEventListener('input', render);
    rows.append(h('p', { class: 'muted', text: 'Carregando…' }));
    load();
    timer = setInterval(load, 3000);
  }

  return {
    show() {
      loadVolume();
      loadStats();
      renderConnInfo();
      $('#keep-awake').checked = !!info.keep_awake;
      clearInterval(statsTimer);
      statsTimer = setInterval(loadStats, 3000);
    },
    hide() { clearInterval(statsTimer); },
  };
})();

// --- Arquivos ------------------------------------------------------------------

const Files = (() => {
  let current = { path: '', parent: null };
  let loaded = false;
  const IMAGE = /\.(png|jpe?g|gif|webp|bmp|svg|avif)$/i;
  const VIDEO = /\.(mp4|webm|mov|m4v|mkv)$/i;
  const AUDIO = /\.(mp3|wav|ogg|m4a|flac|aac|opus)$/i;
  const TEXT = /\.(txt|log|md|json|csv|ini|cfg|xml|yml|yaml|py|js|ts|html|css|bat|ps1)$/i;
  const LAUNCHABLE = /\.(exe|lnk|url|bat|cmd)$/i;

  const join = (dir, name) => (dir.endsWith('\\') ? dir + name : `${dir}\\${name}`);
  const dlUrl = (path, inline) => `/api/files/download?path=${encodeURIComponent(path)}${inline ? '&inline=1' : ''}`;

  function renderCrumbs(path) {
    const box = $('#files-path');
    const crumbs = [h('button', { text: 'Este PC', onclick: () => go('') })];
    if (path) {
      const parts = path.replace(/\\$/, '').split('\\');
      let acc = '';
      parts.forEach((part, i) => {
        acc = i === 0 ? `${part}\\` : join(acc, part);
        const target = acc;
        crumbs.push(h('span', { class: 'sep', text: '›' }), h('button', { text: part, onclick: () => go(target) }));
      });
    }
    box.replaceChildren(...crumbs);
    box.scrollLeft = box.scrollWidth;
  }

  function fileIcon(entry) {
    if (entry.dir) return h('div', { class: 'file-icon folder' }, icon('folder'));
    if (LAUNCHABLE.test(entry.name)) {
      const box = h('div', { class: 'file-icon' });
      const img = h('img', { src: `/api/apps/icon?file=${encodeURIComponent(join(current.path, entry.name))}`, alt: '', loading: 'lazy' });
      img.addEventListener('error', () => box.replaceChildren(icon('file')));
      box.append(img);
      return box;
    }
    const ext = (entry.name.match(/\.([^.]{1,4})$/) || [])[1];
    return h('div', { class: 'file-icon' }, ext || icon('file'));
  }

  async function go(path) {
    const hidden = $('#files-hidden').checked ? '1' : '0';
    const res = await attempt(() => api(`/api/files?path=${encodeURIComponent(path)}&hidden=${hidden}`));
    if (!res) return;
    loaded = true;
    current = res;
    store.set('files.path', res.path);
    renderCrumbs(res.path);
    $('#files-up').disabled = !res.path;
    $('#files-upload').disabled = !res.path;
    $('#files-mkdir').disabled = !res.path;
    const list = $('#files-list');
    if (!res.path) {
      list.replaceChildren(...res.places.map(p =>
        h('button', { class: 'file-row', onclick: () => go(p.path) },
          h('div', { class: `file-icon ${p.kind === 'drive' ? 'drive' : 'folder'}` }, icon(p.kind === 'drive' ? 'drive' : 'folder')),
          h('div', { class: 'file-main' }, h('div', { class: 'file-name', text: p.name }), h('div', { class: 'file-meta', text: p.path })))));
    } else if (!res.entries.length) {
      list.replaceChildren(h('p', { class: 'muted pad', text: 'Pasta vazia.' }));
    } else {
      list.replaceChildren(...res.entries.map(entry => {
        const date = new Date(entry.modified * 1000).toLocaleDateString('pt-BR');
        const meta = entry.dir ? date : `${fmtBytes(entry.size)} · ${date}`;
        return h('button', {
          class: `file-row${entry.hidden ? ' hidden-file' : ''}`,
          onclick: () => (entry.dir ? go(join(res.path, entry.name)) : fileMenu(entry)),
          oncontextmenu: e => { e.preventDefault(); fileMenu(entry); },
        }, fileIcon(entry), h('div', { class: 'file-main' }, h('div', { class: 'file-name', text: entry.name }), h('div', { class: 'file-meta', text: meta })));
      }));
    }
    list.scrollTop = 0;
  }

  async function fileMenu(entry) {
    const path = join(current.path, entry.name);
    const viewable = !entry.dir && (IMAGE.test(entry.name) || VIDEO.test(entry.name) || AUDIO.test(entry.name) || TEXT.test(entry.name));
    const actions = [];
    if (!entry.dir) actions.push({ id: 'open', label: 'Abrir no PC', icon: 'external' });
    if (entry.dir) actions.push({ id: 'enter', label: 'Abrir pasta', icon: 'folder' });
    if (viewable) actions.push({ id: 'view', label: 'Ver no celular', icon: 'eye' });
    if (!entry.dir) actions.push({ id: 'download', label: 'Baixar para o celular', icon: 'download' });
    actions.push({ id: 'pin', label: 'Fixar em Apps', icon: 'star' });
    actions.push({ id: 'rename', label: 'Renomear', icon: 'pencil' });
    actions.push({ id: 'delete', label: 'Mover para a Lixeira', icon: 'trash', danger: true });
    const choice = await sheet({ title: entry.name, message: entry.dir ? 'Pasta' : fmtBytes(entry.size), actions });
    if (choice === 'open') await attempt(() => post('/api/files/open', { path }, { timeout: 30000 }), `Abrindo ${entry.name} no PC…`);
    else if (choice === 'enter') go(path);
    else if (choice === 'view') view(entry, path);
    else if (choice === 'download') download(path, entry.name);
    else if (choice === 'pin') Apps.addFavorite(path, entry.name.replace(/\.(exe|lnk|url|bat|cmd)$/i, ''));
    else if (choice === 'rename') {
      const name = await promptSheet('Novo nome', entry.name);
      if (name && name !== entry.name && await attempt(() => post('/api/files/rename', { path, name }))) go(current.path);
    } else if (choice === 'delete') {
      if (await confirmSheet(`Mover "${entry.name}" para a Lixeira?`, 'Dá para recuperar pela Lixeira do PC.', 'Mover para a Lixeira')) {
        if (await attempt(() => post('/api/files/delete', { path }), 'Movido para a Lixeira.')) go(current.path);
      }
    }
  }

  function download(path, name) {
    if (NATIVE?.download) {
      NATIVE.download(new URL(dlUrl(path, false), location.href).href, name);
      toast('Baixando… acompanhe nas notificações.');
      return;
    }
    const a = h('a', { href: dlUrl(path, false), download: name });
    document.body.append(a);
    a.click();
    a.remove();
  }

  async function view(entry, path) {
    const page = openPage(entry.name, { center: !TEXT.test(entry.name) });
    const src = dlUrl(path, true);
    if (IMAGE.test(entry.name)) page.body.append(h('img', { src, alt: entry.name }));
    else if (VIDEO.test(entry.name)) page.body.append(h('video', { src, controls: true, autoplay: true, playsinline: true }));
    else if (AUDIO.test(entry.name)) page.body.append(h('audio', { src, controls: true, autoplay: true }));
    else {
      if (entry.size > 2 * 1024 * 1024) { page.body.append(h('p', { class: 'muted', text: 'Arquivo grande demais para ver aqui. Baixe para o celular.' })); return; }
      try {
        const res = await fetch(src, { credentials: 'same-origin' });
        page.body.append(h('pre', { text: await res.text() }));
      } catch {
        page.body.append(h('p', { class: 'muted', text: 'Não foi possível abrir.' }));
      }
    }
  }

  function upload(fileList) {
    if (!fileList.length || !current.path) return;
    const form = new FormData();
    let total = 0;
    for (const f of fileList) { form.append('file', f, f.name); total += f.size; }
    const bar = $('#upload-progress');
    bar.hidden = false;
    const setProgress = (fraction, text) => {
      bar.firstElementChild.style.width = `${Math.round(fraction * 100)}%`;
      bar.lastElementChild.textContent = text;
    };
    setProgress(0, `Enviando ${fileList.length} arquivo(s)…`);
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `/api/files/upload?dir=${encodeURIComponent(current.path)}`);
    xhr.upload.onprogress = e => {
      if (e.lengthComputable) setProgress(e.loaded / e.total, `${fmtBytes(e.loaded)} de ${fmtBytes(e.total || total)}`);
    };
    xhr.onload = () => {
      bar.hidden = true;
      if (xhr.status === 200) { toast('Enviado para o PC.'); go(current.path); }
      else {
        let msg = `Erro ${xhr.status}`;
        try { msg = JSON.parse(xhr.responseText).error || msg; } catch { /* resposta sem JSON */ }
        toast(msg, 'err');
      }
    };
    xhr.onerror = () => { bar.hidden = true; toast('A conexão caiu durante o envio.', 'err'); };
    xhr.send(form);
  }

  $('#files-up').addEventListener('click', () => { if (current.path) go(current.parent || ''); });
  $('#files-refresh').addEventListener('click', () => go(current.path));
  $('#files-hidden').addEventListener('change', () => go(current.path));
  $('#files-upload').addEventListener('click', () => $('#files-input').click());
  $('#files-input').addEventListener('change', e => { upload([...e.target.files]); e.target.value = ''; });
  $('#files-mkdir').addEventListener('click', async () => {
    const name = await promptSheet('Nome da nova pasta', '', 'Nova pasta', 'Criar');
    if (name && await attempt(() => post('/api/files/mkdir', { dir: current.path, name }))) go(current.path);
  });

  return {
    show() { if (!loaded) go(store.get('files.path', '')); },
  };
})();

const Tabs = { screen: Screen, apps: Apps, yt: YouTube, control: Control, files: Files };

// Chamado pelo app Android quando o usuário compartilha um link do YouTube com o PControl.
window.pcontrolShare = async text => {
  const url = (String(text).match(/https?:\/\/\S+/) || [])[0];
  if (!url) return;
  if (/(youtube\.com|youtu\.be)\//i.test(url)) {
    if (loggedIn) showTab('yt');
    await attempt(() => post('/api/youtube/play', { url }), 'Tocando no PC.');
  } else {
    await attempt(() => post('/api/open', { url }), 'Abrindo no PC…');
  }
};

window.pcontrolNetworkChanged = () => Conn.networkChanged();

// Botão "voltar" do Android: fecha o que estiver aberto. Retorna false se não havia nada.
window.pcontrolBack = () => {
  const sheetEl = $('#sheet');
  if (!sheetEl.hidden) { $('.sheet-backdrop', sheetEl)?.click(); return true; }
  const page = $('.page');
  if (page) { $('.page-head .icon-btn', page).click(); return true; }
  if (document.body.classList.contains('immersive')) { $('#exit-immersive').click(); return true; }
  if (!$('#kbd-panel').hidden) { $('#kbd-toggle').click(); return true; }
  return false;
};

start();
