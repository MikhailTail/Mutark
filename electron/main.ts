/**
 * Mutark Electron Host —— 主进程
 *
 * 职责：
 *   - 创建窗口（sandbox + contextIsolation）
 *   - 启动 Runtime Server（Bun 子进程，随机端口）
 *   - 通过 preload 把 runtime 的 baseUrl 暴露给 renderer
 *
 * 与 cc-haha 相同思想：agent 逻辑不在 renderer/main 跑，而在独立 runtime 进程；
 * Electron host 只负责窗口与生命周期。
 */

import { app, BrowserWindow, ipcMain, dialog, shell, Menu, Tray, nativeImage, clipboard, protocol, net, session, safeStorage, powerMonitor, powerSaveBlocker, type WebFrameMain } from 'electron'
import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { join, resolve, sep } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { existsSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { randomBytes, randomUUID } from 'node:crypto'
import { extractAppOrigin, isTrustedAppUrl, MUTARK_APP_ORIGIN } from './origin'
import { PublicAccessManager, readPublicAccessControlResponse } from './services/publicAccess'
import type { DesktopPublicAccessConfiguration } from './services/publicAccessConfiguration'
import {
  ElectronTerminalService,
  type TerminalConfigPatch,
  type TerminalSpawnInput,
} from './services/terminal'
import {
  ensureCliShims,
  getCliPathStatus,
  installCliToUserPath,
  resolveCliTarget,
  uninstallCliFromUserPath,
  type CliTargetSpec,
} from './services/cliShim'

const __dirname = fileURLToPath(new URL('.', import.meta.url))

protocol.registerSchemesAsPrivileged([
  {
    scheme: 'mutark',
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: true,
      corsEnabled: true,
      stream: true,
    },
  },
])

let runtimeProc: ChildProcess | null = null
let runtimeBaseUrl = ''
/** 本进程启动时生成的 runtime 鉴权 token，经 preload 暴露给 renderer */
let runtimeToken = ''
let mainWindow: BrowserWindow | null = null
let tray: Tray | null = null
/** Cloudflare 外出连接状态机（Electron 主进程持有，负责隧道进程、防休眠与休眠唤醒恢复） */
let publicAccessManager: PublicAccessManager | null = null
/** 内置交互式终端 PTY 服务（Electron 主进程持有 node-pty） */
let terminalService: ElectronTerminalService | null = null
/** 真正退出时置位，让窗口 close 放行 */
let isQuitting = false
/** 首次升级从旧 file:// 源迁移 localStorage 期间，防止临时隐藏窗口关闭触发 window-all-closed 退出应用 */
let isMigrating = false
/** runtime 异常退出后的自动重启次数（正常退出/主动杀死不计入） */
let runtimeRestarts = 0
const MAX_RUNTIME_RESTARTS = 3

/** 当前允许承载主窗口的受信任应用源 */
function getTrustedAppOrigin(): string {
  if (process.env.MUTARK_DEV_URL) {
    const devOrigin = extractAppOrigin(process.env.MUTARK_DEV_URL)
    if (devOrigin && devOrigin !== 'null') return devOrigin
  }
  return MUTARK_APP_ORIGIN
}

/** 校验 IPC 调用方确实来自主窗口顶层受信任应用帧，拒绝 iframe / <webview> 越权调用 */
function isTrustedSenderFrame(frame: WebFrameMain | null): boolean {
  if (!frame || !mainWindow || mainWindow.isDestroyed()) return false
  if (frame !== mainWindow.webContents.mainFrame) return false
  return isTrustedAppUrl(frame.url, getTrustedAppOrigin())
}

/** 校验是否为合法的本机已存在目录（禁止传 .exe/.bat/.lnk 或 UNC 路径给 shell.openPath） */
function isSafeLocalDirectory(dir: unknown): dir is string {
  if (typeof dir !== 'string') return false
  const trimmed = dir.trim()
  if (!trimmed || trimmed.includes('\0')) return false
  if (trimmed.startsWith('\\\\') || trimmed.startsWith('//')) return false
  try {
    return statSync(trimmed).isDirectory()
  } catch {
    return false
  }
}

/** 仅允许 http/https 外部链接 */
function isSafeExternalHttpUrl(raw: unknown): raw is string {
  if (typeof raw !== 'string') return false
  try {
    const u = new URL(raw)
    return u.protocol === 'http:' || u.protocol === 'https:'
  } catch {
    return false
  }
}

/** 强制把 Win32/OS 键盘焦点归还给主窗口 WebContents（修复原生对话框/托盘还原/<webview> 后点击输入框无法打字） */
function focusMainWebContents(): void {
  if (!mainWindow || mainWindow.isDestroyed()) return
  if (!mainWindow.isFocused()) mainWindow.focus()
  mainWindow.webContents.focus()
}

