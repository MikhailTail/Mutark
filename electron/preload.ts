/**
 * Preload —— 向 renderer 暴露最小能力（contextBridge）
 *
 * 只暴露 runtime 基址查询，renderer 用它拼出 REST / WS 地址。
 */

import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('mutarkHost', {
  getRuntimeUrl: (): Promise<string> => ipcRenderer.invoke('mutark:runtime-url'),
  getHome: (): Promise<string> => ipcRenderer.invoke('mutark:home'),
  pickDir: (): Promise<string | null> => ipcRenderer.invoke('mutark:pick-dir'),
  openDir: (dir: string): Promise<boolean> => ipcRenderer.invoke('mutark:open-dir', dir),
  openExternal: (url: string): Promise<boolean> => ipcRenderer.invoke('mutark:open-external', url),
  getVersion: (): Promise<string> => ipcRenderer.invoke('mutark:version'),
  getCloseAction: (): Promise<'tray' | 'quit'> => ipcRenderer.invoke('mutark:get-close-action'),
  setCloseAction: (action: 'tray' | 'quit'): Promise<boolean> =>
    ipcRenderer.invoke('mutark:set-close-action', action),
  // 自绘窗口控制
  winMinimize: (): Promise<void> => ipcRenderer.invoke('mutark:win-minimize'),
  winToggleMaximize: (): Promise<boolean> => ipcRenderer.invoke('mutark:win-toggle-maximize'),
  winClose: (): Promise<void> => ipcRenderer.invoke('mutark:win-close'),
  winIsMaximized: (): Promise<boolean> => ipcRenderer.invoke('mutark:win-is-maximized'),
  onMaximizeChange: (cb: (maximized: boolean) => void): (() => void) => {
    const listener = (_e: unknown, maximized: boolean) => cb(maximized)
    ipcRenderer.on('mutark:win-maximized-changed', listener)
    return () => ipcRenderer.removeListener('mutark:win-maximized-changed', listener)
  },
})
