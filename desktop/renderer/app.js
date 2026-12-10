'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = {
  baseUrl: 'http://127.0.0.1:8765',
  apiKey: '',
  config: {},
  paths: {},
  status: { state: 'stopped' },
  keyVisible: false,
  chatBusy: false,
  chatAbort: null,
  chatHistory: [],
  msgTimer: null,
  logTimer: null,
  msgBusy: false,
  toolMode: 'read'
};

/* ---------- 工具函数 ---------- */
function toast(text, type = 'info') {
  const wrap = $('#toasts');
  const el = document.createElement('div');
  el.className = 'toast ' + type;
  el.innerHTML = `<svg class="ic"><use href="#i-${type === 'success' ? 'check' : type === 'error' ? 'alert' : 'zap'}"></use></svg><span></span>`;
  el.querySelector('span').textContent = text;
  wrap.appendChild(el);
  setTimeout(() => {
    el.style.transition = 'opacity .25s, transform .25s';
    el.style.opacity = '0';
    el.style.transform = 'translateY(6px)';
    setTimeout(() => el.remove(), 260);
  }, 3200);
}

function maskKey(key) {
  if (!key) return '未设置';
  if (key.length <= 12) return key;
  return key.slice(0, 8) + '…' + key.slice(-4);
}

function fmtDate(epochSeconds) {
  if (!epochSeconds) return '—';
  const d = new Date(epochSeconds * 1000);
  if (isNaN(d.getTime())) return '—';
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtClock(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(11, 19);
  return d.toLocaleTimeString('zh-CN', { hour12: false });
}

function proxyShort(p) {
  return String(p || '').replace(/^https?:\/\//, '').replace(/\/$/, '') || '直连';
}

function parseErr(text, status) {
  try {
    const o = JSON.parse(text);
    if (o && o.error) return o.error.message || JSON.stringify(o.error);
    if (o && o.detail) return o.detail;
  } catch (e) { /* ignore */ }
  return 'HTTP ' + status + (text ? '：' + String(text).slice(0, 160) : '');
}

async function api(path, opts = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), opts.timeout || 15000);
  try {
    const res = await fetch(state.baseUrl + path, {
      method: opts.method || 'GET',
      headers: Object.assign(
        { 'Content-Type': 'application/json', Authorization: 'Bearer ' + state.apiKey },
        opts.headers || {}
      ),
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      signal: opts.signal || ctrl.signal
    });
    const text = await res.text();
    let data;
    try { data = JSON.parse(text); } catch (e) { data = { raw: text }; }
    if (!res.ok) throw new Error(parseErr(text, res.status));
    return data;
  } catch (err) {
    if (err.name === 'AbortError') throw new Error('请求超时');
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('已复制到剪贴板', 'success');
  } catch (e) {
    toast('复制失败', 'error');
  }
}

/* ---------- 初始化 ---------- */
async function init() {
  bindWindow();
  bindNav();
  bindOverview();
  bindChat();
  bindSettings();
  bindLogs();
  const info = await window.desktop.app.info();
  $('#tbVer').textContent = 'v' + info.version;
  await loadConfig();
  const st = await window.desktop.gw.status();
  applyStatus(st);
  window.desktop.gw.onStatus(applyStatus);
  window.desktop.app.onToast((t) => toast(t.text, t.type));
  renderSettings();
  refreshOverview();
  setInterval(() => {
    if ($('#page-overview').classList.contains('active')) refreshOverview();
  }, 20000);
}

async function loadConfig() {
  const { config, paths } = await window.desktop.cfg.read();
  state.config = config || {};
  state.paths = paths || {};
  state.apiKey = state.config.api_key || '';
  const listen = String(state.config.listen || '127.0.0.1:8765');
  const port = listen.split(':').pop();
  state.baseUrl = 'http://127.0.0.1:' + port;
  renderConfigBits();
}

function renderConfigBits() {
  const c = state.config;
  $('#ovUrl').textContent = state.baseUrl;
  $('#ovKey').textContent = state.keyVisible ? (c.api_key || '未设置') : maskKey(c.api_key);
  $('#roomId').textContent = c.room || '—';
  const proxy = (state.status.health && state.status.health.proxy) || c.proxy || '';
  $('#stProxy').textContent = proxyShort(proxy);
  const bm = (c.backend_model || '').trim();
  const sel = $('#chatModel');
  if (bm && sel && !Array.from(sel.options).some((o) => o.value === bm)) {
    const opt = document.createElement('option');
    opt.value = bm;
    opt.textContent = bm + '（dot 别名）';
    sel.insertBefore(opt, sel.firstChild);
  }
}

