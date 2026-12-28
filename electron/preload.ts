/**
 * Preload —— 向 renderer 暴露最小能力（contextBridge）
 *
 * 只暴露 runtime 基址与鉴权 token 查询，renderer 用它们拼出 REST / WS 地址。
 */

import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('mutarkHost', {
  getRuntimeUrl: (): Promise<string> => ipcRenderer.invoke('mutark:runtime-url'),
  getRuntimeToken: (): Promise<string> => ipcRenderer.invoke('mutark:runtime-token'),
  getHome: (): Promise<string> => ipcRenderer.invoke('mutark:home'),
  pickDir: (): Promise<string | null> => ipcRenderer.invoke('mutark:pick-dir'),
  openDir: (dir: string): Promise<boolean> => ipcRenderer.invoke('mutark:open-dir', dir),
  openExternal: (url: string): Promise<boolean> => ipcRenderer.invoke('mutark:open-external', url),
  // 写系统剪贴板（file:// 下 navigator.clipboard 被拒，统一走主进程）
  copyText: (text: string): Promise<boolean> => ipcRenderer.invoke('mutark:copy-text', text),
  getVersion: (): Promise<string> => ipcRenderer.invoke('mutark:version'),
  getCloseAction: (): Promise<'tray' | 'quit'> => ipcRenderer.invoke('mutark:get-close-action'),
  setCloseAction: (action: 'tray' | 'quit'): Promise<boolean> =>
    ipcRenderer.invoke('mutark:set-close-action', action),
  loadProviderSecrets: (): Promise<Record<string, string> | null> =>
    ipcRenderer.invoke('mutark:load-provider-secrets'),
  saveProviderSecrets: (secrets: Record<string, string>): Promise<boolean> =>
    ipcRenderer.invoke('mutark:save-provider-secrets', secrets),
  publicAccess: {
    getStatus: () => ipcRenderer.invoke('mutark:public-access-status'),
    configure: (config: unknown) => ipcRenderer.invoke('mutark:public-access-configure', config),
    start: (consentVersion: number) => ipcRenderer.invoke('mutark:public-access-start', consentVersion),
    stop: () => ipcRenderer.invoke('mutark:public-access-stop'),
    setAutoStart: (enabled: boolean) => ipcRenderer.invoke('mutark:public-access-set-auto-start', enabled),
    setKeepAwake: (enabled: boolean) => ipcRenderer.invoke('mutark:public-access-set-keep-awake', enabled),
  },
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
  onRuntimeRestarted: (cb: (baseUrl: string) => void): (() => void) => {
    const listener = (_e: unknown, baseUrl: string) => cb(baseUrl)
    ipcRenderer.on('mutark:runtime-restarted', listener)
    return () => ipcRenderer.removeListener('mutark:runtime-restarted', listener)
  },
  onRuntimeDown: (cb: () => void): (() => void) => {
    const listener = () => cb()
    ipcRenderer.on('mutark:runtime-down', listener)
    return () => ipcRenderer.removeListener('mutark:runtime-down', listener)
  },
})
