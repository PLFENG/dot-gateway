'use strict';

const { app, BrowserWindow, Tray, Menu, ipcMain, nativeImage, shell } = require('electron');
const path = require('path');
const fs = require('fs');
const http = require('http');
const { spawn, execFile } = require('child_process');

const ANALYSIS_DIR = path.join(__dirname, '..');
const CONFIG_PATH = path.join(ANALYSIS_DIR, 'gateway_config.json');
const LOG_PATH = path.join(ANALYSIS_DIR, 'gateway.log');
const ICON_PATH = path.join(__dirname, 'assets', 'icon.png');
const TRAY_ICON_PATH = path.join(__dirname, 'assets', 'tray32.png');

const BUNDLED_PYTHON = path.join(ANALYSIS_DIR, 'runtime', 'python', 'python.exe');
const PYTHON_CANDIDATES = [
  BUNDLED_PYTHON,
  'C:\\Users\\Administrator\\AppData\\Local\\Programs\\Python\\Python311\\python.exe',
  'python.exe',
  'python'
];

let win = null;
let tray = null;
let gwProc = null;
let quitting = false;
let pollTimer = null;
let externalPidTried = false;
let status = { state: 'stopped', external: false, pid: null, since: null, health: null, error: null };

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function loadConfig() {
  try {
    return JSON.parse(fs.readFileSync(CONFIG_PATH, 'utf8'));
  } catch (e) {
    return {};
  }
}

function saveConfig(cfg) {
  fs.writeFileSync(CONFIG_PATH, JSON.stringify(cfg, null, 2) + '\n', 'utf8');
}

function configPort() {
  const listen = loadConfig().listen || '127.0.0.1:8765';
  const port = parseInt(String(listen).split(':').pop(), 10);
  return Number.isFinite(port) ? port : 8765;
}

function checkHealth(timeout = 1500) {
  return new Promise((resolve) => {
    const req = http.get(
      { host: '127.0.0.1', port: configPort(), path: '/v1/health', timeout },
      (res) => {
        let body = '';
        res.on('data', (x) => (body += x));
        res.on('end', () => {
          try {
            const data = JSON.parse(body);
            resolve({ ok: res.statusCode === 200 && data.ok !== false, data });
          } catch (e) {
            resolve({ ok: false, data: null });
          }
        });
      }
    );
    req.on('timeout', () => { req.destroy(); resolve({ ok: false, data: null }); });
    req.on('error', () => resolve({ ok: false, data: null }));
  });
}

function pickPython() {
  const list = [loadConfig().python, ...PYTHON_CANDIDATES].filter(Boolean);
  for (const p of list) {
    if (!p.includes('\\') && !p.includes('/')) return p;
    if (fs.existsSync(p)) return p;
  }
  return 'python';
}