/* ---------- 标题栏 / 导航 ---------- */
function bindWindow() {
  $('#btnMin').onclick = () => window.desktop.win.min();
  $('#btnMax').onclick = () => window.desktop.win.max();
  $('#btnClose').onclick = () => window.desktop.win.close();
  window.desktop.win.onMaximized((v) => {
    $('#maxUse').setAttribute('href', v ? '#i-restore' : '#i-max');
  });
}

function bindNav() {
  $$('.nav-item').forEach((btn) => {
    btn.onclick = () => goto(btn.dataset.page);
  });
  $$('[data-goto]').forEach((btn) => {
    btn.onclick = () => goto(btn.dataset.goto);
  });
}

function goto(page) {
  $$('.nav-item').forEach((x) => x.classList.toggle('active', x.dataset.page === page));
  $$('.page').forEach((p) => p.classList.toggle('active', p.id === 'page-' + page));
  if (page === 'logs') refreshLogs();
  if (page === 'overview') refreshOverview();
  if (page === 'settings') renderSettings();
}

/* ---------- 网关状态 ---------- */
function applyStatus(st) {
  const prevState = state.status && state.status.state;
  state.status = st || { state: 'stopped' };
  const running = st.state === 'running';
  const starting = st.state === 'starting';
  const pill = $('#tbStatus');
  pill.className = 'pill ' + (running ? 'running' : starting ? 'starting' : st.state === 'error' ? 'error' : 'stopped');
  pill.querySelector('.txt').textContent = running
    ? (st.external ? '运行中 · 外部' : '运行中')
    : starting ? '启动中' : st.state === 'error' ? '异常' : '已停止';
  $('#btnStart').disabled = running || starting;
  $('#btnStop').disabled = !running && !starting;
  $('#ovStart').disabled = running || starting;
  $('#ovStop').disabled = !running && !starting;
  $('#gwPid').textContent = st.pid ? 'PID ' + st.pid : running ? '外部进程' : '—';
  const orb = $('#orb');
  orb.className = 'status-orb ' + (running ? 'running' : starting ? 'starting' : st.state === 'error' ? 'error' : 'stopped');
  $('#hsTitle').textContent = running ? '网关运行中' : starting ? '正在启动…' : st.state === 'error' ? '网关异常' : '网关未运行';
  $('#hsSub').textContent = running
    ? st.external ? '检测到外部启动的网关进程，本界面可直接停止或接管重启。' : '由桌面端托管，退出桌面端时会自动停止网关。'
    : starting ? '正在拉起 Python 网关并等待健康检查通过…'
      : st.state === 'error' ? (st.error || '启动失败，请查看日志')
        : '点击右侧按钮启动，桌面端会自动拉起 Python 网关';
  if (st.health) renderHealth(st.health);
  renderConfigBits();
  if (state.status.state === 'running' && prevState !== 'running') refreshOverview();
}

function renderHealth(h) {
  $('#healthJson').textContent = JSON.stringify(h, null, 2);
  $('#healthTs').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false });
  if (h.token_exp) {
    $('#stToken').textContent = fmtDate(h.token_exp);
    $('#stToken').style.color = h.token_exp * 1000 < Date.now() ? 'var(--red)' : '';
  }
  if (h.proxy) $('#stProxy').textContent = proxyShort(h.proxy);
}

async function refreshOverview() {
  renderConfigBits();
  if (state.status.state !== 'running') {
    $('#stLast').textContent = '—';
    $('#stModels').textContent = '—';
    $('#modelsTs').textContent = '';
    renderModels(null);
    return;
  }
  try {
    const m = await api('/v1/models', { timeout: 8000 });
    const list = m.data || [];
    $('#stModels').textContent = list.length;
    $('#modelsTs').textContent = '共 ' + list.length + ' 个 · 更新于 '
      + new Date().toLocaleTimeString('zh-CN', { hour12: false });
    renderModels(list);
  } catch (e) { /* ignore */ }
  try {
    const d = await api('/v1/messages?limit=1', { timeout: 12000 });
    const items = d.items || [];
    const last = items[items.length - 1];
    $('#stLast').textContent = last ? fmtClock(last.created_at) : '—';
  } catch (e) {
    $('#stLast').textContent = '—';
  }
}

