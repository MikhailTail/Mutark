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

import { app, BrowserWindow, ipcMain, dialog, shell, Menu, Tray, nativeImage } from 'electron'
import { spawn, type ChildProcess } from 'node:child_process'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'

const __dirname = fileURLToPath(new URL('.', import.meta.url))

let runtimeProc: ChildProcess | null = null
let runtimeBaseUrl = ''
let mainWindow: BrowserWindow | null = null
let tray: Tray | null = null
/** 真正退出时置位，让窗口 close 放行 */
let isQuitting = false

/** 显示并聚焦主窗口（若无窗口则新建）；托盘点击与二次启动共用 */
function showMainWindow(): void {
  if (!mainWindow) {
    void createWindow().then(() => {
      mainWindow?.show()
      mainWindow?.focus()
    })
    return
  }
  if (mainWindow.isMinimized()) mainWindow.restore()
  mainWindow.show()
  mainWindow.focus()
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

/** 启动 runtime server，返回其 http 基址 */
function startRuntime(): Promise<string> {
  return new Promise((resolve, reject) => {
    const port = 0 // 让系统分配
    const env = {
      ...process.env,
      MUTARK_PORT: String(port),
      MUTARK_HOST: '127.0.0.1',
    }

    // 打包态：运行随包附带的独立 runtime exe（无需系统 bun、不含源码）
    // 开发态：用系统 bun 直接跑 TS 源码，便于调试
    if (app.isPackaged) {
      const exe = join(
        process.resourcesPath,
        process.platform === 'win32' ? 'mutark-runtime.exe' : 'mutark-runtime',
      )
      console.log('[mutark] spawning packaged runtime:', exe)
      runtimeProc = spawn(exe, [], { env, stdio: ['ignore', 'pipe', 'pipe'] })
    } else {
      const bunPath = resolveBun()
      const bunDir = bunPath !== 'bun' ? bunPath.replace(/[\\/][^\\/]+$/, '') : ''
      if (bunDir) env.PATH = `${bunDir}${process.platform === 'win32' ? ';' : ':'}${process.env.PATH ?? ''}`
      const script = join(app.getAppPath(), 'src', 'runtime', 'server', 'index.ts')
      console.log('[mutark] using bun:', bunPath)
      runtimeProc = spawn(bunPath, ['run', script], { env, stdio: ['ignore', 'pipe', 'pipe'] })
    }

    let resolved = false
    runtimeProc.stdout?.on('data', (chunk: Buffer) => {
      const text = chunk.toString()
      console.log('[runtime]', text.trim())
      const m = text.match(/listening on (http:\/\/[^\s]+)/)
      if (m && !resolved) {
        resolved = true
        resolve(m[1]!)
      }
    })
    runtimeProc.stderr?.on('data', (chunk: Buffer) => {
      console.error('[runtime:err]', chunk.toString().trim())
    })
    runtimeProc.on('exit', code => {
      console.log('[runtime] exited', code)
      if (!resolved) reject(new Error(`runtime exited with ${code}`))
    })

    setTimeout(() => {
      if (!resolved) reject(new Error('runtime 启动超时'))
    }, 15000)
  })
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

  // 最大化/还原状态变化 → 通知渲染层切换窗口按钮图标
  mainWindow.on('maximize', () => mainWindow?.webContents.send('mutark:win-maximized-changed', true))
  mainWindow.on('unmaximize', () => mainWindow?.webContents.send('mutark:win-maximized-changed', false))

  // 开发者工具快捷键：F12 或 Ctrl+Shift+I 打开/关闭（无菜单栏时用）
  mainWindow.webContents.on('before-input-event', (_e, input) => {
    if (input.type !== 'keyDown') return
    const isF12 = input.key === 'F12'
    const isInspect = (input.control || input.meta) && input.shift && input.key.toLowerCase() === 'i'
    if (isF12 || isInspect) {
      mainWindow?.webContents.toggleDevTools()
    }
  })

  // 关闭前保存窗口状态；按设置决定「最小化到托盘」还是「退出」
  const win = mainWindow
  win.on('close', (e) => {
    saveWindowState(win)
    if (!isQuitting && loadCloseAction() === 'tray') {
      e.preventDefault()
      win.hide() // 隐藏到托盘，进程与 runtime 继续运行
    }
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
    const indexPath = join(app.getAppPath(), 'desktop', 'dist', 'index.html')
    await mainWindow.loadFile(indexPath)
    console.log('[mutark] loaded', indexPath)
  }
}

app.whenReady().then(async () => {
  // 非主实例（二次启动）：不初始化窗口/runtime，直接退出
  if (!gotLock) {
    app.quit()
    return
  }
  // 移除顶部默认菜单栏（File/Edit/View/Window）
  Menu.setApplicationMenu(null)
  // 暴露 runtime 基址给 renderer
  ipcMain.handle('mutark:runtime-url', () => runtimeBaseUrl)
  // 主目录（默认工作目录）
  ipcMain.handle('mutark:home', () => homedir())
  // 弹出目录选择对话框，返回选中的绝对路径
  ipcMain.handle('mutark:pick-dir', async () => {
    const r = await dialog.showOpenDialog(mainWindow!, { properties: ['openDirectory'] })
    return r.canceled ? null : (r.filePaths[0] ?? null)
  })
  // 在系统文件管理器中打开目录
  ipcMain.handle('mutark:open-dir', async (_e, dir: string) => {
    if (!dir) return false
    const err = await shell.openPath(dir)
    return err === '' // 空字符串表示成功
  })
  // 用系统默认浏览器打开外部链接（仅 http/https，防止任意协议）
  ipcMain.handle('mutark:open-external', async (_e, url: string) => {
    if (!/^https?:\/\//i.test(url)) return false
    await shell.openExternal(url)
    return true
  })
  // 应用版本号（侧栏底部展示）
  ipcMain.handle('mutark:version', () => app.getVersion())
  // 自绘窗口控制（顶栏的 — ▢ ✕）
  ipcMain.handle('mutark:win-minimize', () => mainWindow?.minimize())
  ipcMain.handle('mutark:win-toggle-maximize', () => {
    if (!mainWindow) return false
    if (mainWindow.isMaximized()) mainWindow.unmaximize()
    else mainWindow.maximize()
    return mainWindow.isMaximized()
  })
  ipcMain.handle('mutark:win-close', () => mainWindow?.close())
  ipcMain.handle('mutark:win-is-maximized', () => mainWindow?.isMaximized() ?? false)
  // 读取/设置「关闭窗口时」的行为
  ipcMain.handle('mutark:get-close-action', () => loadCloseAction())
  ipcMain.handle('mutark:set-close-action', (_e, action: string) => {
    if (action === 'tray' || action === 'quit') {
      saveCloseAction(action)
      return true
    }
    return false
  })

  try {
    runtimeBaseUrl = await startRuntime()
    console.log('[mutark] runtime ready at', runtimeBaseUrl)
  } catch (err) {
    console.error('[mutark] runtime 启动失败:', err)
  }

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
  // 有托盘常驻时不退出；仅当关闭行为=直接退出（无托盘需求）且非 macOS 时退出
  if (process.platform === 'darwin') return
  if (isQuitting || loadCloseAction() === 'quit') {
    runtimeProc?.kill()
    app.quit()
  }
})

app.on('before-quit', () => {
  isQuitting = true
  runtimeProc?.kill()
})
