/**
 * Computer Use 原生桌面执行器（Windows 零依赖：PowerShell + .NET Win32 API）
 *
 * 提供截屏、鼠标移动/点击/拖拽/滚轮、Unicode 文本输入、按键组合、窗口列表与光标查询。
 * 非 Windows 平台诚实返回不支持提示。
 */

import { spawn } from 'node:child_process'
import type { ComputerUseConfig } from './config.js'
import { sanitizedChildEnv } from '../shared/childEnv.js'

export interface ComputerScreenshotResult {
  width: number
  height: number
  screenWidth: number
  screenHeight: number
  mimeType: 'image/png'
  dataBase64: string
}

export interface WindowInfo {
  processName: string
  pid: number
  title: string
}

export function isComputerUsePlatformSupported(): boolean {
  return process.platform === 'win32'
}

function runPowerShell(script: string, timeoutMs = 15_000): Promise<string> {
  return new Promise((resolve, reject) => {
    const encoded = Buffer.from(script, 'utf16le').toString('base64')
    const proc = spawn(
      'powershell.exe',
      ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encoded],
      { windowsHide: true, env: sanitizedChildEnv() },
    )
    let stdout = ''
    let stderr = ''
    const timer = setTimeout(() => {
      try {
        proc.kill()
      } catch {
        /* ignore */
      }
      reject(new Error('桌面操作执行超时'))
    }, timeoutMs)

    proc.stdout.on('data', chunk => {
      stdout += String(chunk)
    })
    proc.stderr.on('data', chunk => {
      stderr += String(chunk)
    })
    proc.on('error', err => {
      clearTimeout(timer)
      reject(err)
    })
    proc.on('close', code => {
      clearTimeout(timer)
      if (code === 0) resolve(stdout.trim())
      else reject(new Error(stderr.trim() || `PowerShell exited with code ${code}`))
    })
  })
}

const WIN32_PREAMBLE = `
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$sig = @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class MutarkDesktop {
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, uint dx, uint dy, int dwData, UIntPtr dwExtraInfo);
  [DllImport("user32.dll")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

  public const uint LEFTDOWN = 0x0002;
  public const uint LEFTUP = 0x0004;
  public const uint RIGHTDOWN = 0x0008;
  public const uint RIGHTUP = 0x0010;
  public const uint WHEEL = 0x0800;

  [StructLayout(LayoutKind.Sequential)]
  public struct INPUT { public uint type; public InputUnion U; }

  // 必须包含 MOUSEINPUT（64 位下 32 字节），否则 Marshal.SizeOf(typeof(INPUT)) 为 32 而非 Win32 要求的 40 字节，SendInput 会静默失败
  [StructLayout(LayoutKind.Explicit)]
  public struct InputUnion {
    [FieldOffset(0)] public MOUSEINPUT mi;
    [FieldOffset(0)] public KEYBDINPUT ki;
    [FieldOffset(0)] public HARDWAREINPUT hi;
  }

  [StructLayout(LayoutKind.Sequential)]
  public struct MOUSEINPUT {
    public int dx;
    public int dy;
    public uint mouseData;
    public uint dwFlags;
    public uint time;
    public IntPtr dwExtraInfo;
  }

  [StructLayout(LayoutKind.Sequential)]
  public struct KEYBDINPUT {
    public ushort wVk;
    public ushort wScan;
    public uint dwFlags;
    public uint time;
    public IntPtr dwExtraInfo;
  }

  [StructLayout(LayoutKind.Sequential)]
  public struct HARDWAREINPUT {
    public uint uMsg;
    public ushort wParamL;
    public ushort wParamH;
  }

  [DllImport("user32.dll", SetLastError = true)]
  public static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);

  public static void TypeUnicode(string text) {
    if (string.IsNullOrEmpty(text)) return;
    int len = text.Length;
    INPUT[] inputs = new INPUT[len * 2];
    for (int i = 0; i < len; i++) {
      ushort ch = text[i];
      inputs[i * 2].type = 1; // INPUT_KEYBOARD
      inputs[i * 2].U.ki.wScan = ch;
      inputs[i * 2].U.ki.dwFlags = 0x0004; // KEYEVENTF_UNICODE
      inputs[i * 2 + 1].type = 1;
      inputs[i * 2 + 1].U.ki.wScan = ch;
      inputs[i * 2 + 1].U.ki.dwFlags = 0x0004 | 0x0002; // KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
    }
    uint sent = SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(INPUT)));
    if (sent == 0) {
      throw new InvalidOperationException("SendInput failed with Win32 error " + Marshal.GetLastWin32Error());
    }
  }

  public static void PressVkCombo(byte[] modifiers, byte key) {
    const uint KEYUP = 0x0002;
    foreach (byte m in modifiers) { keybd_event(m, 0, 0, UIntPtr.Zero); }
    keybd_event(key, 0, 0, UIntPtr.Zero);
    System.Threading.Thread.Sleep(35);
    keybd_event(key, 0, KEYUP, UIntPtr.Zero);
    for (int i = modifiers.Length - 1; i >= 0; i--) { keybd_event(modifiers[i], 0, KEYUP, UIntPtr.Zero); }
  }

  public static string ForegroundTitle() {
    IntPtr h = GetForegroundWindow();
    if (h == IntPtr.Zero) return "";
    StringBuilder sb = new StringBuilder(512);
    GetWindowText(h, sb, sb.Capacity);
    return sb.ToString();
  }
}
'@
if (-not ([System.Management.Automation.PSTypeName]'MutarkDesktop').Type) {
  Add-Type -TypeDefinition $sig -Language CSharp
}
`