function renderModels(list) {
  const box = $('#modelList');
  box.innerHTML = '';
  if (!list || !list.length) {
    const empty = document.createElement('span');
    empty.className = 'muted';
    empty.textContent = state.status.state === 'running' ? '—' : '网关未运行，启动后展示';
    box.appendChild(empty);
    return;
  }
  const groups = new Map();
  for (const m of list) {
    const id = String(m.id || '');
    const idx = id.indexOf(':');
    const g = idx > 0 ? id.slice(0, idx) : '其他';
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(id);
  }
  const titles = { aeon: 'aeon · 直答', 'aeon-agent': 'aeon-agent · 本机工具' };
  for (const [g, ids] of groups) {
    const row = document.createElement('div');
    row.className = 'model-group';
    const lbl = document.createElement('div');
    lbl.className = 'model-group-title';
    lbl.textContent = (titles[g] || g) + '（' + ids.length + ' 个）';
    row.appendChild(lbl);
    const wrap = document.createElement('div');
    wrap.className = 'model-tags';
    for (const id of ids) {
      const tag = document.createElement('span');
      tag.className = 'model-tag';
      tag.textContent = id;
      wrap.appendChild(tag);
    }
    row.appendChild(wrap);
    box.appendChild(row);
  }
}

function bindOverview() {
  const start = () => gwAction('start');
  const stop = () => gwAction('stop');
  $('#ovStart').onclick = start;
  $('#btnStart').onclick = start;
  $('#ovStop').onclick = stop;
  $('#btnStop').onclick = stop;
  $('#ovRestart').onclick = () => gwAction('restart');
  $('#ovRefresh').onclick = () => { refreshOverview(); toast('已刷新', 'success'); };
  $('#btnUrlCopy').onclick = () => copyText(state.baseUrl);
  $('#btnKeyCopy').onclick = () => copyText(state.config.api_key || '');
  $('#btnCopyRoom').onclick = () => copyText(state.config.room || '');
  $('#btnKeyEye').onclick = () => {
    state.keyVisible = !state.keyVisible;
    renderConfigBits();
  };
}

async function gwAction(action) {
  const label = action === 'start' ? '启动' : action === 'stop' ? '停止' : '重启';
  toast(`正在${label}网关…`, 'info');
  try {
    const r = await window.desktop.gw[action]();
    if (r && r.ok !== false) toast(`网关已${label}`, 'success');
    else toast((r && r.error) || `${label}失败，请查看日志`, 'error');
  } catch (e) {
    toast(e.message || `${label}失败`, 'error');
  }
}

/* ---------- 对话 ---------- */
function bindChat() {
  const input = $('#chatInput');
  input.addEventListener('input', () => {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 140) + 'px';
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendChat();
    }
  });
  $('#chatSend').onclick = () => (state.chatBusy ? abortChat() : sendChat());
  $('#chatClear').onclick = () => {
    $('#chatLog').innerHTML = emptyChatHTML();
    state.chatHistory = [];
    scrollChat();
  };
  $('#chatLog').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (chip) {
      input.value = chip.dataset.fill || '';
      input.focus();
    }
  });
}

function emptyChatHTML() {
  return `
    <div class="chat-empty" id="chatEmpty">
      <div class="ce-orb"><span></span></div>
      <h3>开始与 dot 对话</h3>
      <p>消息经网关发送到网页 dot 房间，通常约 3 秒返回。</p>
      <div class="ce-chips">
        <button class="chip" data-fill="只回复四个字：模型正常">连通性测试</button>
        <button class="chip" data-fill="请用一句话介绍你自己">介绍自己</button>
        <button class="chip" data-fill="现在几点？">时间测试</button>
      </div>
    </div>`;
}

function addMsg(role, text) {
  const empty = $('#chatEmpty');
  if (empty) empty.remove();
  const row = document.createElement('div');
  row.className = 'msg-row ' + role;
  const avatar = document.createElement('div');
  avatar.className = 'msg-avatar';
  if (role === 'user') avatar.textContent = '我';
  else avatar.innerHTML = '<span class="dot"></span>';
  const bubble = document.createElement('div');
  bubble.className = 'msg-bubble';
  bubble.textContent = text;
  row.appendChild(avatar);
  row.appendChild(bubble);
  $('#chatLog').appendChild(row);
  scrollChat();
  return row;
}

