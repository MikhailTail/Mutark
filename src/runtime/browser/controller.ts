/**
 * Browser Use 控制器 —— 零依赖原生 CDP (Chrome DevTools Protocol)
 *
 * 自动探测本机 Edge / Chrome，按配置启动带独立 profile 的调试实例或复用已运行实例，
 * 通过 WebSocket 发送标准 CDP 命令实现：导航、标签页查询、正文提取、元素发现、
 * 点击、输入、JS 求值与网页截屏。
 */

import { spawn, type ChildProcess } from 'node:child_process'
import { existsSync, mkdirSync, statSync } from 'node:fs'
import { homedir } from 'node:os'
import { basename, isAbsolute, join } from 'node:path'
import type { BrowserUseConfig } from './config.js'
import { sanitizedChildEnv } from '../shared/childEnv.js'
import { isBlockedIPv4, isBlockedIPv6 } from '../tools/builtin.js'

export interface BrowserTabInfo {
  id: string
  title: string
  url: string
  type: string
  webSocketDebuggerUrl?: string
}

let managedProc: ChildProcess | null = null
let managedPort: number | null = null
let launchingPromise: Promise<BrowserTabInfo[]> | null = null

const ALLOWED_BROWSER_BASENAMES = new Set([
  'chrome.exe',
  'msedge.exe',
  'chromium.exe',
  'brave.exe',
  'google chrome',
  'microsoft edge',
  'chromium',
  'google-chrome',
  'google-chrome-stable',
  'chromium-browser',
  'microsoft-edge',
  'microsoft-edge-stable',
  'brave-browser',
])

/** 校验用户自定义浏览器路径：仅允许本机已存在的受支持 Chromium 浏览器可执行文件，防任意程序执行 */
export function validateBrowserExecutablePath(rawPath: string): string {
  const trimmed = rawPath.trim()
  if (!trimmed || trimmed.includes('\0')) {
    throw new Error('浏览器路径不能为空或包含非法字符')
  }
  if (trimmed.startsWith('\\\\') || trimmed.startsWith('//')) {
    throw new Error('不允许使用网络 UNC 路径作为浏览器可执行文件')
  }
  if (!isAbsolute(trimmed)) {
    throw new Error('浏览器可执行路径必须是绝对路径')
  }
  const base = basename(trimmed).toLowerCase()
  if (!ALLOWED_BROWSER_BASENAMES.has(base)) {
    throw new Error(`不受支持的浏览器可执行文件「${basename(trimmed)}」（仅允许 Chrome / Edge / Chromium / Brave）`)
  }
  if (!existsSync(trimmed) || !statSync(trimmed).isFile()) {
    throw new Error(`浏览器可执行文件不存在：${trimmed}`)
  }
  return trimmed
}