/** 显示并聚焦主窗口（若无窗口则新建）；托盘点击与二次启动共用 */
function showMainWindow(): void {
  if (!mainWindow || mainWindow.isDestroyed()) {
    mainWindow = null
    void createWindow().then(() => {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.show()
        focusMainWebContents()
      }
    })
    return
  }
  if (mainWindow.isMinimized()) mainWindow.restore()
  mainWindow.show()
  focusMainWebContents()
}

// 单实例：再次启动时（如双击桌面快捷方式）聚焦已有窗口，而不是新开一个进程
const gotLock = app.requestSingleInstanceLock()
if (!gotLock) {
  app.quit()
} else {
  app.on('second-instance', () => {
    showMainWindow()
  })
}

/** 解析 bun 可执行文件（快捷方式启动时可能不在 PATH 中） */
function resolveBun(): string {
  if (process.env.MUTARK_BUN && existsSync(process.env.MUTARK_BUN)) return process.env.MUTARK_BUN
  const candidates = [
    join(homedir(), '.bun', 'bin', process.platform === 'win32' ? 'bun.exe' : 'bun'),
    'C:/Users/' + (process.env.USERNAME ?? '') + '/.bun/bin/bun.exe',
  ]
  for (const c of candidates) if (existsSync(c)) return c
  return 'bun' // 回退到 PATH
}

function getCliTarget(): CliTargetSpec {
  return resolveCliTarget({
    isPackaged: app.isPackaged,
    resourcesPath: process.resourcesPath,
    appPath: app.getAppPath(),
    bunExecutable: app.isPackaged ? undefined : resolveBun(),
  })
}

function getTerminalService(): ElectronTerminalService {
  if (terminalService) return terminalService
  terminalService = new ElectronTerminalService({
    nodePtySourceDir: app.isPackaged
      ? join(process.resourcesPath, 'app.asar.unpacked', 'node_modules', 'node-pty')
      : undefined,
    nodePtyCacheDir: join(
      app.getPath('userData'),
      'native',
      `node-pty-${process.platform}-${process.arch}-${app.getVersion()}`,
    ),
    cliTarget: getCliTarget(),
  })
  return terminalService
}

function getPublicAccessManager(): PublicAccessManager {
  if (publicAccessManager) return publicAccessManager
  publicAccessManager = new PublicAccessManager({
    directory: app.getPath('userData'),
    resourcesPath: process.resourcesPath,
    appPath: app.getAppPath(),
    powerSaveBlocker,
    backend: {
      async request<T>(route: string, method: string, body?: unknown): Promise<T> {
        if (!runtimeBaseUrl) throw new Error('Runtime server unavailable')
        const url = `${runtimeBaseUrl}/api/public-access${route}`
        const res = await fetch(url, {
          method,
          headers: {
            Authorization: `Bearer ${runtimeToken}`,
            ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
          },
          body: body !== undefined ? JSON.stringify(body) : undefined,
        })
        return readPublicAccessControlResponse<T>(res)
      },
    },
  })
  return publicAccessManager
}

/** 启动 runtime server，返回其 http 基址 */
function startRuntime(): Promise<string> {
  return new Promise((resolve, reject) => {
    const port = 0 // 让系统分配
    const env = {
      ...process.env,
      MUTARK_PORT: String(port),
      MUTARK_HOST: '127.0.0.1',
      MUTARK_TOKEN: runtimeToken,
      // H5 静态资源目录（打包态放在 extraResources/h5-dist 真实目录，避免独立 mutark-runtime.exe 无法读取 app.asar；开发态复用 desktop/dist）
      MUTARK_H5_DIST_DIR: app.isPackaged
        ? join(process.resourcesPath, 'h5-dist')
        : resolve(app.getAppPath(), 'desktop', 'dist'),
      // 打包态资源目录（供 runtime 内 IM 适配器定位随包 cloudflared 等工具）
      MUTARK_RESOURCES_PATH: app.isPackaged ? process.resourcesPath : '',
      // dev 时渲染进程来自 Vite dev server；否则通过受信任自定义协议 mutark://app 加载（禁止放行 Origin: null）
      MUTARK_ALLOWED_ORIGINS: process.env.MUTARK_DEV_URL
        ? new URL(process.env.MUTARK_DEV_URL).origin
        : MUTARK_APP_ORIGIN,
      // 打包态无系统 node 时供内置 MCP 插件与离线语音识别回退使用（优先随包 node.exe，否则 Electron 自身）
      MUTARK_NODE_EXEC: (() => {
        const bundled = join(process.resourcesPath, process.platform === 'win32' ? 'node.exe' : 'node')
        return existsSync(bundled) ? bundled : process.execPath
      })(),
    }

    // 打包态：运行随包附带的独立 runtime exe（无需系统 bun、不含源码）
    // 开发态：用系统 bun 直接跑 TS 源码，便于调试
    let proc: ChildProcess
    if (app.isPackaged) {
      const exe = join(
        process.resourcesPath,
        process.platform === 'win32' ? 'mutark-runtime.exe' : 'mutark-runtime',
      )
      console.log('[mutark] spawning packaged runtime:', exe)
      proc = spawn(exe, [], { env, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true })
    } else {
      const bunPath = resolveBun()
      const bunDir = bunPath !== 'bun' ? bunPath.replace(/[\\/][^\\/]+$/, '') : ''
      if (bunDir) env.PATH = `${bunDir}${process.platform === 'win32' ? ';' : ':'}${process.env.PATH ?? ''}`
      const script = join(app.getAppPath(), 'src', 'runtime', 'server', 'index.ts')
      console.log('[mutark] using bun:', bunPath)
      proc = spawn(bunPath, ['run', script], { env, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true })
    }
    runtimeProc = proc

    let settled = false
    const startTimer = setTimeout(() => {
      if (settled) return
      settled = true
      killProcessTree(proc)
      if (runtimeProc === proc) runtimeProc = null
      reject(new Error('runtime 启动超时'))
    }, 15000)

    proc.stdout?.on('data', (chunk: Buffer) => {
      const text = chunk.toString()
      console.log('[runtime]', text.trim())
      // 只接受本机回环地址，避免被篡改的子进程输出把 UI 指向任意服务
      const m = text.match(/listening on (http:\/\/127\.0\.0\.1:\d+)/)
      if (m && !settled) {
        settled = true
        clearTimeout(startTimer)
        resolve(m[1]!)
      }
    })
    proc.stderr?.on('data', (chunk: Buffer) => {
      console.error('[runtime:err]', chunk.toString().trim())
    })
    proc.on('exit', code => {
      clearTimeout(startTimer)
      console.log('[runtime] exited', code)
      if (runtimeProc === proc) runtimeProc = null
      if (!settled) {
        settled = true
        reject(new Error(`runtime exited with ${code}`))
      } else if (!isQuitting) {
        void publicAccessManager?.serverUnavailable()
        void restartRuntime()
      }
    })
  })
}