function killTree(pid) {
  return new Promise((resolve) => {
    execFile('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true }, () => resolve());
  });
}

function findGatewayPid() {
  const port = configPort();
  const cmd =
    `$c = Get-NetTCPConnection -LocalPort ${port} -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; ` +
    'if ($c) { $p = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $c.OwningProcess); ' +
    "if ($p -and $p.CommandLine -like '*dot_agent_gateway.py*') { $c.OwningProcess } }";
  return new Promise((resolve) => {
    execFile('powershell', ['-NoProfile', '-Command', cmd], { windowsHide: true }, (err, out) => {
      const pid = parseInt(String(out || '').trim(), 10);
      resolve(Number.isFinite(pid) ? pid : null);
    });
  });
}

function toast(text, type = 'info') {
  if (win && !win.isDestroyed()) {
    win.webContents.send('app:toast', { text, type });
  }
}

function setStatus(patch) {
  status = Object.assign({}, status, patch, { updated: Date.now() });
  if (win && !win.isDestroyed()) win.webContents.send('gw:status', status);
  updateTray();
}

async function startGateway() {
  const h = await checkHealth();
  if (h.ok) {
    setStatus({ state: 'running', external: !gwProc, pid: gwProc ? gwProc.pid : status.pid, health: h.data, error: null });
    return { ok: true, external: !gwProc };
  }
  if (gwProc) return { ok: false, error: '网关正在启动中，请稍候' };
  const py = pickPython();
  let out = null;
  try {
    out = fs.createWriteStream(LOG_PATH, { flags: 'a' });
    out.write(`\n===== ${new Date().toLocaleString('zh-CN')} 桌面端启动网关 =====\n`);
  } catch (e) { out = null; }
  let proc;
  try {
    proc = spawn(py, ['dot_agent_gateway.py'], {
      cwd: ANALYSIS_DIR,
      env: Object.assign({}, process.env, { PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' }),
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe']
    });
  } catch (e) {
    setStatus({ state: 'error', error: '无法启动 Python: ' + e.message });
    return { ok: false, error: e.message };
  }
  gwProc = proc;
  if (out) {
    proc.stdout.pipe(out, { end: false });
    proc.stderr.pipe(out, { end: false });
  }
  proc.on('error', (err) => { if (out) out.write(`[spawn error] ${err.message}\n`); });
  proc.on('exit', (code) => {
    if (gwProc === proc) gwProc = null;
    setStatus({ state: 'stopped', external: false, pid: null, health: null, error: code ? `进程退出 (code ${code})` : null });
  });
  setStatus({ state: 'starting', external: false, pid: proc.pid, error: null });
  for (let i = 0; i < 40; i++) {
    await sleep(500);
    if (!gwProc) return { ok: false, error: status.error || '进程启动失败，请查看日志' };
    const hh = await checkHealth(1200);
    if (hh.ok) {
      setStatus({ state: 'running', external: false, pid: proc.pid, since: Date.now(), health: hh.data, error: null });
      return { ok: true };
    }
  }
  return { ok: false, error: '启动超时，请查看日志' };
}

async function stopGateway() {
  let pid = gwProc ? gwProc.pid : await findGatewayPid();
  if (pid) {
    await killTree(pid);
    if (gwProc && gwProc.pid === pid) gwProc = null;
  }
  await sleep(900);
  const h = await checkHealth(1200);
  setStatus({
    state: h.ok ? 'running' : 'stopped',
    external: h.ok,
    pid: h.ok ? await findGatewayPid() : null,
    health: h.data || null,
    error: null,
    since: h.ok ? status.since : null
  });
  return { ok: !h.ok };
}

async function restartGateway() {
  await stopGateway();
  await sleep(400);
  return startGateway();
}

function updateTray() {
  if (!tray) return;
  const running = status.state === 'running';
  const starting = status.state === 'starting';
  const label = running
    ? `运行中${status.external ? '（外部进程）' : ''}${status.pid ? ' · PID ' + status.pid : ''}`
    : starting
      ? '启动中…'
      : '已停止';
  const menu = Menu.buildFromTemplate([
    { label: 'Dot Gateway · ' + label, enabled: false },
    { type: 'separator' },
    { label: '显示主界面', click: showWin },
    {
      label: '启动网关',
      enabled: !running && !starting,
      click: () => startGateway().then((r) => { if (!r.ok) { showWin(); toast(r.error || '启动失败', 'error'); } })
    },
    {
      label: '重启网关',
      enabled: running,
      click: () => restartGateway().then((r) => { if (!r.ok) { showWin(); toast(r.error || '重启失败', 'error'); } })
    },
    {
      label: '停止网关',
      enabled: running || starting,
      click: () => stopGateway()
    },
    { type: 'separator' },
    { label: '退出', click: quitApp }
  ]);
  tray.setContextMenu(menu);
  tray.setToolTip('Dot Gateway · ' + label);
}

function showWin() {
  if (!win || win.isDestroyed()) {
    createWindow();
    return;
  }
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function quitApp() {
  quitting = true;
  app.quit();
}

function createWindow() {
  win = new BrowserWindow({
    width: 1280,
    height: 830,
    minWidth: 1020,
    minHeight: 660,
    frame: false,
    show: false,
    backgroundColor: '#0b0e14',
    icon: ICON_PATH,
    title: 'Dot Gateway',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false
    }
  });
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  win.once('ready-to-show', () => win.show());
  win.on('maximize', () => win.webContents.send('win:maximized', true));
  win.on('unmaximize', () => win.webContents.send('win:maximized', false));
  win.on('close', (e) => {
    if (!quitting) {
      e.preventDefault();
      win.hide();
    }
  });
  win.on('closed', () => { win = null; });
}

function createTray() {
  let img = nativeImage.createFromPath(TRAY_ICON_PATH);
  if (img.isEmpty()) img = nativeImage.createFromPath(ICON_PATH).resize({ width: 16, height: 16 });
  tray = new Tray(img);
  tray.on('double-click', showWin);
  tray.on('click', () => {
    if (!win || !win.isVisible()) showWin();
  });
  updateTray();
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    const h = await checkHealth(1500);
    if (h.ok) {
      setStatus({
        state: 'running',
        external: !gwProc,
        pid: gwProc ? gwProc.pid : status.pid,
        health: h.data,
        error: null,
        since: status.state === 'running' ? status.since : Date.now()
      });
      if (!gwProc && !externalPidTried) {
        externalPidTried = true;
        findGatewayPid().then((pid) => { if (pid) setStatus({ pid }); });
      }
    } else if (gwProc) {
      if (status.state !== 'starting') setStatus({ state: 'starting', health: null, external: false, pid: gwProc.pid });
    } else if (status.state !== 'stopped') {
      setStatus({ state: 'stopped', external: false, pid: null, health: null });
    }
  }, 3000);
}

// ---------- IPC ----------
ipcMain.on('win:min', () => win && win.minimize());
ipcMain.on('win:max', () => { if (win) win.isMaximized() ? win.unmaximize() : win.maximize(); });
ipcMain.on('win:close', () => win && win.hide());
ipcMain.handle('win:isMax', () => !!win && win.isMaximized());
ipcMain.handle('gw:status', () => status);
ipcMain.handle('gw:start', () => startGateway());
ipcMain.handle('gw:stop', () => stopGateway());
ipcMain.handle('gw:restart', () => restartGateway());
ipcMain.handle('cfg:read', () => ({ config: loadConfig(), paths: { analysis: ANALYSIS_DIR, config: CONFIG_PATH, log: LOG_PATH } }));
ipcMain.handle('cfg:save', (e, cfg) => {
  try { saveConfig(cfg); return { ok: true }; }
  catch (err) { return { ok: false, error: err.message }; }
});
ipcMain.handle('log:tail', (e, bytes) => {
  try {
    const st = fs.statSync(LOG_PATH);
    const n = Math.min(bytes || 24000, st.size);
    const fd = fs.openSync(LOG_PATH, 'r');
    const buf = Buffer.alloc(n);
    fs.readSync(fd, buf, 0, n, st.size - n);
    fs.closeSync(fd);
    return buf.toString('utf8');
  } catch (err) {
    return '（暂无日志）';
  }
});
ipcMain.handle('shell:openPath', (e, p) => shell.openPath(p));
ipcMain.handle('app:info', () => ({ version: app.getVersion(), electron: process.versions.electron, analysis: ANALYSIS_DIR }));
ipcMain.handle('app:quit', () => quitApp());

// ---------- lifecycle ----------
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', showWin);
  app.whenReady().then(async () => {
    app.setAppUserModelId('com.workbuddy.dotgateway');
    createWindow();
    createTray();
    const h = await checkHealth();
    setStatus({
      state: h.ok ? 'running' : 'stopped',
      external: h.ok,
      pid: null,
      health: h.data || null,
      since: h.ok ? Date.now() : null,
      error: null
    });
    if (h.ok) findGatewayPid().then((pid) => { if (pid) setStatus({ pid }); });
    else startGateway().catch(() => {});
    startPolling();
  });
  app.on('window-all-closed', () => { /* stay in tray */ });
  app.on('before-quit', () => {
    quitting = true;
    if (pollTimer) clearInterval(pollTimer);
    if (gwProc) {
      try { execFile('taskkill', ['/PID', String(gwProc.pid), '/T', '/F']); } catch (e) { /* ignore */ }
    }
  });
}
