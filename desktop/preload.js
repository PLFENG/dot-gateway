'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('desktop', {
  win: {
    min: () => ipcRenderer.send('win:min'),
    max: () => ipcRenderer.send('win:max'),
    close: () => ipcRenderer.send('win:close'),
    isMax: () => ipcRenderer.invoke('win:isMax'),
    onMaximized: (cb) => ipcRenderer.on('win:maximized', (e, v) => cb(v))
  },
  gw: {
    status: () => ipcRenderer.invoke('gw:status'),
    start: () => ipcRenderer.invoke('gw:start'),
    stop: () => ipcRenderer.invoke('gw:stop'),
    restart: () => ipcRenderer.invoke('gw:restart'),
    onStatus: (cb) => ipcRenderer.on('gw:status', (e, s) => cb(s))
  },
  cfg: {
    read: () => ipcRenderer.invoke('cfg:read'),
    save: (cfg) => ipcRenderer.invoke('cfg:save', cfg)
  },
  log: {
    tail: (bytes) => ipcRenderer.invoke('log:tail', bytes)
  },
  app: {
    quit: () => ipcRenderer.invoke('app:quit'),
    info: () => ipcRenderer.invoke('app:info'),
    openPath: (p) => ipcRenderer.invoke('shell:openPath', p),
    onToast: (cb) => ipcRenderer.on('app:toast', (e, t) => cb(t))
  }
});