let restartingRuntime = false

/**
 * runtime 异常退出后自动重启（退避 + 单飞防重入），并通知渲染进程重连。
 * 主动退出（isQuitting）或超过重试上限时不再重启。
 */
async function restartRuntime(): Promise<void> {
  if (restartingRuntime || isQuitting) return
  restartingRuntime = true
  try {
    runtimeRestarts++
    if (runtimeRestarts > MAX_RUNTIME_RESTARTS) {
      console.error(`[mutark] runtime 连续退出 ${runtimeRestarts} 次，停止重启`)
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('mutark:runtime-down')
      }
      return
    }
    const delay = runtimeRestarts * 1000
    console.log(`[mutark] runtime 异常退出，${delay}ms 后重启（第 ${runtimeRestarts} 次）`)
    await new Promise(r => setTimeout(r, delay))
    if (isQuitting) return
    try {
      runtimeBaseUrl = await startRuntime()
      console.log('[mutark] runtime restarted at', runtimeBaseUrl)
      void publicAccessManager?.serverChanged()
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('mutark:runtime-restarted', runtimeBaseUrl)
      }
    } catch (err) {
      console.error('[mutark] runtime 重启失败:', err)
    }
  } finally {
    restartingRuntime = false
  }
}

/** 仅对仍在运行的子进程（exitCode === null）执行进程树回收，避免 PID 复用误杀 */
function killProcessTree(proc: ChildProcess | null): void {
  if (!proc || proc.exitCode !== null || proc.signalCode !== null) return
  const pid = proc.pid
  if (!pid) return
  if (process.platform === 'win32') {
    try {
      spawnSync('taskkill', ['/pid', String(pid), '/T', '/F'], {
        stdio: 'ignore',
        timeout: 3000,
        windowsHide: true,
      })
      return
    } catch {
      /* fallback */
    }
  }
  try {
    proc.kill()
  } catch {
    /* ignore */
  }
}

/** 连同子进程树一起结束当前 runtime（Windows 上 proc.kill() 留不住 powershell 子进程） */
function killRuntimeTree(): void {
  const proc = runtimeProc
  runtimeProc = null
  killProcessTree(proc)
}

/** 窗口状态文件（记住上次退出时的位置/大小/最大化） */
function windowStatePath(): string {
  return join(app.getPath('userData'), 'window-state.json')
}

// ---------------------------------------------------------------------------
// 关闭行为设置：关闭窗口时「最小化到托盘」还是「直接退出」
// ---------------------------------------------------------------------------
type CloseAction = 'tray' | 'quit'

function closeActionPath(): string {
  return join(app.getPath('userData'), 'close-action.json')
}

function providerSecretsPath(): string {
  return join(app.getPath('userData'), 'provider-secrets.enc.json')
}

