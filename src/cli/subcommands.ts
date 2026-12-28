/**
 * Mutark CLI 管理子命令：
 *   - sessions [list | show <id> | delete <id>]
 *   - providers / models
 *   - skills [list]
 *   - plugins [list]
 *   - mcp [list | add | remove]
 *   - doctor [--probe]
 *   - server [status | start]
 */

import { existsSync } from 'node:fs'
import { homedir } from 'node:os'
import { join, resolve } from 'node:path'
import { spawnSync } from 'node:child_process'
import { SessionManager } from '../runtime/server/SessionManager.js'
import { loadProviderCatalog } from '../runtime/persist/providerCatalog.js'
import { loadRuntimeSettings, getDetectedSystemProxySummary } from '../runtime/persist/runtimeSettings.js'
import { loadStoragePaths } from '../runtime/persist/storagePaths.js'
import { loadAll as loadAllSkills } from '../runtime/skills/registry.js'
import { builtinPluginsRoot, loadAllPlugins } from '../runtime/plugins/registry.js'
import { loadMcpServers, maskMcpServerSecrets, removeMcpServer, upsertMcpServer } from '../runtime/mcp/config.js'
import { testConnection } from '../runtime/proxy/probe.js'
import type { CliSubcommand } from './args.js'
import { createAnsi } from './ansi.js'
import { resolveCliProvider } from './providerResolver.js'
import { normalizeCwdKey, readConfiguredBashPath } from './sessionBridge.js'

function readFlag(args: readonly string[], flag: string): string | undefined {
  for (let i = 0; i < args.length; i += 1) {
    const a = args[i]
    if (a === flag) return args[i + 1]
    if (a?.startsWith(`${flag}=`)) return a.slice(flag.length + 1)
  }
  return undefined
}

function collectFlags(args: readonly string[], flag: string): string[] {
  const out: string[] = []
  for (let i = 0; i < args.length; i += 1) {
    const a = args[i]
    if (a === flag && args[i + 1] !== undefined) {
      out.push(args[i + 1]!)
      i += 1
    } else if (a?.startsWith(`${flag}=`)) {
      out.push(a.slice(flag.length + 1))
    }
  }
  return out
}

function fmtTime(ms: number): string {
  try {
    return new Date(ms).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return new Date(ms).toISOString()
  }
}

export async function runCliSubcommand(
  subcommand: CliSubcommand,
  args: readonly string[],
  version: string,
): Promise<number> {
  const ansi = createAnsi()
  const json = args.includes('--json')

  switch (subcommand) {
    case 'sessions':
      return runSessionsCmd(args, json, ansi)
    case 'providers':
    case 'models':
      return runProvidersCmd(json, ansi)
    case 'skills':
      return runSkillsCmd(args, json, ansi)
    case 'plugins':
      return runPluginsCmd(json, ansi)
    case 'mcp':
      return runMcpCmd(args, json, ansi)
    case 'doctor':
      return runDoctorCmd(args, json, ansi, version)
    case 'server':
      return runServerCmd(args, json, ansi)
  }
}

async function runSessionsCmd(args: readonly string[], json: boolean, ansi: ReturnType<typeof createAnsi>): Promise<number> {
  const action = args[0] && !args[0].startsWith('-') ? args[0] : 'list'
  const manager = new SessionManager()
  try {
    if (action === 'list') {
      let rows = manager.listVisibleSessions()
      const cwdFilter = readFlag(args, '--cwd')
      if (cwdFilter) {
        const want = normalizeCwdKey(resolve(cwdFilter))
        rows = rows.filter(r => normalizeCwdKey(r.cwd) === want)
      }
      const limitRaw = readFlag(args, '--limit')
      const limit = limitRaw ? Math.max(1, Number.parseInt(limitRaw, 10) || 20) : 20
      const sliced = rows.slice(0, limit)
      if (json) {
        console.log(JSON.stringify({ total: rows.length, sessions: sliced }, null, 2))
        return 0
      }
      if (sliced.length === 0) {
        console.log('暂无会话记录。')
        return 0
      }
      console.log(ansi.bold(`共 ${rows.length} 个会话（显示最近 ${sliced.length} 条）：`))
      for (const s of sliced) {
        const title = (s.title || '未命名会话').replace(/\s+/g, ' ').slice(0, 48)
        console.log(
          `  ${ansi.cyan(s.id.slice(0, 8))}  ${ansi.bold(title)}  ${ansi.dim(`[${s.model ?? '-'}]`)}  ${ansi.gray(fmtTime(s.updatedAt))}`,
        )
        console.log(`            ${ansi.dim(s.cwd)}`)
      }
      return 0
    }

    if (action === 'show') {
      const target = args[1]
      if (!target) {
        console.error('用法：mutark sessions show <session-id>')
        return 1
      }
      const row = manager.listVisibleSessions().find(r => r.id === target || r.id.startsWith(target))
      if (!row) {
        console.error(`未找到会话：${target}`)
        return 1
      }
      const events = await manager.replaySince(row.id, 0)
      if (json) {
        console.log(JSON.stringify({ session: row, eventCount: events.length, events }, null, 2))
        return 0
      }
      console.log(`${ansi.bold('会话 ID')}: ${row.id}`)
      console.log(`${ansi.bold('标题')}: ${row.title || '未命名'}`)
      console.log(`${ansi.bold('目录')}: ${row.cwd}`)
      console.log(`${ansi.bold('模型')}: ${row.model || '-'}`)
      console.log(`${ansi.bold('更新时间')}: ${fmtTime(row.updatedAt)}`)
      console.log(`${ansi.bold('事件数')}: ${events.length}`)
      return 0
    }

    if (action === 'delete' || action === 'rm') {
      const target = args[1]
      if (!target) {
        console.error('用法：mutark sessions delete <session-id>')
        return 1
      }
      const row = manager.listVisibleSessions().find(r => r.id === target || r.id.startsWith(target))
      if (!row) {
        console.error(`未找到会话：${target}`)
        return 1
      }
      await manager.deleteSession(row.id)
      if (json) console.log(JSON.stringify({ ok: true, deletedId: row.id }))
      else console.log(`${ansi.green('✓')} 已删除会话 ${row.id} (${row.title || '未命名'})`)
      return 0
    }

    console.error(`未知 sessions 子命令：${action}（支持 list | show | delete）`)
    return 1
  } finally {
    await manager.shutdown().catch(() => {})
  }
}

