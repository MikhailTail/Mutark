/**
 * 设置 → 终端与 CLI（对标 cc-haha TerminalSettings + TerminalAppearanceSettings + BashPathSettings）
 *
 * 包含 5 个区域：
 *   1. Mutark CLI（mutark / mtk）：PATH 安装状态、一键安装/卸载用户 PATH、常用命令速查
 *   2. 终端外观：字体族（支持 Nerd Font）+ 字号滑块（8–32px），保存即刻应用到所有已开终端
 *   3. 启动 Shell（Windows）：系统默认 / PowerShell 7 / Windows PowerShell / CMD / Git Bash / 自定义
 *   4. Bash 路径（Windows）：可选配置 Git Bash 等可执行路径，作用于默认终端与 Agent Bash 工具
 *   5. 内置即时终端沙盒：可在设置页内直接运行 `mutark doctor`、`mtk --version` 或宿主机命令
 */

import { useEffect, useState } from 'react'
import { isTerminalHostAvailable } from '../../lib/terminalRuntime'
import {
  DEFAULT_TERMINAL_FONT_SIZE,
  MAX_TERMINAL_FONT_SIZE,
  MIN_TERMINAL_FONT_SIZE,
} from '../../lib/terminalTheme'
import { useTerminalStore, type StartupShellKind } from '../../stores/terminalStore'
import { TerminalView } from '../terminal/TerminalView'
import { RichSelect } from '../chat/RichSelect'
import { IconFolderOpen, IconTerminal } from '../../components/icons'

const SHELL_DESCRIPTIONS: Record<StartupShellKind, string> = {
  system: '保持系统默认行为（若下方配置了 Bash 路径则优先使用，否则基于 COMSPEC）。',
  pwsh: '优先使用已安装的 PowerShell 7 (pwsh.exe)。',
  powershell: '使用 Windows 自带的 PowerShell 5.1 (powershell.exe)。',
  cmd: '明确使用 Windows 命令提示符 (cmd.exe)。',
  'git-bash': '使用本机 Git Bash，支持 grep / sed / awk 等常用 Unix 命令。',
  custom: '启动一个绝对路径的自定义 Shell 可执行文件。',
}

const CLI_EXAMPLES = [
  { cmd: 'mutark', desc: '在当前目录启动交互式会话（也可简写 mtk）' },
  { cmd: 'mtk -c', desc: '继续当前目录最近一次会话（含桌面端会话）' },
  { cmd: 'mutark -p "总结最近一次 git 提交"', desc: '无头单次执行并输出结果后退出' },
  { cmd: 'mutark doctor --probe', desc: '诊断运行环境、代理与模型连通性' },
  { cmd: 'mutark sessions list', desc: '列出与桌面端共享的全部会话' },
  { cmd: 'mutark mcp list', desc: '查看已配置的 MCP 服务器' },
]