/** 读取经系统钥匙串（Windows DPAPI / macOS Keychain / Linux libsecret）加密保存的供应商 API Key */
function loadProviderSecretsVault(): Record<string, string> | null {
  if (!safeStorage.isEncryptionAvailable()) return null
  const file = providerSecretsPath()
  if (!existsSync(file)) return {}
  try {
    const raw = JSON.parse(readFileSync(file, 'utf-8')) as { entries?: Record<string, string> }
    const out: Record<string, string> = {}
    if (raw?.entries && typeof raw.entries === 'object') {
      for (const [k, enc] of Object.entries(raw.entries)) {
        if (typeof enc !== 'string' || !enc) continue
        try {
          out[k] = safeStorage.decryptString(Buffer.from(enc, 'base64'))
        } catch {
          /* 单条损坏忽略 */
        }
      }
    }
    return out
  } catch {
    return {}
  }
}

/** 将供应商 API Key 用系统 safeStorage 加密落盘，避免明文保存在 localStorage */
function saveProviderSecretsVault(secrets: unknown): boolean {
  if (!safeStorage.isEncryptionAvailable()) return false
  if (!secrets || typeof secrets !== 'object' || Array.isArray(secrets)) return false
  const entries: Record<string, string> = {}
  for (const [k, v] of Object.entries(secrets as Record<string, unknown>)) {
    if (typeof k !== 'string' || !k || typeof v !== 'string' || !v) continue
    entries[k] = safeStorage.encryptString(v).toString('base64')
  }
  const file = providerSecretsPath()
  const tmp = `${file}.${randomUUID()}.tmp`
  try {
    writeFileSync(tmp, JSON.stringify({ v: 1, entries }, null, 2) + '\n', { encoding: 'utf-8', mode: 0o600 })
    renameSync(tmp, file)
    return true
  } catch {
    try { rmSync(tmp, { force: true }) } catch { /* ignore */ }
    return false
  }
}

function loadCloseAction(): CloseAction {
  try {
    const raw = readFileSync(closeActionPath(), 'utf-8')
    const s = JSON.parse(raw) as { action?: string }
    return s.action === 'quit' ? 'quit' : 'tray'
  } catch {
    return 'tray' // 默认最小化到托盘
  }
}

function saveCloseAction(action: CloseAction): void {
  try {
    writeFileSync(closeActionPath(), JSON.stringify({ action }))
  } catch (err) {
    console.error('[mutark] 保存关闭行为失败', err)
  }
}

interface WindowState {
  width: number
  height: number
  x?: number
  y?: number
  maximized?: boolean
}

function loadWindowState(): WindowState {
  try {
    const raw = readFileSync(windowStatePath(), 'utf-8')
    const s = JSON.parse(raw) as WindowState
    if (typeof s.width === 'number' && typeof s.height === 'number') return s
  } catch {
    /* 首次或文件损坏，用默认 */
  }
  return { width: 1280, height: 800 }
}

function saveWindowState(win: BrowserWindow): void {
  try {
    const isMax = win.isMaximized()
    // 最大化时记录"还原尺寸"，否则记录当前尺寸
    const b = isMax ? win.getNormalBounds() : win.getBounds()
    const state: WindowState = { width: b.width, height: b.height, x: b.x, y: b.y, maximized: isMax }
    writeFileSync(windowStatePath(), JSON.stringify(state))
  } catch (err) {
    console.error('[mutark] 保存窗口状态失败', err)
  }
}