function ensureSupported(): void {
  if (!isComputerUsePlatformSupported()) {
    throw new Error(`当前平台 (${process.platform}) 暂不支持内置操作电脑，目前仅支持 Windows`)
  }
}

async function assertForegroundAllowed(config: ComputerUseConfig): Promise<void> {
  if (!config.blockedTitlePatterns.length) return
  const title = await runPowerShell(
    `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n${WIN32_PREAMBLE}\n[MutarkDesktop]::ForegroundTitle()`,
  )
  const lower = title.toLowerCase()
  for (const pat of config.blockedTitlePatterns) {
    if (lower.includes(pat.toLowerCase())) {
      throw new Error(`当前前景窗口「${title}」命中安全黑名单「${pat}」，已阻止操作`)
    }
  }
}

/** 截取主屏幕并按 maxWidth 等比缩放为 PNG base64 */
export async function takeScreenshot(maxWidth = 1440, config?: ComputerUseConfig): Promise<ComputerScreenshotResult> {
  ensureSupported()
  if (config) await assertForegroundAllowed(config)
  const safeMaxW = Math.min(3840, Math.max(640, Math.round(maxWidth)))
  const ps = `
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$sw = $bounds.Width
$sh = $bounds.Height
$bmp = New-Object System.Drawing.Bitmap($sw, $sh)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
$g.Dispose()
$tw = $sw
$th = $sh
if ($sw -gt ${safeMaxW}) {
  $ratio = ${safeMaxW} / [double]$sw
  $tw = ${safeMaxW}
  $th = [int][Math]::Round($sh * $ratio)
  $resized = New-Object System.Drawing.Bitmap($tw, $th)
  $g2 = [System.Drawing.Graphics]::FromImage($resized)
  $g2.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
  $g2.DrawImage($bmp, 0, 0, $tw, $th)
  $g2.Dispose()
  $bmp.Dispose()
  $bmp = $resized
}
$ms = New-Object System.IO.MemoryStream
$bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
$b64 = [Convert]::ToBase64String($ms.ToArray())
$ms.Dispose()
$bmp.Dispose()
@{ width = $tw; height = $th; screenWidth = $sw; screenHeight = $sh; dataBase64 = $b64 } | ConvertTo-Json -Compress
`
  const out = await runPowerShell(ps, 20_000)
  const parsed = JSON.parse(out) as { width: number; height: number; screenWidth: number; screenHeight: number; dataBase64: string }
  return {
    width: parsed.width,
    height: parsed.height,
    screenWidth: parsed.screenWidth,
    screenHeight: parsed.screenHeight,
    mimeType: 'image/png',
    dataBase64: parsed.dataBase64,
  }
}