function runProvidersCmd(json: boolean, ansi: ReturnType<typeof createAnsi>): number {
  const catalog = loadProviderCatalog()
  const safeList = catalog.providers.map(p => ({
    id: p.id,
    name: p.name,
    providerId: p.providerId,
    apiFormat: p.apiFormat,
    baseURL: p.baseURL ?? null,
    defaultModel: p.defaultModel,
    models: p.models ?? [],
    hasApiKey: Boolean(p.apiKey),
    isDefault: p.id === catalog.defaultId,
  }))
  if (json) {
    console.log(JSON.stringify({ defaultId: catalog.defaultId, providers: safeList }, null, 2))
    return 0
  }
  if (safeList.length === 0) {
    console.log('桌面端尚未同步供应商配置。请在 Mutark 桌面端「设置 → 模型与供应商」中保存，或使用环境变量。')
    return 0
  }
  console.log(ansi.bold(`已同步供应商（${safeList.length}）：`))
  for (const p of safeList) {
    const tag = p.isDefault ? ansi.green(' [默认]') : ''
    const keyTag = p.hasApiKey ? ansi.green('Key已配置') : ansi.yellow('无Key')
    console.log(`  - ${ansi.bold(p.name)}${tag}  id=${ansi.cyan(p.id)}  format=${p.apiFormat}  ${keyTag}`)
    console.log(`    默认模型：${p.defaultModel || '-'}  ${p.baseURL ? ansi.dim(p.baseURL) : ''}`)
  }
  return 0
}

function runSkillsCmd(args: readonly string[], json: boolean, ansi: ReturnType<typeof createAnsi>): number {
  const cwd = resolve(readFlag(args, '--cwd') || process.cwd())
  const baseDir = join(homedir(), '.mutark')
  const skills = loadAllSkills({ cwd, baseDir })
  if (json) {
    console.log(JSON.stringify({ cwd, skills }, null, 2))
    return 0
  }
  if (skills.length === 0) {
    console.log('未发现可用技能。')
    return 0
  }
  console.log(ansi.bold(`已发现技能（${skills.length}）：`))
  for (const s of skills) {
    const state = s.enabled ? ansi.green('启用') : ansi.dim('停用')
    console.log(`  /${ansi.cyan(s.name)}  [${state}]  ${ansi.dim(s.source)}  ${s.description || ''}`)
  }
  return 0
}

function runPluginsCmd(json: boolean, ansi: ReturnType<typeof createAnsi>): number {
  const plugins = loadAllPlugins({ builtinDir: builtinPluginsRoot() })
  if (json) {
    console.log(JSON.stringify({ plugins }, null, 2))
    return 0
  }
  if (plugins.length === 0) {
    console.log('未发现已安装插件。')
    return 0
  }
  console.log(ansi.bold(`插件列表（${plugins.length}）：`))
  for (const p of plugins) {
    const state = p.enabled ? ansi.green('启用') : ansi.dim('停用')
    console.log(`  ${ansi.bold(p.name)}  [${state}]  v${p.version ?? '-'}  ${ansi.dim(p.description ?? '')}`)
  }
  return 0
}