/** 自动探测本机可用的 Chromium 系浏览器路径 */
export function detectBrowserExecutable(customPath?: string): string | null {
  if (customPath && customPath.trim()) {
    return validateBrowserExecutablePath(customPath)
  }
  const candidates: string[] =
    process.platform === 'win32'
      ? [
          'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
          'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
          'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
          'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
          join(process.env.LOCALAPPDATA || '', 'Google', 'Chrome', 'Application', 'chrome.exe'),
          join(process.env.LOCALAPPDATA || '', 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
        ]
      : process.platform === 'darwin'
        ? [
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
            '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
            '/Applications/Chromium.app/Contents/MacOS/Chromium',
          ]
        : ['/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/microsoft-edge']

  for (const p of candidates) {
    if (p && existsSync(p)) return p
  }
  return null
}

export function isManagedBrowserRunning(): boolean {
  return !!managedProc && managedProc.exitCode === null && !managedProc.killed
}

function matchesDomainPattern(host: string, pat: string): boolean {
  const p = pat.trim().toLowerCase().replace(/^\[|\]$/g, '')
  if (!p) return false
  return host === p || host.endsWith('.' + p)
}

function isLocalOrPrivateHost(host: string): boolean {
  if (host === 'localhost' || host.endsWith('.localhost') || host.endsWith('.local') || host.endsWith('.internal')) {
    return true
  }
  if (host.includes(':')) return isBlockedIPv6(host)
  if (/^\d+\.\d+\.\d+\.\d+$/.test(host)) return isBlockedIPv4(host)
  return false
}

export function assertUrlAllowed(rawUrl: string, config: BrowserUseConfig): void {
  let parsed: URL
  try {
    parsed = new URL(rawUrl)
  } catch {
    throw new Error(`无效的网址：${rawUrl}`)
  }
  if (parsed.protocol === 'about:') {
    if (rawUrl.toLowerCase() === 'about:blank') return
    throw new Error(`不允许访问内部页面 ${rawUrl}`)
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`不允许访问协议 ${parsed.protocol}`)
  }
  const host = parsed.hostname.replace(/^\[|\]$/g, '').toLowerCase()
  for (const pat of config.blockedDomains) {
    if (matchesDomainPattern(host, pat)) {
      throw new Error(`域名「${host}」命中浏览器黑名单「${pat}」，已阻止访问`)
    }
  }
  const explicitlyAllowed = config.allowedDomains.some(pat => matchesDomainPattern(host, pat))
  if (config.allowedDomains.length > 0 && !explicitlyAllowed) {
    throw new Error(`域名「${host}」不在允许访问的域名白名单中`)
  }
  // 默认禁止访问本机回环、私网与云元数据地址（除非用户显式将其加入 allowedDomains）
  if (isLocalOrPrivateHost(host) && !explicitlyAllowed) {
    throw new Error(`默认禁止浏览器操控访问本机/内网地址「${host}」（如需访问请在允许域名白名单中显式添加）`)
  }
}

async function fetchTabs(port: number): Promise<BrowserTabInfo[]> {
  const res = await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(2000) })
  if (!res.ok) throw new Error(`CDP HTTP ${res.status}`)
  const data = (await res.json()) as BrowserTabInfo[]
  return data.filter(t => t.type === 'page')
}

async function sleep(ms: number): Promise<void> {
  return new Promise(r => setTimeout(r, ms))
}

/** 确保浏览器调试端点可用，必要时启动托管实例（带 single-flight 并发锁与超时回收） */
export async function ensureBrowserReady(config: BrowserUseConfig): Promise<BrowserTabInfo[]> {
  const port = config.debugPort
  // 优先复用已运行的调试端口
  try {
    const existing = await fetchTabs(port)
    if (existing.length > 0) return existing
  } catch {
    /* 未运行，下面自动拉起 */
  }

  if (launchingPromise) return launchingPromise

  launchingPromise = (async () => {
    const exe = detectBrowserExecutable(config.executablePath)
    if (!exe) {
      throw new Error('未检测到 Edge 或 Chrome 浏览器，请在「设置 → 浏览器操控」中指定浏览器路径')
    }

    const profileDir = join(homedir(), '.mutark', 'browser-profile')
    mkdirSync(profileDir, { recursive: true })

    const args = [
      `--remote-debugging-port=${port}`,
      `--user-data-dir=${profileDir}`,
      `--window-size=${config.viewportWidth},${config.viewportHeight}`,
      '--no-first-run',
      '--no-default-browser-check',
    ]
    if (config.headless) {
      args.push('--headless=new')
    }
    args.push('about:blank')

    const proc = spawn(exe, args, {
      detached: false,
      stdio: 'ignore',
      windowsHide: config.headless,
      env: sanitizedChildEnv(),
    })
    managedProc = proc
    managedPort = port
    proc.on('exit', () => {
      if (managedProc === proc) {
        managedProc = null
        managedPort = null
      }
    })

    // 等待 CDP 端口就绪（最长 10s）；超时清理已拉起进程防止孤儿浏览器泄漏
    for (let i = 0; i < 40; i++) {
      await sleep(250)
      try {
        const tabs = await fetchTabs(port)
        if (tabs.length > 0) return tabs
      } catch {
        /* 继续等待 */
      }
    }
    await closeManagedBrowser()
    throw new Error(`浏览器已启动，但调试端口 ${port} 未在 10 秒内就绪`)
  })().finally(() => {
    launchingPromise = null
  })

  return launchingPromise
}