export async function getCursorAndScreen(): Promise<{ x: number; y: number; screenWidth: number; screenHeight: number }> {
  ensureSupported()
  const ps = `
Add-Type -AssemblyName System.Windows.Forms
$p = [System.Windows.Forms.Cursor]::Position
$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
@{ x = $p.X; y = $p.Y; screenWidth = $b.Width; screenHeight = $b.Height } | ConvertTo-Json -Compress
`
  return JSON.parse(await runPowerShell(ps)) as { x: number; y: number; screenWidth: number; screenHeight: number }
}

export async function listVisibleWindows(): Promise<WindowInfo[]> {
  ensureSupported()
  const ps = `
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Get-Process | Where-Object { $_.MainWindowTitle -ne '' } | Select-Object @{N='processName';E={$_.ProcessName}}, @{N='pid';E={$_.Id}}, @{N='title';E={$_.MainWindowTitle}} | ConvertTo-Json -Compress
`
  const out = await runPowerShell(ps)
  if (!out) return []
  const parsed = JSON.parse(out)
  return Array.isArray(parsed) ? parsed : [parsed]
}

export async function moveMouse(x: number, y: number, config: ComputerUseConfig): Promise<void> {
  ensureSupported()
  await assertForegroundAllowed(config)
  await runPowerShell(`${WIN32_PREAMBLE}\n[MutarkDesktop]::SetCursorPos(${Math.round(x)}, ${Math.round(y)}) | Out-Null`)
}

export async function clickMouse(
  x: number,
  y: number,
  button: 'left' | 'right' | 'double',
  config: ComputerUseConfig,
): Promise<void> {
  ensureSupported()
  await assertForegroundAllowed(config)
  const ix = Math.round(x)
  const iy = Math.round(y)
  const action =
    button === 'right'
      ? `[MutarkDesktop]::mouse_event([MutarkDesktop]::RIGHTDOWN, 0, 0, 0, [UIntPtr]::Zero); [MutarkDesktop]::mouse_event([MutarkDesktop]::RIGHTUP, 0, 0, 0, [UIntPtr]::Zero)`
      : button === 'double'
        ? `[MutarkDesktop]::mouse_event([MutarkDesktop]::LEFTDOWN, 0, 0, 0, [UIntPtr]::Zero); [MutarkDesktop]::mouse_event([MutarkDesktop]::LEFTUP, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 60; [MutarkDesktop]::mouse_event([MutarkDesktop]::LEFTDOWN, 0, 0, 0, [UIntPtr]::Zero); [MutarkDesktop]::mouse_event([MutarkDesktop]::LEFTUP, 0, 0, 0, [UIntPtr]::Zero)`
        : `[MutarkDesktop]::mouse_event([MutarkDesktop]::LEFTDOWN, 0, 0, 0, [UIntPtr]::Zero); [MutarkDesktop]::mouse_event([MutarkDesktop]::LEFTUP, 0, 0, 0, [UIntPtr]::Zero)`
  await runPowerShell(`${WIN32_PREAMBLE}\n[MutarkDesktop]::SetCursorPos(${ix}, ${iy}) | Out-Null\nStart-Sleep -Milliseconds 30\n${action}`)
}