export function TerminalCliTab({ cwd }: { cwd: string }) {
  const hostAvailable = isTerminalHostAvailable()
  const config = useTerminalStore(s => s.config)
  const availableShells = useTerminalStore(s => s.availableShells)
  const cliStatus = useTerminalStore(s => s.cliStatus)
  const loadConfig = useTerminalStore(s => s.loadConfig)
  const updateConfig = useTerminalStore(s => s.updateConfig)
  const refreshCliStatus = useTerminalStore(s => s.refreshCliStatus)
  const installCliToPath = useTerminalStore(s => s.installCliToPath)
  const uninstallCliFromPath = useTerminalStore(s => s.uninstallCliFromPath)

  const isWindows = typeof navigator !== 'undefined' && /Win/i.test(navigator.platform || navigator.userAgent)

  // 外观表单状态
  const [fontFamily, setFontFamily] = useState(config.fontFamily)
  const [fontSize, setFontSize] = useState(config.fontSize)
  const [fontSaving, setFontSaving] = useState(false)
  const [fontMsg, setFontMsg] = useState<{ ok: boolean; text: string } | null>(null)

  // 启动 Shell 表单状态
  const [startupShell, setStartupShell] = useState<StartupShellKind>(config.startupShell)
  const [customShellPath, setCustomShellPath] = useState(config.customShellPath)
  const [shellSaving, setShellSaving] = useState(false)
  const [shellMsg, setShellMsg] = useState<{ ok: boolean; text: string } | null>(null)

  // Bash 路径表单状态
  const [bashPath, setBashPath] = useState(config.bashPath ?? '')
  const [bashSaving, setBashSaving] = useState(false)
  const [bashMsg, setBashMsg] = useState<{ ok: boolean; text: string } | null>(null)

  // CLI PATH 安装状态
  const [cliBusy, setCliBusy] = useState(false)
  const [cliMsg, setCliMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [copiedCmd, setCopiedCmd] = useState<string | null>(null)

  useEffect(() => {
    void loadConfig()
    void refreshCliStatus()
  }, [loadConfig, refreshCliStatus])

  useEffect(() => {
    setFontFamily(config.fontFamily)
    setFontSize(config.fontSize)
    setStartupShell(config.startupShell)
    setCustomShellPath(config.customShellPath)
    setBashPath(config.bashPath ?? '')
  }, [config])

  const copyCommand = async (text: string) => {
    try {
      if (window.mutarkHost?.copyText) await window.mutarkHost.copyText(text)
      else await navigator.clipboard.writeText(text)
      setCopiedCmd(text)
      window.setTimeout(() => setCopiedCmd(cur => (cur === text ? null : cur)), 1600)
    } catch {
      /* ignore */
    }
  }

  const handleInstallPath = async () => {
    setCliBusy(true)
    setCliMsg(null)
    try {
      const next = await installCliToPath()
      setCliMsg({
        ok: true,
        text: next?.inUserPath
          ? '已将 mutark 与 mtk 添加到当前用户 PATH（新开的终端窗口立即生效）。'
          : '已生成命令脚本，请重新打开系统终端生效。',
      })
    } catch (err) {
      setCliMsg({ ok: false, text: (err as Error).message })
    } finally {
      setCliBusy(false)
    }
  }

  const handleUninstallPath = async () => {
    setCliBusy(true)
    setCliMsg(null)
    try {
      await uninstallCliFromPath()
      setCliMsg({
        ok: true,
        text: '已从系统用户 PATH 移除（内嵌终端仍可直接使用 mutark / mtk）。',
      })
    } catch (err) {
      setCliMsg({ ok: false, text: (err as Error).message })
    } finally {
      setCliBusy(false)
    }
  }

  const handleSaveFont = async (nextFamily: string, nextSize: number) => {
    setFontSaving(true)
    setFontMsg(null)
    try {
      await updateConfig({ fontFamily: nextFamily.trim(), fontSize: nextSize })
      setFontMsg({ ok: true, text: '字体设置已保存并实时应用到已打开终端。' })
    } catch (err) {
      setFontMsg({ ok: false, text: (err as Error).message })
    } finally {
      setFontSaving(false)
    }
  }

  const handleSaveShell = async () => {
    setShellSaving(true)
    setShellMsg(null)
    try {
      const trimmed = customShellPath.trim()
      if (startupShell === 'custom' && !trimmed) {
        throw new Error('保存前请先填写自定义 Shell 路径。')
      }
      await updateConfig({ startupShell, customShellPath: trimmed })
      setShellMsg({ ok: true, text: '已保存。重启终端或新开终端后生效。' })
    } catch (err) {
      setShellMsg({ ok: false, text: (err as Error).message })
    } finally {
      setShellSaving(false)
    }
  }

  const handleSaveBashPath = async (nextPath: string | null) => {
    setBashSaving(true)
    setBashMsg(null)
    try {
      await updateConfig({ bashPath: nextPath })
      setBashMsg({
        ok: true,
        text: nextPath ? '已保存 Bash 路径（重启终端与后续工具调用生效）。' : '已恢复默认。',
      })
    } catch (err) {
      setBashMsg({ ok: false, text: (err as Error).message })
    } finally {
      setBashSaving(false)
    }
  }

  const handleBrowseFile = async (title: string, onSelect: (picked: string) => void) => {
    const picked = await window.mutarkHost?.pickShellFile?.(title)
    if (picked) onSelect(picked)
  }

  const shellOptions = (
    availableShells.length > 0
      ? availableShells
      : [
          { id: 'system' as const, label: '系统默认', path: null, available: true },
          { id: 'pwsh' as const, label: 'PowerShell 7 (pwsh)', path: null, available: true },
          { id: 'powershell' as const, label: 'Windows PowerShell', path: null, available: true },
          { id: 'cmd' as const, label: '命令提示符 (CMD)', path: null, available: true },
          { id: 'git-bash' as const, label: 'Git Bash', path: null, available: true },
          { id: 'custom' as const, label: '自定义可执行文件', path: null, available: true },
        ]
  ).map(s => ({
    value: s.id,
    icon: <IconTerminal size={14} />,
    label: s.label,
    description: s.path ? `${SHELL_DESCRIPTIONS[s.id]}（${s.path}）` : SHELL_DESCRIPTIONS[s.id],
    ...(!s.available && s.id !== 'custom' ? { badge: '未检测', badgeTone: 'warn' as const } : {}),
  }))

  const activeShellOption = shellOptions.find(o => o.value === startupShell)

  return (
    <section className="settings-section term-cli-page">
      <div>
        <h3 style={{ margin: 0, fontSize: 16 }}>终端与 CLI</h3>
        <p className="provider-desc" style={{ marginTop: 4 }}>
          在桌面端内直接运行宿主机 Shell 命令与 Mutark CLI（主命令 <code>mutark</code>，短别名 <code>mtk</code>）。
          CLI 与桌面端共享同一套模型供应商、Skills、Plugins、MCP、代理与历史会话，无需重复配置。
        </p>
      </div>

      {/* 1. Mutark CLI 与系统 PATH 管理 */}
      <div className="term-cli-card">
        <div className="term-cli-card-head">
          <div>
            <div className="term-cli-card-title">Mutark CLI（mutark / mtk）</div>
            <div className="term-cli-card-desc">
              内嵌终端已自动注入命令路径，开箱即用；安装到当前用户 PATH 后，可在外部 Windows Terminal / PowerShell / CMD / Git Bash 中直接运行 <code>mutark</code> 或 <code>mtk</code>（免管理员权限）。
            </div>
          </div>
          {hostAvailable && cliStatus && (
            <span className={`term-cli-badge ${cliStatus.inUserPath ? 'ok' : 'warn'}`}>
              {cliStatus.inUserPath ? '● 已安装到用户 PATH' : '○ 仅内嵌终端可用'}
            </span>
          )}
        </div>

        {hostAvailable && cliStatus && (
          <div className="term-cli-row">
            <div className="term-cli-row-label">
              <strong>命令目录</strong>
              <span style={{ fontFamily: 'var(--font-mono)' }}>
                {cliStatus.binDir}（命令：{cliStatus.commands.join(' / ')}）
              </span>
            </div>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <button
                type="button"
                className="settings-btn"
                disabled={cliBusy}
                onClick={() => void copyCommand(cliStatus.binDir)}
              >
                {copiedCmd === cliStatus.binDir ? '✓ 已复制路径' : '复制目录'}
              </button>
              {cliStatus.inUserPath ? (
                <button
                  type="button"
                  className="settings-btn"
                  disabled={cliBusy}
                  onClick={() => void handleUninstallPath()}
                >
                  {cliBusy ? '处理中…' : '从用户 PATH 移除'}
                </button>
              ) : (
                <button
                  type="button"
                  className="settings-btn primary"
                  disabled={cliBusy}
                  onClick={() => void handleInstallPath()}
                >
                  {cliBusy ? '安装中…' : '安装 mutark / mtk 到系统 PATH'}
                </button>
              )}
            </div>
          </div>
        )}

        {cliMsg && (
          <div className={`settings-probe ${cliMsg.ok ? 'ok' : 'err'}`}>
            {cliMsg.ok ? '✓' : '✗'} {cliMsg.text}
          </div>
        )}

        <div className="term-cli-cmd-grid">
          {CLI_EXAMPLES.map(item => (
            <div key={item.cmd} className="term-cli-cmd-chip" title={item.desc}>
              <code>{item.cmd}</code>
              <button
                type="button"
                className="terminal-icon-btn"
                style={{ height: 22, fontSize: 11 }}
                onClick={() => void copyCommand(item.cmd)}
              >
                {copiedCmd === item.cmd ? '已复制' : '复制'}
              </button>
            </div>
          ))}
        </div>
      </div>

      {/* 2. 终端外观（字体族 + 字号） */}
      <div className="term-cli-card">
        <div className="term-cli-card-head">
          <div>
            <div className="term-cli-card-title">终端外观</div>
            <div className="term-cli-card-desc">
              保存后立即应用于所有已打开的终端，聊天区字体不受影响。配色自动随浅色 / 深色主题切换。
            </div>
          </div>
        </div>

        <div className="term-cli-row">
          <div className="term-cli-row-label">
            <strong>终端字体族</strong>
            <span>可填写已安装的 Nerd Font（如 MesloLGS NF、JetBrainsMono NF），留空使用默认等宽字体。</span>
          </div>
          <input
            style={{
              width: 240,
              height: 34,
              padding: '0 10px',
              borderRadius: 'var(--r-md)',
              border: '1px solid var(--border)',
              background: 'var(--bg)',
              color: 'var(--text)',
              fontFamily: 'var(--font-mono)',
              fontSize: 12.5,
            }}
            value={fontFamily}
            placeholder="MesloLGS NF"
            disabled={!hostAvailable || fontSaving}
            onChange={e => {
              setFontFamily(e.target.value)
              setFontMsg(null)
            }}
          />
        </div>

        <div className="term-cli-row">
          <div className="term-cli-row-label">
            <strong>终端字号</strong>
            <span>范围 {MIN_TERMINAL_FONT_SIZE}px – {MAX_TERMINAL_FONT_SIZE}px，默认 {DEFAULT_TERMINAL_FONT_SIZE}px。</span>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <input
              type="range"
              min={MIN_TERMINAL_FONT_SIZE}
              max={MAX_TERMINAL_FONT_SIZE}
              step={1}
              value={fontSize}
              disabled={!hostAvailable || fontSaving}
              onChange={e => {
                setFontSize(Number(e.target.value))
                setFontMsg(null)
              }}
              style={{ width: 160, accentColor: 'var(--accent)', cursor: 'pointer' }}
            />
            <span style={{ fontFamily: 'var(--font-mono)', fontSize: 12, minWidth: 38 }}>
              {fontSize}px
            </span>
          </div>
        </div>

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, alignItems: 'center' }}>
          {fontMsg && (
            <span style={{ marginRight: 'auto', fontSize: 12, color: fontMsg.ok ? 'var(--green)' : 'var(--red)' }}>
              {fontMsg.ok ? '✓ ' : '✗ '}
              {fontMsg.text}
            </span>
          )}
          <button
            type="button"
            className="settings-btn"
            disabled={!hostAvailable || fontSaving}
            onClick={() => void handleSaveFont('', DEFAULT_TERMINAL_FONT_SIZE)}
          >
            重置字体
          </button>
          <button
            type="button"
            className="settings-btn primary"
            disabled={!hostAvailable || fontSaving}
            onClick={() => void handleSaveFont(fontFamily, fontSize)}
          >
            {fontSaving ? '保存中…' : '保存字体设置'}
          </button>
        </div>
      </div>

      {/* 3. 启动 Shell 与 Bash 路径（Windows，完整还原 cc-haha） */}
      {isWindows && hostAvailable && (
        <>
          <div className="term-cli-card">
            <div className="term-cli-card-head">
              <div>
                <div className="term-cli-card-title">启动 Shell</div>
                <div className="term-cli-card-desc">用于新开的终端会话，以及点击重启后的终端。</div>
              </div>
            </div>

            <div className="settings-field">
              <span>默认启动 Shell</span>
              <RichSelect
                fullWidth
                direction="down"
                value={startupShell}
                onChange={v => {
                  setStartupShell(v as StartupShellKind)
                  setShellMsg(null)
                }}
                triggerLabel={activeShellOption?.label ?? startupShell}
                options={shellOptions}
              />
            </div>

            {startupShell === 'custom' && (
              <div className="settings-field">
                <span>自定义 Shell 绝对路径</span>
                <div style={{ display: 'flex', gap: 8 }}>
                  <input
                    style={{ flex: 1, fontFamily: 'var(--font-mono)' }}
                    value={customShellPath}
                    placeholder="C:\Program Files\PowerShell\7\pwsh.exe"
                    onChange={e => {
                      setCustomShellPath(e.target.value)
                      setShellMsg(null)
                    }}
                  />
                  <button
                    type="button"
                    className="settings-btn"
                    title="浏览选择 Shell 可执行文件"
                    onClick={() => void handleBrowseFile('选择自定义 Shell 可执行文件', p => setCustomShellPath(p))}
                  >
                    <IconFolderOpen size={14} /> 浏览
                  </button>
                </div>
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, alignItems: 'center' }}>
              {shellMsg && (
                <span style={{ marginRight: 'auto', fontSize: 12, color: shellMsg.ok ? 'var(--green)' : 'var(--red)' }}>
                  {shellMsg.ok ? '✓ ' : '✗ '}
                  {shellMsg.text}
                </span>
              )}
              <button
                type="button"
                className="settings-btn primary"
                disabled={shellSaving}
                onClick={() => void handleSaveShell()}
              >
                {shellSaving ? '保存中…' : '保存 Shell'}
              </button>
            </div>
          </div>

          <div className="term-cli-card">
            <div className="term-cli-card-head">
              <div>
                <div className="term-cli-card-title">Bash 路径</div>
                <div className="term-cli-card-desc">
                  Windows 下默认使用 CMD / PowerShell。如果工具需要调用 grep、sed、awk 等 Unix 命令，请在此配置 Bash 可执行文件路径（如 Git Bash：<code>C:\Program Files\Git\bin\bash.exe</code>）。
                </div>
              </div>
            </div>

            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
              <input
                style={{
                  flex: 1,
                  minWidth: 220,
                  height: 34,
                  padding: '0 10px',
                  borderRadius: 'var(--r-md)',
                  border: '1px solid var(--border)',
                  background: 'var(--bg)',
                  color: 'var(--text)',
                  fontFamily: 'var(--font-mono)',
                  fontSize: 12.5,
                }}
                value={bashPath}
                placeholder="C:\Program Files\Git\bin\bash.exe"
                onChange={e => {
                  setBashPath(e.target.value)
                  setBashMsg(null)
                }}
              />
              <button
                type="button"
                className="settings-btn"
                title="浏览选择 Bash 可执行文件"
                onClick={() => void handleBrowseFile('选择 Bash 可执行文件', p => setBashPath(p))}
              >
                <IconFolderOpen size={14} /> 浏览
              </button>
              <button
                type="button"
                className="settings-btn primary"
                disabled={bashSaving}
                onClick={() => void handleSaveBashPath(bashPath.trim() || null)}
              >
                {bashSaving ? '保存中…' : '保存'}
              </button>
              <button
                type="button"
                className="settings-btn"
                disabled={bashSaving || !config.bashPath}
                onClick={() => void handleSaveBashPath(null)}
              >
                恢复默认
              </button>
            </div>

            {bashMsg && (
              <div className={`settings-probe ${bashMsg.ok ? 'ok' : 'err'}`}>
                {bashMsg.ok ? '✓' : '✗'} {bashMsg.text}
              </div>
            )}
          </div>
        </>
      )}

      {/* 4. 内嵌实时终端沙盒（对标 cc-haha 设置页底部直接可用的交互式终端） */}
      <div className="term-cli-card" style={{ padding: 12 }}>
        <div className="term-cli-card-head" style={{ padding: '0 4px' }}>
          <div>
            <div className="term-cli-card-title">宿主机交互终端</div>
            <div className="term-cli-card-desc">
              可直接运行 <code>mutark doctor</code>、<code>mtk --version</code>、<code>mutark mcp list</code> 或任意本机命令。在会话中可按 <code>Ctrl+`</code> 随时呼出底部终端。
            </div>
          </div>
        </div>
        <div className="term-cli-sandbox-wrap">
          <TerminalView standalone active cwd={cwd} />
        </div>
      </div>
    </section>
  )
}