async function createWindow(): Promise<void> {
  const state = loadWindowState()
  mainWindow = new BrowserWindow({
    width: state.width,
    height: state.height,
    x: state.x,
    y: state.y,
    icon: join(app.getAppPath(), 'electron', 'icon.png'),
    frame: false, // 无边框：使用渲染层的自定义顶栏（产品化，不暴露 Electron 原生标题栏）
    // 与深色主题 --bg 一致，避免启动瞬间白屏闪烁（页面挂载后由 CSS 接管）
    backgroundColor: '#14161a',
    minWidth: 960,
    minHeight: 600,
    autoHideMenuBar: true,
    webPreferences: {
      preload: join(app.getAppPath(), 'dist-electron', 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      // 内置浏览器用 <webview> 标签（独立渲染进程），沙箱窗口需显式开启
      webviewTag: true,
    },
  })

  // 恢复最大化状态
  if (state.maximized) mainWindow.maximize()
  mainWindow.on('show', () => focusMainWebContents())

  // 最大化/还原状态变化 → 通知渲染层切换窗口按钮图标
  mainWindow.on('maximize', () => mainWindow?.webContents.send('mutark:win-maximized-changed', true))
  mainWindow.on('unmaximize', () => mainWindow?.webContents.send('mutark:win-maximized-changed', false))

  // 开发者工具快捷键：仅开发态允许 F12 或 Ctrl+Shift+I 打开/关闭
  if (!app.isPackaged) {
    mainWindow.webContents.on('before-input-event', (_e, input) => {
      if (input.type !== 'keyDown') return
      const isF12 = input.key === 'F12'
      const isInspect = (input.control || input.meta) && input.shift && input.key.toLowerCase() === 'i'
      if (isF12 || isInspect) {
        mainWindow?.webContents.toggleDevTools()
      }
    })
  }

  // 关闭前保存窗口状态；按设置决定「最小化到托盘」还是「退出」
  const win = mainWindow
  win.on('close', (e) => {
    saveWindowState(win)
    if (!isQuitting && loadCloseAction() === 'tray') {
      e.preventDefault()
      win.hide() // 隐藏到托盘，进程与 runtime 继续运行
    }
  })
  win.on('closed', () => {
    if (mainWindow === win) mainWindow = null
  })

  // 捕获渲染进程的加载失败与 console，便于排查白屏
  mainWindow.webContents.on('did-fail-load', (_e, code, desc, url) => {
    console.error('[mutark] did-fail-load', code, desc, url)
  })
  mainWindow.webContents.on('console-message', (_e, level, message) => {
    if (level >= 2) console.error('[renderer]', message)
  })

  const devUrl = process.env.MUTARK_DEV_URL
  if (devUrl) {
    await mainWindow.loadURL(devUrl)
  } else {
    const appUrl = `${MUTARK_APP_ORIGIN}/index.html`
    await mainWindow.loadURL(appUrl)
    console.log('[mutark] loaded', appUrl)
  }
}

// 全局 WebContents 安全加固：拦截不受控弹窗、加固 <webview> 附加配置并约束导航协议
app.on('web-contents-created', (_event, contents) => {
  contents.setWindowOpenHandler(() => ({ action: 'deny' }))

  contents.on('will-attach-webview', (event, webPreferences, params) => {
    // 仅允许主窗口挂载内置浏览器 <webview>，禁止嵌套或越权提权
    if (!mainWindow || mainWindow.isDestroyed() || contents !== mainWindow.webContents) {
      event.preventDefault()
      return
    }
    delete webPreferences.preload
    webPreferences.nodeIntegration = false
    webPreferences.contextIsolation = true
    webPreferences.sandbox = true
    webPreferences.webSecurity = true
    webPreferences.allowRunningInsecureContent = false

    const src = typeof params.src === 'string' ? params.src.trim() : ''
    if (src && src !== 'about:blank' && !isSafeExternalHttpUrl(src)) {
      event.preventDefault()
    }
  })

  contents.on('will-navigate', (event, navUrl) => {
    if (mainWindow && !mainWindow.isDestroyed() && contents === mainWindow.webContents) {
      if (!isTrustedAppUrl(navUrl, getTrustedAppOrigin())) {
        event.preventDefault()
      }
      return
    }
    if (contents.getType() === 'webview') {
      if (navUrl !== 'about:blank' && !isSafeExternalHttpUrl(navUrl)) {
        event.preventDefault()
      }
    }
  })
})

/**
 * 一次性自动迁移旧版（file:// 源）localStorage 中的全部 mutark.* 设置到新源 mutark://app。
 * 老用户升级安装后，原有供应商配置、模型选择、主题、标签顺序等可无缝保留。
 */
async function migrateLegacyFileOriginStorage(): Promise<void> {
  if (process.env.MUTARK_DEV_URL) return
  const userData = app.getPath('userData')
  const markerPath = join(userData, 'migrated-file-origin-ls.json')
  if (existsSync(markerPath)) return

  const tmpHtml = join(userData, '_migrate_file_ls.html')
  let hiddenWin: BrowserWindow | null = null
  isMigrating = true
  try {
    writeFileSync(tmpHtml, '<!doctype html><meta charset="utf-8">', 'utf-8')
    hiddenWin = new BrowserWindow({
      show: false,
      skipTaskbar: true,
      width: 100,
      height: 100,
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    })
    await hiddenWin.loadURL(pathToFileURL(tmpHtml).toString())
    const legacy = (await hiddenWin.webContents.executeJavaScript(`(() => {
      const out = {};
      try {
        for (let i = 0; i < localStorage.length; i++) {
          const k = localStorage.key(i);
          if (k && k.startsWith('mutark.')) {
            const v = localStorage.getItem(k);
            if (v !== null) out[k] = v;
          }
        }
      } catch {}
      return out;
    })()`)) as Record<string, string>

    const legacyKeys = legacy && typeof legacy === 'object' ? Object.keys(legacy) : []
    let written = 0
    if (legacyKeys.length > 0) {
      await hiddenWin.loadURL(`${MUTARK_APP_ORIGIN}/__mutark_migrate__`)
      const payload = JSON.stringify(legacy)
      written = (await hiddenWin.webContents.executeJavaScript(`((src) => {
        let curProvidersEmpty = true;
        try {
          const raw = localStorage.getItem('mutark.providers');
          if (raw) {
            const parsed = JSON.parse(raw);
            if (parsed && Array.isArray(parsed.providers) && parsed.providers.length > 0) {
              curProvidersEmpty = false;
            }
          }
        } catch {}
        let count = 0;
        for (const [k, v] of Object.entries(src)) {
          if (typeof v !== 'string') continue;
          const existing = localStorage.getItem(k);
          if (existing === null || curProvidersEmpty) {
            localStorage.setItem(k, v);
            count++;
          }
        }
        return count;
      })(${payload})`)) as number
      console.log(`[mutark] migrated ${written}/${legacyKeys.length} localStorage keys from file:// to ${MUTARK_APP_ORIGIN}`)
    }
    writeFileSync(
      markerPath,
      JSON.stringify({ migratedAt: Date.now(), found: legacyKeys.length, written }, null, 2) + '\n',
      'utf-8',
    )
  } catch (err) {
    console.error('[mutark] 迁移旧版 localStorage 失败（下次启动将自动重试）:', err)
  } finally {
    try {
      if (hiddenWin && !hiddenWin.isDestroyed()) hiddenWin.destroy()
    } catch {
      /* ignore */
    }
    try {
      rmSync(tmpHtml, { force: true })
    } catch {
      /* ignore */
    }
    isMigrating = false
  }
}

app.whenReady().then(async () => {
  // 非主实例（二次启动）：不初始化窗口/runtime，直接退出
  if (!gotLock) {
    app.quit()
    return
  }

  // 收紧默认 session 与内置浏览器 session 权限：默认全部拒绝，仅允许主窗口自身源的麦克风语音输入
  const trustedOrigin = getTrustedAppOrigin()
  session.defaultSession.setPermissionRequestHandler((webContents, permission, callback, details) => {
    const isMainApp =
      !!mainWindow &&
      !mainWindow.isDestroyed() &&
      webContents === mainWindow.webContents
    const originOk = isTrustedAppUrl(details.requestingUrl || webContents.getURL(), trustedOrigin)
    const mediaTypes = (details as { mediaTypes?: string[] }).mediaTypes
    const audioOnly = !mediaTypes || (mediaTypes.length > 0 && mediaTypes.every(t => t === 'audio'))
    if (isMainApp && originOk && permission === 'media' && audioOnly) {
      callback(true)
      return
    }
    callback(false)
  })
  session.fromPartition('persist:mutark-browser').setPermissionRequestHandler((_wc, _perm, callback) => {
    callback(false)
  })
  // 注册受信任自定义协议 mutark://app 仅提供 desktop/dist 静态资源，防止路径穿越
  const distDir = resolve(app.getAppPath(), 'desktop', 'dist')
  protocol.handle('mutark', request => {
    try {
      const u = new URL(request.url)
      if (u.hostname !== 'app') return new Response('Forbidden', { status: 403 })
      let relPath = decodeURIComponent(u.pathname)
      if (relPath === '/__mutark_migrate__') {
        return new Response('<!doctype html><meta charset="utf-8">', {
          status: 200,
          headers: { 'content-type': 'text/html; charset=utf-8' },
        })
      }
      if (!relPath || relPath === '/') relPath = '/index.html'
      const abs = resolve(distDir, relPath.replace(/^\/+/, ''))
      if (abs !== distDir && !abs.startsWith(distDir + sep)) {
        return new Response('Forbidden', { status: 403 })
      }
      return net.fetch(pathToFileURL(abs).toString())
    } catch {
      return new Response('Bad Request', { status: 400 })
    }
  })

  // 移除顶部默认菜单栏（File/Edit/View/Window）
  Menu.setApplicationMenu(null)
  // 暴露 runtime 基址与鉴权 token 给 renderer（仅限受信任主窗口帧）
  ipcMain.handle('mutark:runtime-url', e => (isTrustedSenderFrame(e.senderFrame) ? runtimeBaseUrl : ''))
  ipcMain.handle('mutark:runtime-token', e => (isTrustedSenderFrame(e.senderFrame) ? runtimeToken : ''))
  // 主目录（默认工作目录）
  ipcMain.handle('mutark:home', e => (isTrustedSenderFrame(e.senderFrame) ? homedir() : ''))
  // 弹出目录选择对话框，返回选中的绝对路径（关闭原生对话框后主动归还主帧键盘焦点）
  ipcMain.handle('mutark:pick-dir', async e => {
    if (!isTrustedSenderFrame(e.senderFrame) || !mainWindow || mainWindow.isDestroyed()) return null
    try {
      const r = await dialog.showOpenDialog(mainWindow, { properties: ['openDirectory'] })
      return r.canceled ? null : (r.filePaths[0] ?? null)
    } finally {
      focusMainWebContents()
    }
  })
  // 主动把键盘焦点归还给主窗口 WebContents（从隐藏/失焦的 <webview> 或 <iframe> 切回输入框时调用）
  ipcMain.handle('mutark:focus-webcontents', e => {
    if (!isTrustedSenderFrame(e.senderFrame)) return
    focusMainWebContents()
  })
  // 在系统文件管理器中打开目录（强校验仅允许本机真实目录，防止 Windows 下执行任意文件或 UNC）
  ipcMain.handle('mutark:open-dir', async (e, dir: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame) || !isSafeLocalDirectory(dir)) return false
    const err = await shell.openPath(dir.trim())
    return err === '' // 空字符串表示成功
  })
  // 用系统默认浏览器打开外部链接（仅 http/https，防止任意协议）
  ipcMain.handle('mutark:open-external', async (e, url: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame) || !isSafeExternalHttpUrl(url)) return false
    await shell.openExternal(url)
    return true
  })
  // 写系统剪贴板
  ipcMain.handle('mutark:copy-text', (e, text: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame) || typeof text !== 'string' || text.length === 0) return false
    clipboard.writeText(text)
    return true
  })
  // 读系统剪贴板（供内置终端粘贴快捷键使用，受信任主窗口帧专属）
  ipcMain.handle('mutark:read-text', e => {
    if (!isTrustedSenderFrame(e.senderFrame)) return ''
    return clipboard.readText()
  })
  // 选择 Shell / Bash 可执行文件（供终端设置浏览按钮使用；关闭原生对话框后归还主帧焦点）
  ipcMain.handle('mutark:pick-shell-file', async (e, title?: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame) || !mainWindow || mainWindow.isDestroyed()) return null
    try {
      const r = await dialog.showOpenDialog(mainWindow, {
        title: typeof title === 'string' && title.trim() ? title.trim() : '选择 Shell 可执行文件',
        properties: ['openFile'],
        filters: process.platform === 'win32'
          ? [
              { name: '可执行文件', extensions: ['exe', 'cmd', 'bat', 'ps1'] },
              { name: '所有文件', extensions: ['*'] },
            ]
          : undefined,
      })
      return r.canceled ? null : (r.filePaths[0] ?? null)
    } finally {
      focusMainWebContents()
    }
  })
  // 内置交互式终端（PTY）IPC
  ipcMain.handle('mutark:terminal-spawn', async (e, payload: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    const input = payload && typeof payload === 'object' && !Array.isArray(payload)
      ? (payload as TerminalSpawnInput)
      : {}
    return getTerminalService().spawn(input, e.sender)
  })
  ipcMain.handle('mutark:terminal-write', (e, payload: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    const p = payload as { sessionId?: unknown; data?: unknown } | null
    if (!p || typeof p.sessionId !== 'number' || typeof p.data !== 'string') throw new Error('Invalid terminal write payload')
    getTerminalService().write(p.sessionId, p.data, e.sender)
  })
  ipcMain.handle('mutark:terminal-resize', (e, payload: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    const p = payload as { sessionId?: unknown; cols?: unknown; rows?: unknown } | null
    if (!p || typeof p.sessionId !== 'number' || typeof p.cols !== 'number' || typeof p.rows !== 'number') {
      throw new Error('Invalid terminal resize payload')
    }
    getTerminalService().resize(p.sessionId, p.cols, p.rows, e.sender)
  })
  ipcMain.handle('mutark:terminal-kill', (e, payload: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    const sessionId = typeof payload === 'number'
      ? payload
      : (payload && typeof payload === 'object' ? (payload as { sessionId?: unknown }).sessionId : undefined)
    if (typeof sessionId !== 'number') throw new Error('Invalid terminal kill payload')
    getTerminalService().kill(sessionId, e.sender)
  })
  ipcMain.handle('mutark:terminal-get-config', e => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return getTerminalService().getConfig()
  })
  ipcMain.handle('mutark:terminal-set-config', (e, payload: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    const patch = payload && typeof payload === 'object' && !Array.isArray(payload)
      ? (payload as TerminalConfigPatch)
      : {}
    return getTerminalService().setConfig(patch)
  })
  ipcMain.handle('mutark:terminal-list-shells', e => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return getTerminalService().getAvailableShells()
  })
  // CLI Shim 与系统用户 PATH 管理 IPC
  ipcMain.handle('mutark:cli-status', e => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    const target = getCliTarget()
    try { ensureCliShims(target) } catch { /* ignore */ }
    return getCliPathStatus(target)
  })
  ipcMain.handle('mutark:cli-install-path', e => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return installCliToUserPath(getCliTarget())
  })
  ipcMain.handle('mutark:cli-uninstall-path', e => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return uninstallCliFromUserPath(getCliTarget())
  })
  ipcMain.handle('mutark:cli-refresh-shims', e => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    const target = getCliTarget()
    ensureCliShims(target)
    return getCliPathStatus(target)
  })
  // 应用版本号（侧栏底部展示）
  ipcMain.handle('mutark:version', e => (isTrustedSenderFrame(e.senderFrame) ? app.getVersion() : ''))
  // 自绘窗口控制（顶栏的 — ▢ ✕）
  ipcMain.handle('mutark:win-minimize', e => {
    if (isTrustedSenderFrame(e.senderFrame)) mainWindow?.minimize()
  })
  ipcMain.handle('mutark:win-toggle-maximize', e => {
    if (!isTrustedSenderFrame(e.senderFrame) || !mainWindow || mainWindow.isDestroyed()) return false
    if (mainWindow.isMaximized()) mainWindow.unmaximize()
    else mainWindow.maximize()
    return mainWindow.isMaximized()
  })
  ipcMain.handle('mutark:win-close', e => {
    if (isTrustedSenderFrame(e.senderFrame)) mainWindow?.close()
  })
  ipcMain.handle('mutark:win-is-maximized', e => (isTrustedSenderFrame(e.senderFrame) ? (mainWindow?.isMaximized() ?? false) : false))
  // 读取/设置「关闭窗口时」的行为
  ipcMain.handle('mutark:get-close-action', e => (isTrustedSenderFrame(e.senderFrame) ? loadCloseAction() : 'tray'))
  ipcMain.handle('mutark:set-close-action', (e, action: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) return false
    if (action === 'tray' || action === 'quit') {
      saveCloseAction(action)
      return true
    }
    return false
  })
  // 系统级安全存储（safeStorage）读写供应商 API Key，避免明文落盘在 localStorage
  ipcMain.handle('mutark:load-provider-secrets', e =>
    isTrustedSenderFrame(e.senderFrame) ? loadProviderSecretsVault() : null,
  )
  ipcMain.handle('mutark:save-provider-secrets', (e, secrets: unknown) =>
    isTrustedSenderFrame(e.senderFrame) ? saveProviderSecretsVault(secrets) : false,
  )
  // Cloudflare 外出连接控制面 IPC（严格校验主窗口受信任帧）
  ipcMain.handle('mutark:public-access-status', e =>
    isTrustedSenderFrame(e.senderFrame) ? getPublicAccessManager().getStatus() : null,
  )
  ipcMain.handle('mutark:public-access-configure', async (e, payload: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return getPublicAccessManager().configure(payload as DesktopPublicAccessConfiguration)
  })
  ipcMain.handle('mutark:public-access-start', async (e, consentVersion: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return getPublicAccessManager().start(Number(consentVersion))
  })
  ipcMain.handle('mutark:public-access-stop', async e => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return getPublicAccessManager().stop()
  })
  ipcMain.handle('mutark:public-access-set-auto-start', (e, enabled: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return getPublicAccessManager().setAutoStart(enabled === true)
  })
  ipcMain.handle('mutark:public-access-set-keep-awake', (e, enabled: unknown) => {
    if (!isTrustedSenderFrame(e.senderFrame)) throw new Error('Forbidden')
    return getPublicAccessManager().setKeepAwake(enabled === true)
  })

  // 电脑休眠 / 唤醒联动：休眠暂停探测，唤醒后等待网络恢复再自检或重建隧道
  powerMonitor.on('suspend', () => {
    publicAccessManager?.systemSuspended()
  })
  powerMonitor.on('resume', () => {
    publicAccessManager?.systemResumed()
  })

  // 自动幂等刷新 ~/.mutark/bin 下 mutark / mtk 命令包装器（版本升级或换目录后永不断链）
  try {
    ensureCliShims(getCliTarget())
  } catch (err) {
    console.warn('[mutark] 刷新 CLI shim 失败:', err)
  }

  try {
    runtimeToken = randomBytes(32).toString('hex')
    runtimeBaseUrl = await startRuntime()
    console.log('[mutark] runtime ready at', runtimeBaseUrl)
    // 若用户开启了「随桌面启动恢复外出连接」，异步拉起而不阻塞窗口首屏
    void getPublicAccessManager().restore().catch(() => {})
  } catch (err) {
    console.error('[mutark] runtime 启动失败:', err)
  }

  await migrateLegacyFileOriginStorage()
  await createWindow()
  createTray()

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) void createWindow()
  })
})