export async function dragMouse(
  fromX: number,
  fromY: number,
  toX: number,
  toY: number,
  config: ComputerUseConfig,
): Promise<void> {
  ensureSupported()
  await assertForegroundAllowed(config)
  const ps = `${WIN32_PREAMBLE}
[MutarkDesktop]::SetCursorPos(${Math.round(fromX)}, ${Math.round(fromY)}) | Out-Null
Start-Sleep -Milliseconds 30
[MutarkDesktop]::mouse_event([MutarkDesktop]::LEFTDOWN, 0, 0, 0, [UIntPtr]::Zero)
Start-Sleep -Milliseconds 60
[MutarkDesktop]::SetCursorPos(${Math.round(toX)}, ${Math.round(toY)}) | Out-Null
Start-Sleep -Milliseconds 60
[MutarkDesktop]::mouse_event([MutarkDesktop]::LEFTUP, 0, 0, 0, [UIntPtr]::Zero)
`
  await runPowerShell(ps)
}

export async function scrollMouse(
  x: number,
  y: number,
  direction: 'up' | 'down',
  amount: number,
  config: ComputerUseConfig,
): Promise<void> {
  ensureSupported()
  await assertForegroundAllowed(config)
  const clicks = Math.min(20, Math.max(1, Math.round(amount)))
  const delta = direction === 'up' ? clicks * 120 : -clicks * 120
  await runPowerShell(
    `${WIN32_PREAMBLE}\n[MutarkDesktop]::SetCursorPos(${Math.round(x)}, ${Math.round(y)}) | Out-Null\nStart-Sleep -Milliseconds 20\n[MutarkDesktop]::mouse_event([MutarkDesktop]::WHEEL, 0, 0, ${delta}, [UIntPtr]::Zero)`,
  )
}

export async function typeUnicodeText(text: string, config: ComputerUseConfig): Promise<void> {
  ensureSupported()
  await assertForegroundAllowed(config)
  const b64 = Buffer.from(text, 'utf8').toString('base64')
  const ps = `${WIN32_PREAMBLE}
$bytes = [Convert]::FromBase64String('${b64}')
$txt = [System.Text.Encoding]::UTF8.GetString($bytes)
[MutarkDesktop]::TypeUnicode($txt)
`
  await runPowerShell(ps)
}

const VK_MAP: Record<string, number> = {
  win: 0x5B, lwin: 0x5B, rwin: 0x5C, meta: 0x5B, super: 0x5B, cmd: 0x5B,
  ctrl: 0x11, control: 0x11,
  alt: 0x12,
  shift: 0x10,
  enter: 0x0D, return: 0x0D,
  tab: 0x09,
  esc: 0x1B, escape: 0x1B,
  backspace: 0x08, bs: 0x08,
  delete: 0x2E, del: 0x2E,
  space: 0x20,
  up: 0x26, down: 0x28, left: 0x25, right: 0x27,
  home: 0x24, end: 0x23, pageup: 0x21, pagedown: 0x22,
  f1: 0x70, f2: 0x71, f3: 0x72, f4: 0x73, f5: 0x74, f6: 0x75,
  f7: 0x76, f8: 0x77, f9: 0x78, f10: 0x79, f11: 0x7A, f12: 0x7B,
}

function keyToVk(k: string): number | null {
  const lower = k.trim().toLowerCase()
  if (lower in VK_MAP) return VK_MAP[lower]!
  if (/^[a-z]$/.test(lower)) return lower.toUpperCase().charCodeAt(0)
  if (/^[0-9]$/.test(lower)) return lower.charCodeAt(0)
  return null
}

const SENDKEYS_META_RE = /[+^%~(){}[\]]/

/** 将单个非特殊按键转义为 SendKeys 语法，仅接受单个可打印 ASCII 字符 */
function mapSinglePrintableAsciiToSendKeys(main: string): string {
  if (!/^[\x21-\x7e]$/.test(main)) {
    throw new Error(`不支持的按键: ${main}`)
  }
  return SENDKEYS_META_RE.test(main) ? `{${main}}` : main
}

