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
  // 写/读系统剪贴板（file:// 与沙箱下 navigator.clipboard 受限，统一走主进程）
  copyText: (text: string): Promise<boolean> => ipcRenderer.invoke('mutark:copy-text', text),
  readText: (): Promise<string> => ipcRenderer.invoke('mutark:read-text'),
  pickShellFile: (title?: string): Promise<string | null> =>
    ipcRenderer.invoke('mutark:pick-shell-file', title),
  terminal: {
    spawn: (input: {
      requestId?: string
      cols?: number
      rows?: number
      cwd?: string
      profile?: string
      mode?: 'shell' | 'cli'
      cliArgs?: string[]
    }) => ipcRenderer.invoke('mutark:terminal-spawn', input),
    write: (sessionId: number, data: string): Promise<void> =>
      ipcRenderer.invoke('mutark:terminal-write', { sessionId, data }),
    resize: (sessionId: number, cols: number, rows: number): Promise<void> =>
      ipcRenderer.invoke('mutark:terminal-resize', { sessionId, cols, rows }),
    kill: (sessionId: number): Promise<void> =>
      ipcRenderer.invoke('mutark:terminal-kill', { sessionId }),
    getConfig: () => ipcRenderer.invoke('mutark:terminal-get-config'),
    setConfig: (patch: Record<string, unknown>) =>
      ipcRenderer.invoke('mutark:terminal-set-config', patch),
    listShells: () => ipcRenderer.invoke('mutark:terminal-list-shells'),
    onOutput: (
      cb: (payload: { requestId?: string; sessionId: number; data: string }) => void,
    ): (() => void) => {
      const listener = (
        _e: unknown,
        payload: { requestId?: string; sessionId: number; data: string },
      ) => cb(payload)
      ipcRenderer.on('mutark:terminal-output', listener)
      return () => ipcRenderer.removeListener('mutark:terminal-output', listener)
    },
    onExit: (
      cb: (payload: { requestId?: string; sessionId: number; code: number; signal: string | null }) => void,
    ): (() => void) => {
      const listener = (
        _e: unknown,
        payload: { requestId?: string; sessionId: number; code: number; signal: string | null },
      ) => cb(payload)
      ipcRenderer.on('mutark:terminal-exit', listener)
      return () => ipcRenderer.removeListener('mutark:terminal-exit', listener)
    },
  },
  cli: {
    getStatus: () => ipcRenderer.invoke('mutark:cli-status'),
    installToPath: () => ipcRenderer.invoke('mutark:cli-install-path'),
    uninstallFromPath: () => ipcRenderer.invoke('mutark:cli-uninstall-path'),
    refreshShims: () => ipcRenderer.invoke('mutark:cli-refresh-shims'),
  },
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
  focusWebContents: (): Promise<void> => ipcRenderer.invoke('mutark:focus-webcontents'),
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