export async function closeManagedBrowser(): Promise<boolean> {
  if (!managedProc) return false
  try {
    managedProc.kill()
  } catch {
    /* ignore */
  }
  managedProc = null
  managedPort = null
  return true
}

export async function getBrowserStatus(config: BrowserUseConfig): Promise<{
  detectedBrowser: string | null
  running: boolean
  tabCount: number
}> {
  let detectedBrowser: string | null = null
  try {
    detectedBrowser = detectBrowserExecutable(config.executablePath)
  } catch {
    detectedBrowser = null
  }
  try {
    const tabs = await fetchTabs(managedPort ?? config.debugPort)
    return { detectedBrowser, running: true, tabCount: tabs.length }
  } catch {
    return { detectedBrowser, running: isManagedBrowserRunning(), tabCount: 0 }
  }
}

/** 发送单次 CDP 命令 */
async function cdpCall<T = Record<string, unknown>>(
  wsUrl: string,
  method: string,
  params: Record<string, unknown> = {},
  timeoutMs = 15_000,
): Promise<T> {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl)
    const id = 1
    let settled = false
    const finish = (err?: Error, val?: T) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      try {
        ws.close()
      } catch {
        /* ignore */
      }
      if (err) reject(err)
      else resolve(val as T)
    }

    const timer = setTimeout(() => finish(new Error(`CDP 命令 ${method} 超时`)), timeoutMs)
    ws.addEventListener('open', () => {
      ws.send(JSON.stringify({ id, method, params }))
    })
    ws.addEventListener('message', ev => {
      try {
        const msg = JSON.parse(String(ev.data)) as { id?: number; result?: T; error?: { message?: string } }
        if (msg.id !== id) return
        if (msg.error) finish(new Error(msg.error.message || `CDP ${method} 错误`))
        else finish(undefined, msg.result)
      } catch {
        /* 忽略事件通知 */
      }
    })
    ws.addEventListener('error', () => finish(new Error(`无法连接浏览器 WebSocket: ${wsUrl}`)))
    ws.addEventListener('close', () => finish(new Error(`浏览器 WebSocket 已关闭 (${method})`)))
  })
}

async function getActiveTab(config: BrowserUseConfig, enforcePolicy = true): Promise<BrowserTabInfo> {
  const tabs = await ensureBrowserReady(config)
  const tab = tabs.find(t => t.webSocketDebuggerUrl) ?? tabs[0]
  if (!tab?.webSocketDebuggerUrl) {
    throw new Error('未找到可用的浏览器标签页调试地址')
  }
  if (enforcePolicy && tab.url) {
    try {
      assertUrlAllowed(tab.url, config)
    } catch (err) {
      // 当前标签页已被重定向至禁用地址，立刻重置到 about:blank
      await cdpCall(tab.webSocketDebuggerUrl, 'Page.navigate', { url: 'about:blank' }).catch(() => {})
      throw err
    }
  }
  return tab
}

async function verifyFinalUrlOrReset(wsUrl: string, currentUrl: string, config: BrowserUseConfig): Promise<void> {
  if (!currentUrl) return
  try {
    assertUrlAllowed(currentUrl, config)
  } catch (err) {
    await cdpCall(wsUrl, 'Page.navigate', { url: 'about:blank' }).catch(() => {})
    throw err
  }
}

async function evalInPage(wsUrl: string, expression: string): Promise<unknown> {
  const res = await cdpCall<{ result?: { value?: unknown; description?: string }; exceptionDetails?: { text?: string } }>(
    wsUrl,
    'Runtime.evaluate',
    { expression, returnByValue: true, awaitPromise: true },
  )
  if (res.exceptionDetails) {
    throw new Error(res.exceptionDetails.text || '页面脚本执行异常')
  }
  return res.result?.value ?? res.result?.description ?? null
}

export async function browserNavigate(url: string, config: BrowserUseConfig): Promise<{ url: string; title: string }> {
  assertUrlAllowed(url, config)
  const tab = await getActiveTab(config, false)
  await cdpCall(tab.webSocketDebuggerUrl!, 'Page.navigate', { url })
  await sleep(1200)
  const info = (await evalInPage(
    tab.webSocketDebuggerUrl!,
    '({ url: location.href, title: document.title })',
  )) as { url: string; title: string } | null
  const finalUrl = info?.url ?? url
  // 复核重定向（302/meta/JS）后的最终落点，违规则立刻回退 about:blank 并报错
  await verifyFinalUrlOrReset(tab.webSocketDebuggerUrl!, finalUrl, config)
  return info ?? { url, title: '' }
}