export function mapKeyToSendKeys(key: string): string {
  const k = key.trim().toLowerCase()
  if (!k) throw new Error('按键不能为空')
  const specials: Record<string, string> = {
    enter: '{ENTER}',
    return: '{ENTER}',
    tab: '{TAB}',
    esc: '{ESC}',
    escape: '{ESC}',
    backspace: '{BACKSPACE}',
    bs: '{BACKSPACE}',
    delete: '{DELETE}',
    del: '{DELETE}',
    insert: '{INSERT}',
    ins: '{INSERT}',
    up: '{UP}',
    down: '{DOWN}',
    left: '{LEFT}',
    right: '{RIGHT}',
    home: '{HOME}',
    end: '{END}',
    pageup: '{PGUP}',
    pagedown: '{PGDN}',
    space: ' ',
    plus: '{+}',
    f1: '{F1}', f2: '{F2}', f3: '{F3}', f4: '{F4}', f5: '{F5}', f6: '{F6}',
    f7: '{F7}', f8: '{F8}', f9: '{F9}', f10: '{F10}', f11: '{F11}', f12: '{F12}',
  }
  if (k === '+') return '{+}'
  const parts = k.split('+').map(s => s.trim()).filter(Boolean)
  if (parts.length === 0) throw new Error('按键不能为空')
  if (parts.length === 1) {
    const only = parts[0]!
    return specials[only] ?? mapSinglePrintableAsciiToSendKeys(only)
  }
  let prefix = ''
  const main = parts[parts.length - 1]!
  for (const mod of parts.slice(0, -1)) {
    if (mod === 'ctrl' || mod === 'control') prefix += '^'
    else if (mod === 'alt') prefix += '%'
    else if (mod === 'shift') prefix += '+'
    else throw new Error(`不支持的修饰键: ${mod}`)
  }
  return prefix + (specials[main] ?? mapSinglePrintableAsciiToSendKeys(main))
}

/**
 * 构造按键执行的 PowerShell 脚本：使用 Base64 传参避免 PowerShell 5.1 Unicode 弯引号（’/‘ 等）
 * 逃逸单引号字面量导致命令注入。
 */
export function buildSendKeysPowerShell(key: string): string {
  const sendKey = mapKeyToSendKeys(key)
  const b64 = Buffer.from(sendKey, 'utf8').toString('base64')
  return `${WIN32_PREAMBLE}
$keyBytes = [Convert]::FromBase64String('${b64}')
$sendKey = [System.Text.Encoding]::UTF8.GetString($keyBytes)
[System.Windows.Forms.SendKeys]::SendWait($sendKey)`
}

export async function pressKey(key: string, config: ComputerUseConfig): Promise<void> {
  ensureSupported()
  await assertForegroundAllowed(config)
  const parts = key.trim().toLowerCase().split('+').map(s => s.trim()).filter(Boolean)
  const hasWinMod = parts.some(p => p === 'win' || p === 'lwin' || p === 'rwin' || p === 'meta' || p === 'super' || p === 'cmd')
  if (hasWinMod) {
    const main = parts[parts.length - 1]!
    const mainVk = keyToVk(main)
    if (mainVk == null) throw new Error(`不支持的按键: ${main}`)
    const modVks: number[] = []
    for (const mod of parts.slice(0, -1)) {
      const vk = keyToVk(mod)
      if (vk == null) throw new Error(`不支持的修饰键: ${mod}`)
      modVks.push(vk)
    }
    const modsLiteral = modVks.length ? `[byte[]]@(${modVks.join(',')})` : '[byte[]]@()'
    const ps = `${WIN32_PREAMBLE}\n[MutarkDesktop]::PressVkCombo(${modsLiteral}, ${mainVk})`
    await runPowerShell(ps)
    return
  }
  const ps = buildSendKeysPowerShell(key)
  await runPowerShell(ps)
}