function runMcpCmd(args: readonly string[], json: boolean, ansi: ReturnType<typeof createAnsi>): number {
  const action = args[0] && !args[0].startsWith('-') ? args[0] : 'list'

  if (action === 'list') {
    const servers = loadMcpServers().map(maskMcpServerSecrets)
    if (json) {
      console.log(JSON.stringify({ servers }, null, 2))
      return 0
    }
    if (servers.length === 0) {
      console.log('尚未配置 MCP 服务器（配置文件：~/.mutark/mcp.json）。')
      return 0
    }
    console.log(ansi.bold(`MCP 服务器（${servers.length}）：`))
    for (const s of servers) {
      const state = s.enabled ? ansi.green('启用') : ansi.dim('停用')
      const target = s.transport === 'http'
        ? s.url ?? ''
        : [s.command ?? '', ...(s.args ?? [])].join(' ')
      console.log(`  - ${ansi.bold(s.name)} (${ansi.cyan(s.id)}) [${state}] ${s.transport}: ${ansi.dim(target)}`)
    }
    return 0
  }

  if (action === 'add') {
    const name = args[1] && !args[1].startsWith('-') ? args[1] : readFlag(args, '--name')
    if (!name) {
      console.error('用法：mutark mcp add <名称> --command <命令> [--arg <参数>...] | --url <HTTP端点>')
      return 1
    }
    const url = readFlag(args, '--url')
    const command = readFlag(args, '--command')
    const cmdArgs = collectFlags(args, '--arg')
    const description = readFlag(args, '--description')
    const saved = upsertMcpServer({
      name,
      transport: url ? 'http' : 'stdio',
      enabled: true,
      ...(url ? { url } : { command, args: cmdArgs }),
      ...(description ? { description } : {}),
    })
    if (json) console.log(JSON.stringify({ ok: true, server: maskMcpServerSecrets(saved) }, null, 2))
    else console.log(`${ansi.green('✓')} 已保存 MCP 服务器 "${saved.name}" (${saved.id})`)
    return 0
  }

  if (action === 'remove' || action === 'rm' || action === 'delete') {
    const id = args[1]
    if (!id) {
      console.error('用法：mutark mcp remove <id>')
      return 1
    }
    const removed = removeMcpServer(id)
    if (!removed) {
      console.error(`未找到 MCP 服务器：${id}`)
      return 1
    }
    if (json) console.log(JSON.stringify({ ok: true, removedId: id }))
    else console.log(`${ansi.green('✓')} 已移除 MCP 服务器 ${id}`)
    return 0
  }

  console.error(`未知 mcp 子命令：${action}（支持 list | add | remove）`)
  return 1
}