function appendMeta(bubble, text) {
  const meta = document.createElement('span');
  meta.className = 'meta-line';
  meta.textContent = text;
  bubble.appendChild(meta);
}

function scrollChat() {
  const log = $('#chatLog');
  log.scrollTop = log.scrollHeight;
}

function setChatBusyUI(busy) {
  const btn = $('#chatSend');
  btn.classList.toggle('primary', !busy);
  btn.classList.toggle('danger', busy);
  btn.querySelector('span').textContent = busy ? '停止' : '发送';
  $('#chatHint').textContent = busy ? '等待 dot 回复…' : '就绪';
}

function abortChat() {
  if (state.chatAbort) state.chatAbort.abort();
}

async function sendChat() {
  if (state.chatBusy) return;
  if (state.status.state !== 'running') return toast('网关未运行，请先启动网关', 'error');
  const input = $('#chatInput');
  const text = input.value.trim();
  if (!text) return;
  addMsg('user', text);
  input.value = '';
  input.style.height = 'auto';
  state.chatBusy = true;
  setChatBusyUI(true);
  const model = $('#chatModel').value;
  const stream = $('#chatStream').checked;
  const history = state.chatHistory.concat([{ role: 'user', content: text }]);
  const row = addMsg('assistant', '');
  const bubble = row.querySelector('.msg-bubble');
  bubble.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
  const ctrl = new AbortController();
  state.chatAbort = ctrl;
  const t0 = performance.now();
  try {
    if (stream) {
      const res = await fetch(state.baseUrl + '/v1/chat/completions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + state.apiKey },
        body: JSON.stringify({ model, stream: true, messages: history }),
        signal: ctrl.signal
      });
      if (!res.ok) throw new Error(parseErr(await res.text(), res.status));
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      let acc = '';
      bubble.textContent = '';
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n\n')) >= 0) {
          const chunk = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          for (const line of chunk.split('\n')) {
            if (!line.startsWith('data: ')) continue;
            const payload = line.slice(6).trim();
            if (payload === '[DONE]') continue;
            try {
              const obj = JSON.parse(payload);
              const delta = obj.choices && obj.choices[0] && obj.choices[0].delta && obj.choices[0].delta.content;
              if (delta) {
                acc += delta;
                bubble.textContent = acc;
                scrollChat();
              }
            } catch (e) { /* partial json, ignore */ }
          }
        }
      }
      if (!acc) bubble.textContent = '（dot 未返回内容）';
      state.chatHistory = history.concat([{ role: 'assistant', content: acc }]);
    } else {
      const data = await api('/v1/chat/completions', {
        method: 'POST',
        timeout: 180000,
        body: { model, stream: false, messages: history }
      });
      const content = data.choices && data.choices[0] && data.choices[0].message
        ? data.choices[0].message.content : '';
      bubble.textContent = content || '（dot 未返回内容）';
      state.chatHistory = history.concat([{ role: 'assistant', content }]);
    }
    appendMeta(bubble, `${model} · ${Math.round(performance.now() - t0)} ms`);
  } catch (err) {
    if (err.name === 'AbortError') bubble.textContent = '（已停止）';
    else bubble.textContent = '请求失败：' + (err.message || err);
  } finally {
    state.chatBusy = false;
    state.chatAbort = null;
    setChatBusyUI(false);
    scrollChat();
  }
}