export async function browserGetText(config: BrowserUseConfig): Promise<{ url: string; title: string; text: string }> {
  const tab = await getActiveTab(config)
  const info = (await evalInPage(
    tab.webSocketDebuggerUrl!,
    '({ url: location.href, title: document.title, text: (document.body?.innerText || "").slice(0, 12000) })',
  )) as { url: string; title: string; text: string } | null
  return info ?? { url: tab.url, title: tab.title, text: '' }
}

export async function browserGetElements(config: BrowserUseConfig): Promise<Array<Record<string, unknown>>> {
  const tab = await getActiveTab(config)
  const expr = `(() => {
    const els = Array.from(document.querySelectorAll('a,button,input,textarea,select,[role="button"]')).slice(0, 80);
    return els.map((el, i) => {
      const id = el.id ? '#' + el.id : '';
      const name = el.getAttribute('name') ? '[name="' + el.getAttribute('name') + '"]' : '';
      const tag = el.tagName.toLowerCase();
      return {
        index: i,
        tag,
        selector: id || (tag + name) || tag,
        text: (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim().slice(0, 60),
        type: el.getAttribute('type') || undefined,
      };
    });
  })()`
  return ((await evalInPage(tab.webSocketDebuggerUrl!, expr)) as Array<Record<string, unknown>>) ?? []
}

export async function browserClick(selector: string, config: BrowserUseConfig): Promise<string> {
  const tab = await getActiveTab(config)
  const expr = `(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return { ok: false, error: '未找到元素' };
    el.scrollIntoView({ block: 'center', behavior: 'instant' });
    el.click();
    return { ok: true, text: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 40) };
  })()`
  const res = (await evalInPage(tab.webSocketDebuggerUrl!, expr)) as { ok: boolean; error?: string; text?: string }
  if (!res?.ok) throw new Error(res?.error || `点击失败：${selector}`)
  await sleep(300)
  const afterUrl = (await evalInPage(tab.webSocketDebuggerUrl!, 'location.href').catch(() => '')) as string
  await verifyFinalUrlOrReset(tab.webSocketDebuggerUrl!, afterUrl, config)
  return res.text || selector
}

export async function browserType(selector: string, text: string, config: BrowserUseConfig): Promise<void> {
  const tab = await getActiveTab(config)
  const expr = `(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return { ok: false, error: '未找到输入框' };
    el.scrollIntoView({ block: 'center', behavior: 'instant' });
    el.focus();
    const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) setter.call(el, ${JSON.stringify(text)});
    else el.value = ${JSON.stringify(text)};
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return { ok: true };
  })()`
  const res = (await evalInPage(tab.webSocketDebuggerUrl!, expr)) as { ok: boolean; error?: string }
  if (!res?.ok) throw new Error(res?.error || `输入失败：${selector}`)
}

export async function browserEval(script: string, config: BrowserUseConfig): Promise<unknown> {
  const tab = await getActiveTab(config)
  const val = await evalInPage(tab.webSocketDebuggerUrl!, script)
  const afterUrl = (await evalInPage(tab.webSocketDebuggerUrl!, 'location.href').catch(() => '')) as string
  await verifyFinalUrlOrReset(tab.webSocketDebuggerUrl!, afterUrl, config)
  return val
}

export async function browserScreenshot(config: BrowserUseConfig): Promise<{ dataBase64: string; url: string; title: string }> {
  const tab = await getActiveTab(config)
  const shot = await cdpCall<{ data: string }>(tab.webSocketDebuggerUrl!, 'Page.captureScreenshot', { format: 'png' })
  return { dataBase64: shot.data, url: tab.url, title: tab.title }
}

export async function browserListTabs(config: BrowserUseConfig): Promise<BrowserTabInfo[]> {
  return ensureBrowserReady(config)
}