async function runDoctorCmd(
  args: readonly string[],
  json: boolean,
  ansi: ReturnType<typeof createAnsi>,
  version: string,
): Promise<number> {
  const probe = args.includes('--probe')
  const home = homedir()
  const storage = loadStoragePaths(home)
  const settings = loadRuntimeSettings(home)
  const mcpCount = loadMcpServers(home).length
  const skillsCount = loadAllSkills({
    cwd: process.cwd(),
    baseDir: join(home, '.mutark'),
  }).length
  const pluginsCount = loadAllPlugins({ builtinDir: builtinPluginsRoot() }).length
  const bashPath = readConfiguredBashPath(home)
  const binDir = join(home, '.mutark', 'bin')
  const pathKey = process.platform === 'win32'
    ? Object.keys(process.env).find(k => k.toLowerCase() === 'path') ?? 'Path'
    : 'PATH'
  const delim = process.platform === 'win32' ? ';' : ':'
  const inPath = (process.env[pathKey] ?? '')
    .split(delim)
    .some(p => p.trim().replace(/[\\/]+$/, '').toLowerCase() === binDir.replace(/[\\/]+$/, '').toLowerCase())

  let providerInfo: { ok: boolean; label?: string; model?: string; source?: string; error?: string; probe?: { ok: boolean; detail: string } }
  try {
    const resolved = resolveCliProvider({ homeDir: home })
    providerInfo = {
      ok: true,
      label: resolved.label,
      model: resolved.model,
      source: resolved.source,
    }
    if (probe) {
      const res = await testConnection({
        apiFormat: resolved.provider.apiFormat,
        apiKey: resolved.provider.apiKey,
        baseURL: resolved.provider.baseURL,
        model: resolved.model,
      })
      providerInfo.probe = {
        ok: res.ok,
        detail: res.ok ? `连通正常 (${res.latencyMs ?? 0}ms)` : (res.error ?? '连通失败'),
      }
    }
  } catch (err) {
    providerInfo = { ok: false, error: (err as Error).message }
  }

  const gitCheck = spawnSync('git', ['--version'], { encoding: 'utf8', timeout: 2000, windowsHide: true })
  const report = {
    version,
    platform: `${process.platform}/${process.arch}`,
    cwd: process.cwd(),
    cliBinDir: binDir,
    cliInPath: inPath,
    provider: providerInfo,
    proxy: {
      mode: settings.proxyMode,
      url: settings.proxyUrl ?? getDetectedSystemProxySummary() ?? null,
    },
    shell: {
      defaultShell: process.platform === 'win32' ? (process.env.COMSPEC || 'powershell.exe') : (process.env.SHELL || '/bin/bash'),
      configuredBashPath: bashPath,
      configuredBashExists: bashPath ? existsSync(bashPath) : null,
      gitVersion: gitCheck.status === 0 ? gitCheck.stdout.trim() : null,
    },
    extensions: {
      skillsDir: storage.skillsDir,
      skillsCount,
      pluginsDir: storage.pluginsDir,
      pluginsCount,
      mcpConfigPath: storage.mcpConfigPath,
      mcpCount,
    },
  }

  if (json) {
    console.log(JSON.stringify(report, null, 2))
    return providerInfo.ok ? 0 : 1
  }

  const okIcon = ansi.green('✓')
  const warnIcon = ansi.yellow('!')
  const errIcon = ansi.red('✗')

  console.log(ansi.bold(`Mutark Doctor (v${version})`))
  console.log(`  ${okIcon} 系统环境：${report.platform}  工作目录：${report.cwd}`)
  console.log(`  ${inPath ? okIcon : warnIcon} CLI PATH：${binDir}（${inPath ? '已在当前 PATH 中' : '未在当前 PATH 中，可在桌面端「设置 → 终端与 CLI」一键安装'}）`)
  if (providerInfo.ok) {
    console.log(`  ${okIcon} 模型供应商：${providerInfo.label} · ${ansi.cyan(providerInfo.model ?? '')}（来源：${providerInfo.source}）`)
    if (providerInfo.probe) {
      console.log(`  ${providerInfo.probe.ok ? okIcon : errIcon} 连通性探测：${providerInfo.probe.detail}`)
    }
  } else {
    console.log(`  ${errIcon} 模型供应商：未配置（${providerInfo.error?.split('\n')[0]}）`)
  }
  console.log(`  ${okIcon} 网络代理：mode=${report.proxy.mode}${report.proxy.url ? ` (${report.proxy.url})` : ''}`)
  console.log(
    `  ${okIcon} Shell / Git：${report.shell.defaultShell}` +
      (bashPath ? ` · Bash=${bashPath}${report.shell.configuredBashExists ? '' : ' (路径不存在!)'}` : '') +
      (report.shell.gitVersion ? ` · ${report.shell.gitVersion}` : ' · 未检测到 git'),
  )
  console.log(
    `  ${okIcon} 扩展资产：Skills=${skillsCount}  Plugins=${pluginsCount}  MCP=${mcpCount}`,
  )
  if (!probe) {
    console.log(ansi.dim('\n提示：传入 `mutark doctor --probe` 可实际测试模型 API 连通性。'))
  }
  return providerInfo.ok ? 0 : 1
}

async function runServerCmd(args: readonly string[], json: boolean, ansi: ReturnType<typeof createAnsi>): Promise<number> {
  const action = args[0] && !args[0].startsWith('-') ? args[0] : 'status'

  if (action === 'status') {
    const baseUrl = (readFlag(args, '--url') || 'http://127.0.0.1:3456').replace(/\/+$/, '')
    try {
      const res = await fetch(`${baseUrl}/health`, { signal: AbortSignal.timeout(4000) })
      const body = await res.json().catch(() => null)
      if (json) {
        console.log(JSON.stringify({ ok: res.ok, url: baseUrl, health: body }, null, 2))
      } else {
        console.log(`${res.ok ? ansi.green('✓ 在线') : ansi.red('✗ 异常')}  ${baseUrl}`)
        if (body) console.log(ansi.dim(JSON.stringify(body)))
      }
      return res.ok ? 0 : 1
    } catch (err) {
      if (json) console.log(JSON.stringify({ ok: false, url: baseUrl, error: (err as Error).message }))
      else console.error(`${ansi.red('✗ 不可达')} ${baseUrl}：${(err as Error).message}`)
      return 1
    }
  }

  if (action === 'start') {
    const host = readFlag(args, '--host') || '127.0.0.1'
    const port = readFlag(args, '--port') || '3456'
    process.env.MUTARK_HOST = host
    process.env.MUTARK_PORT = port
    if (!process.env.MUTARK_TOKEN) {
      process.env.MUTARK_ALLOW_INSECURE_DEV = '1'
    }
    const { startHeadlessRuntimeServer } = await import('../runtime/server/index.js')
    await startHeadlessRuntimeServer()
    return 0
  }

  console.error(`未知 server 子命令：${action}（支持 status | start）`)
  return 1
}