/** 创建系统托盘：单击显示窗口，右键菜单「打开/退出」 */
function createTray(): void {
  if (tray) return
  const iconPath = join(app.getAppPath(), 'electron', 'icon.png')
  const img = nativeImage.createFromPath(iconPath)
  tray = new Tray(img.isEmpty() ? iconPath : img)
  tray.setToolTip('Mutark')

  const menu = Menu.buildFromTemplate([
    { label: '打开 Mutark', click: showMainWindow },
    { type: 'separator' },
    {
      label: '退出',
      click: () => {
        isQuitting = true
        app.quit()
      },
    },
  ])
  tray.setContextMenu(menu)
  // 左键单击直接显示窗口（Windows 习惯）
  tray.on('click', showMainWindow)
}

app.on('window-all-closed', () => {
  if (isMigrating) return
  // 有托盘常驻时不退出；仅当关闭行为=直接退出（无托盘需求）且非 macOS 时退出
  if (process.platform === 'darwin') return
  if (isQuitting || loadCloseAction() === 'quit') {
    terminalService?.killAll()
    killRuntimeTree()
    app.quit()
  }
})

app.on('before-quit', () => {
  isQuitting = true
  terminalService?.killAll()
  void publicAccessManager?.dispose().catch(() => {})
  killRuntimeTree()
})