/* ---------- 设置 ---------- */
function bindSettings() {
  $('#setReload').onclick = async () => {
    await loadConfig();
    renderSettings();
    toast('已重新载入配置', 'success');
  };
  $('#setSave').onclick = async () => {
    const cfg = Object.assign({}, state.config);
    cfg.upstream = $('#cfgUpstream').value.trim();
    cfg.room = $('#cfgRoom').value.trim();
    cfg.account_id = $('#cfgAccount').value.trim();
    cfg.device_id = $('#cfgDevice').value.trim();
    cfg.proxy = $('#cfgProxy').value.trim();
    cfg.api_key = $('#cfgApiKey').value.trim();
    cfg.default_wait_seconds = parseInt($('#cfgWait').value, 10) || 90;
    cfg.quiet_seconds = parseInt($('#cfgQuiet').value, 10) || 4;
    cfg.max_steps = parseInt($('#cfgSteps').value, 10) || 0;
    cfg.agent_wait_seconds = parseInt($('#cfgAgentWait').value, 10) || 60;
    cfg.max_read_bytes = parseInt($('#cfgMaxRead').value, 10) || 131072;
    cfg.max_write_bytes = parseInt($('#cfgMaxWrite').value, 10) || 1048576;
    cfg.allow_roots = $('#cfgRoots').value.split('\n').map((s) => s.trim()).filter(Boolean);
    cfg.backend_model = $('#cfgBackendModel').value.trim();
    const py = $('#cfgPython').value.trim();
    if (py) cfg.python = py; else delete cfg.python;
    const r = await window.desktop.cfg.save(cfg);
    if (r.ok) {
      state.config = cfg;
      state.apiKey = cfg.api_key || '';
      renderConfigBits();
      toast('配置已保存，重启网关后生效', 'success');
    } else {
      toast('保存失败：' + (r.error || '未知错误'), 'error');
    }
  };
  $('#credImport').onclick = async () => {
    const input = $('#credInput');
    const credential = input.value.trim();
    if (!credential) return toast('请先粘贴 accessToken 或 Cookie', 'error');
    const btn = $('#credImport');
    const status = $('#credStatus');
    btn.disabled = true;
    status.textContent = '正在校验凭证并拉取上游配置…';
    try {
      const r = await api('/v1/auth/import', { method: 'POST', timeout: 120000, body: { credential } });
      const { config, paths } = await window.desktop.cfg.read();
      state.config = config || {};
      state.paths = paths || {};
      state.apiKey = state.config.api_key || '';
      renderSettings();
      renderConfigBits();
      refreshOverview();
      const exp = r.token_exp
        ? new Date(r.token_exp * 1000).toLocaleString('zh-CN', { hour12: false }) : '—';
      let txt = '已同步 ' + (r.email || r.user_id || '—')
        + ' · 套餐 ' + (r.plan || r.aeon_plan || '—')
        + ' · 账号 ' + (r.account_id || '—')
        + ' · 房间 ' + (r.room || '—')
        + ' · 模型 ' + (r.models || []).length
        + ' · Token 至 ' + exp;
      if (r.aeon_error) txt += ' · aeon 通道异常: ' + r.aeon_error;
      status.textContent = txt;
      input.value = '';
      toast('凭证已导入，配置已同步', 'success');
    } catch (e) {
      status.textContent = '导入失败：' + (e.message || e);
      toast('凭证导入失败', 'error');
    } finally {
      btn.disabled = false;
    }
  };
}

function renderSettings() {
  const c = state.config || {};
  $('#cfgUpstream').value = c.upstream || '';
  $('#cfgRoom').value = c.room || '';
  $('#cfgAccount').value = c.account_id || '';
  $('#cfgDevice').value = c.device_id || '';
  $('#cfgProxy').value = c.proxy || '';
  $('#cfgApiKey').value = c.api_key || '';
  $('#cfgWait').value = c.default_wait_seconds != null ? c.default_wait_seconds : 90;
  $('#cfgQuiet').value = c.quiet_seconds != null ? c.quiet_seconds : 4;
  $('#cfgSteps').value = c.max_steps != null ? c.max_steps : 0;
  $('#cfgAgentWait').value = c.agent_wait_seconds != null ? c.agent_wait_seconds : 45;
  $('#cfgMaxRead').value = c.max_read_bytes != null ? c.max_read_bytes : 131072;
  $('#cfgMaxWrite').value = c.max_write_bytes != null ? c.max_write_bytes : 1048576;
  $('#cfgRoots').value = (c.allow_roots || []).join('\n');
  $('#cfgPython').value = c.python || '';
  $('#cfgBackendModel').value = c.backend_model || '';
}

/* ---------- 日志 ---------- */
function bindLogs() {
  $('#logRefresh').onclick = () => refreshLogs();
  $('#logCopy').onclick = () => copyText($('#logBox').textContent);
  $('#logAuto').onchange = () => {
    if (state.logTimer) clearInterval(state.logTimer);
    state.logTimer = null;
    if ($('#logAuto').checked) state.logTimer = setInterval(refreshLogs, 2000);
  };
  state.logTimer = setInterval(() => {
    if ($('#page-logs').classList.contains('active') && $('#logAuto').checked) refreshLogs();
  }, 2000);
}

async function refreshLogs() {
  const box = $('#logBox');
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 40;
  const text = await window.desktop.log.tail(40000);
  box.textContent = text || '（暂无日志）';
  if (atBottom) box.scrollTop = box.scrollHeight;
}

document.addEventListener('DOMContentLoaded', init);
