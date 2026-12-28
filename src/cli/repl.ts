/**
 * Mutark CLI 交互式会话 REPL
 *
 * 完整对标 cc-haha CLI 真实终端交互体验：
 *   - 复用桌面端 SessionManager（~/.mutark/sessions & index.sqlite & provider-catalog & Skills/MCP）
 *   - ANSI 流式增量输出 + 思考过程指示 + 工具调用 Spinner / 摘要 / 耗时
 *   - 交互式工具权限审批（[y] 允许 / [a] 本次会话总是允许 / [n] 拒绝）
 *   - 交互式 AskUserQuestion / PlanApproval 回复
 *   - 完整斜杠命令：/help /model /mode /resume /compact /clear /usage /undo /skills /mcp /exit + 任意已安装 Skill
 *   - Ctrl+C 优雅中断当前生成（空闲连按两次退出）
 */

import readline from 'node:readline/promises'
import type {
  AskUserRequestPayload,
  ContentDeltaPayload,
  MessageCompletePayload,
  MutarkEvent,
  PermissionRequestPayload,
  ToolResultPayload,
  ToolUseCompletePayload,
  TokenUsage,
} from '../runtime/shared/events.js'
import type { PermissionMode } from '../runtime/permissions/mode.js'
import type { SessionRow } from '../runtime/persist/sqlite.js'
import { SessionManager } from '../runtime/server/SessionManager.js'
import { parseSlash } from '../runtime/skills/command.js'
import { expandSkillBody } from '../runtime/tools/skill.js'
import { normalizeCliPermissionMode, type ParsedCliArgs } from './args.js'
import { CliSpinner, createAnsi, formatToolInputBrief, summarizeToolPreview } from './ansi.js'
import { listCatalogProviders, resolveCliProvider, type ResolvedCliProvider } from './providerResolver.js'
import { openCliSession, resolveWorkingDir } from './sessionBridge.js'

const VERSION_LABEL = '0.1.0'

export async function runInteractiveRepl(parsed: ParsedCliArgs): Promise<number> {
  const ansi = createAnsi()
  const cwd = resolveWorkingDir(parsed.cwd)
  let resolvedProvider: ResolvedCliProvider = resolveCliProvider({
    providerSelector: parsed.provider,
    modelOverride: parsed.model,
  })
  let permissionMode: PermissionMode =
    parsed.permissionMode ?? (parsed.dangerouslySkipPermissions ? 'bypassPermissions' : 'default')

  const rl = readline.createInterface({
    input: process.stdin,
    output: process.stdout,
    terminal: Boolean(process.stdin.isTTY),
  })

  const manager = new SessionManager()
  let sessionId = ''
  let sessionCwd = cwd
  let turnRunning = false
  let lastIdleSigintAt = 0
  let totalUsage: TokenUsage = { inputTokens: 0, outputTokens: 0, cacheReadTokens: 0, cacheWriteTokens: 0 }
  let userTurnCount = 0

  const pickSessionInteractive = async (candidates: SessionRow[]): Promise<string | null> => {
    console.log(ansi.bold('\n选择要恢复的历史会话：'))
    candidates.forEach((s, idx) => {
      const title = (s.title || '未命名会话').replace(/\s+/g, ' ').slice(0, 44)
      const time = new Date(s.updatedAt).toLocaleString('zh-CN', { hour12: false })
      console.log(`  ${ansi.cyan(String(idx + 1).padStart(2))}. ${ansi.bold(title)}  ${ansi.dim(`[${s.id.slice(0, 8)} · ${s.model ?? '-'}]`)}  ${ansi.gray(time)}`)
      console.log(`      ${ansi.dim(s.cwd)}`)
    })
    const answer = (await rl.question(ansi.dim('\n输入序号（留空取消）：'))).trim()
    if (!answer) return null
    const num = Number.parseInt(answer, 10)
    if (!Number.isInteger(num) || num < 1 || num > candidates.length) {
      console.log(ansi.yellow('无效序号，已取消。'))
      return null
    }
    return candidates[num - 1]!.id
  }

  const printBanner = (resumed: boolean, title?: string, forkedFrom?: string) => {
    const line = ansi.dim('─'.repeat(60))
    console.log(line)
    console.log(
      `${ansi.bold(ansi.cyan('Mutark CLI'))} ${ansi.dim(`v${VERSION_LABEL}`)}  ` +
        `${ansi.dim('·')}  ${ansi.bold(resolvedProvider.model)} ${ansi.dim(`(${resolvedProvider.label})`)}`,
    )
    console.log(
      `${ansi.dim('目录:')} ${sessionCwd}  ${ansi.dim('·')}  ${ansi.dim('权限:')} ${ansi.yellow(permissionMode)}  ${ansi.dim('·')}  ${ansi.dim('会话:')} ${ansi.cyan(sessionId.slice(0, 8))}`,
    )
    if (resumed) {
      console.log(ansi.green(`已恢复历史会话${title ? `「${title}」` : ''}（与桌面端同步）`))
    } else if (forkedFrom) {
      console.log(ansi.green(`已从会话 ${forkedFrom.slice(0, 8)} 分支创建新会话`))
    }
    console.log(ansi.dim('输入消息开始对话；/help 查看斜杠命令，Ctrl+C 中断生成，/exit 退出'))
    console.log(line)
  }

  const opened = await openCliSession({
    manager,
    cwd,
    resolvedProvider,
    permissionMode,
    continueSession: parsed.continueSession,
    resume: parsed.resume,
    forkSession: parsed.forkSession,
    systemPrompt: parsed.systemPrompt,
    appendSystemPrompt: parsed.appendSystemPrompt,
    pickSession: pickSessionInteractive,
  })
  sessionId = opened.sessionId
  sessionCwd = opened.cwd
  if (opened.resumed) {
    const hist = await manager.replaySince(sessionId, 0)
    userTurnCount = hist.filter(e => e.type === 'user_message' && (e.payload as { injected?: string } | null)?.injected !== 'swarm').length
  }

  printBanner(opened.resumed, opened.title, opened.forkedFrom)

  // 中断与退出信号处理
  rl.on('SIGINT', () => {
    if (turnRunning) {
      const runner = manager.getRunner(sessionId)
      runner?.interrupt()
      process.stdout.write(`\n${ansi.yellow('■ 已中断当前回复')}\n`)
      return
    }
    const now = Date.now()
    if (now - lastIdleSigintAt < 1800) {
      rl.close()
      return
    }
    lastIdleSigintAt = now
    process.stdout.write(`\n${ansi.dim('再按一次 Ctrl+C 或输入 /exit 退出')}\n`)
    rl.prompt()
  })

  const runTurn = async (text: string, skill?: { name: string }, displayText?: string) => {
    const runner = manager.getRunner(sessionId)
    if (!runner) {
      console.error(ansi.red('会话运行器不可用'))
      return
    }
    turnRunning = true
    const spinner = new CliSpinner(process.stderr, ansi)
    let printedText = false
    let inThinking = false
    let thinkingShown = false
    const pendingToolNames = new Map<string, string>()

    const ensureNewline = () => {
      if (printedText) {
        process.stdout.write('\n')
        printedText = false
      }
      if (inThinking) {
        inThinking = false
      }
    }

    // 串行处理交互审批，避免多个并行工具审批在 stdin 互相抢答
    let promptChain: Promise<void> = Promise.resolve()

    const unsub = manager.subscribe(sessionId, (event: MutarkEvent) => {
      switch (event.type) {
        case 'status': {
          const p = event.payload as { status?: string; detail?: string }
          if (p.status === 'building_context') {
            spinner.start('正在构建上下文…')
          } else if (p.status === 'compacting') {
            spinner.start('正在压缩对话上下文…')
          } else if (p.status === 'failed' && p.detail) {
            spinner.stop()
            ensureNewline()
            console.error(ansi.red(`✗ 错误：${p.detail}`))
          }
          break
        }
        case 'content_delta': {
          const p = event.payload as ContentDeltaPayload
          if (p.blockType === 'thinking') {
            if (!thinkingShown) {
              thinkingShown = true
              inThinking = true
              spinner.start('思考中…')
            }
            return
          }
          if (p.blockType === 'text' && p.delta) {
            if (!printedText) {
              spinner.stop()
              if (inThinking) inThinking = false
              process.stdout.write('\n')
            }
            process.stdout.write(p.delta)
            printedText = true
          }
          break
        }
        case 'tool_use_complete': {
          const p = event.payload as ToolUseCompletePayload
          spinner.stop()
          ensureNewline()
          pendingToolNames.set(p.toolUseId, p.name)
          const brief = formatToolInputBrief(p.name, p.input)
          console.log(`${ansi.cyan('▸')} ${ansi.bold(p.name)}${brief ? ` ${ansi.dim(brief)}` : ''}`)
          spinner.start(`执行 ${p.name}…`)
          break
        }
        case 'tool_result': {
          const p = event.payload as ToolResultPayload
          spinner.stop()
          const name = pendingToolNames.get(p.toolUseId) ?? 'Tool'
          pendingToolNames.delete(p.toolUseId)
          const dur = typeof p.durationMs === 'number' ? ansi.gray(` (${p.durationMs}ms)`) : ''
          const icon = p.isError ? ansi.red('✗') : ansi.green('✓')
          console.log(`  ${icon} ${ansi.dim(name)}${dur}`)
          const preview = summarizeToolPreview(p.content, p.isError ? 6 : 3, p.isError ? 420 : 220)
          if (preview) {
            for (const line of preview.split('\n')) {
              console.log(`    ${p.isError ? ansi.red(line) : ansi.gray(line)}`)
            }
          }
          break
        }
        case 'permission_request': {
          const p = event.payload as PermissionRequestPayload
          promptChain = promptChain.then(async () => {
            spinner.stop()
            ensureNewline()
            const brief = formatToolInputBrief(p.toolName, p.input)
            console.log(`\n${ansi.yellow('? 权限请求')} ${ansi.bold(p.toolName)}${brief ? ` ${ansi.dim(brief)}` : ''}`)
            const ans = (await rl.question(ansi.cyan('  [y] 允许本次 / [a] 本次会话总是允许 / [n] 拒绝 (默认 n): '))).trim().toLowerCase()
            if (ans === 'a' || ans === 'always') {
              runner.resolvePermission({ requestId: p.requestId, allowed: true, alwaysAllow: true })
            } else if (ans === 'y' || ans === 'yes') {
              runner.resolvePermission({ requestId: p.requestId, allowed: true })
            } else {
              runner.resolvePermission({ requestId: p.requestId, allowed: false, denyMessage: '用户在终端中拒绝了此操作' })
            }
          })
          break
        }
        case 'ask_user_request': {
          const p = event.payload as AskUserRequestPayload
          promptChain = promptChain.then(async () => {
            spinner.stop()
            ensureNewline()
            const answers: Array<{ question: string; answer: string }> = []
            for (const q of p.questions) {
              console.log(`\n${ansi.magenta('?')} ${ansi.bold(q.question)}`)
              const options = q.options ?? []
              options.forEach((opt, i) => {
                console.log(`  ${ansi.cyan(String(i + 1))}. ${opt.label}${opt.description ? ansi.dim(` — ${opt.description}`) : ''}`)
              })
              const raw = (await rl.question(ansi.cyan('  请输入序号或自定义回答（留空取消）：'))).trim()
              if (!raw) {
                runner.resolveAskUser({ requestId: p.requestId, answers: [], cancelled: true })
                return
              }
              const idx = Number.parseInt(raw, 10)
              if (Number.isInteger(idx) && idx >= 1 && idx <= options.length) {
                answers.push({ question: q.question, answer: options[idx - 1]!.label })
              } else {
                answers.push({ question: q.question, answer: raw })
              }
            }
            runner.resolveAskUser({ requestId: p.requestId, answers })
          })
          break
        }
        case 'plan_approval_request': {
          const p = event.payload as { requestId: string; plan: string }
          promptChain = promptChain.then(async () => {
            spinner.stop()
            ensureNewline()
            console.log(`\n${ansi.magenta('📋 计划审批')}\n${ansi.dim('─'.repeat(50))}\n${p.plan}\n${ansi.dim('─'.repeat(50))}`)
            const ans = (await rl.question(ansi.cyan('  批准执行此计划？[y] 批准 / 输入修改意见拒绝：'))).trim()
            if (ans.toLowerCase() === 'y' || ans.toLowerCase() === 'yes') {
              runner.resolvePlanApproval({ requestId: p.requestId, approved: true })
            } else {
              runner.resolvePlanApproval({
                requestId: p.requestId,
                approved: false,
                feedback: ans || '用户在终端拒绝了该计划',
              })
            }
          })
          break
        }
        case 'message_complete': {
          const p = event.payload as MessageCompletePayload
          if (p.usage) {
            totalUsage.inputTokens += p.usage.inputTokens ?? 0
            totalUsage.outputTokens += p.usage.outputTokens ?? 0
            totalUsage.cacheReadTokens = (totalUsage.cacheReadTokens ?? 0) + (p.usage.cacheReadTokens ?? 0)
            totalUsage.cacheWriteTokens = (totalUsage.cacheWriteTokens ?? 0) + (p.usage.cacheWriteTokens ?? 0)
          }
          break
        }
      }
    })

    try {
      await runner.sendUserMessage(text, undefined, skill, displayText)
      await promptChain
      userTurnCount += 1
    } finally {
      spinner.stop()
      ensureNewline()
      unsub()
      turnRunning = false
    }
  }

  const handleSlashCommand = async (rawLine: string): Promise<'continue' | 'exit' | 'not-handled'> => {
    const parsedSlash = parseSlash(rawLine)
    if (!parsedSlash) return 'not-handled'
    const cmd = parsedSlash.name.toLowerCase()
    const arg = parsedSlash.args.trim()

    if (cmd === 'exit' || cmd === 'quit' || cmd === 'q') {
      return 'exit'
    }

    if (cmd === 'help') {
      const skills = manager.listSkills(sessionCwd).filter(s => s.enabled)
      console.log(ansi.bold('\n内置斜杠命令：'))
      console.log('  /help                      显示帮助与可用技能')
      console.log('  /model [模型名或供应商]      查看或热切换当前会话模型')
      console.log('  /mode [default|acceptEdits|plan|dontAsk|bypassPermissions]  切换权限模式')
      console.log('  /resume [id|关键词]         切换到其他历史会话（含桌面端会话）')
      console.log('  /compact                   压缩当前对话上下文')
      console.log('  /undo                      撤销到上一条用户消息（含文件检查点回滚）')
      console.log('  /usage                     查看累计 Token 用量')
      console.log('  /skills                    列出当前目录可用 Skills')
      console.log('  /mcp                       列出已配置 MCP 服务器')
      console.log('  /clear                     清屏并开启全新会话')
      console.log('  /exit                      退出 Mutark CLI')
      if (skills.length > 0) {
        console.log(ansi.bold(`\n已启用 Skills（共 ${skills.length} 个，可直接输入 /技能名 调用）：`))
        for (const s of skills.slice(0, 12)) {
          console.log(`  /${ansi.cyan(s.name)}  ${ansi.dim(s.description || '')}`)
        }
      }
      return 'continue'
    }

    if (cmd === 'model') {
      const catalog = listCatalogProviders()
      if (!arg) {
        console.log(`当前模型：${ansi.cyan(resolvedProvider.model)} (${resolvedProvider.label})`)
        if (catalog.providers.length > 0) {
          console.log(ansi.dim('已同步供应商与模型：'))
          for (const p of catalog.providers) {
            const list = [p.defaultModel, ...(p.models ?? [])].filter((v, i, a) => v && a.indexOf(v) === i)
            console.log(`  - ${ansi.bold(p.name)}: ${list.join(', ')}`)
          }
        }
        return 'continue'
      }
      // 先看是否匹配目录里的某个供应商或其中的模型
      let nextProvider = resolvedProvider
      const matchedProv = catalog.providers.find(
        p => p.name.toLowerCase() === arg.toLowerCase() || p.id.toLowerCase() === arg.toLowerCase(),
      )
      if (matchedProv) {
        nextProvider = resolveCliProvider({ providerSelector: matchedProv.id })
      } else {
        const owner = catalog.providers.find(p => p.defaultModel === arg || p.models?.includes(arg))
        nextProvider = owner
          ? resolveCliProvider({ providerSelector: owner.id, modelOverride: arg })
          : {
              ...resolvedProvider,
              model: arg,
              provider: { ...resolvedProvider.provider, defaultModel: arg },
            }
      }
      manager.setModel(sessionId, nextProvider.model, nextProvider.provider)
      resolvedProvider = nextProvider
      console.log(`${ansi.green('✓')} 已切换模型为 ${ansi.cyan(resolvedProvider.model)} (${resolvedProvider.label})`)
      return 'continue'
    }

    if (cmd === 'mode') {
      if (!arg) {
        console.log(`当前权限模式：${ansi.yellow(permissionMode)}（可选：default | acceptEdits | plan | dontAsk | bypassPermissions）`)
        return 'continue'
      }
      const normalized = normalizeCliPermissionMode(arg)
      if (!normalized) {
        console.log(ansi.red(`无效模式：${arg}（可选：default | acceptEdits | plan | dontAsk | bypassPermissions）`))
        return 'continue'
      }
      permissionMode = normalized
      manager.setPermissionMode(sessionId, permissionMode)
      console.log(`${ansi.green('✓')} 权限模式已切换为 ${ansi.yellow(permissionMode)}`)
      return 'continue'
    }

    if (cmd === 'usage' || cmd === 'cost') {
      console.log(
        `本终端累计用量：输入 ${ansi.cyan(totalUsage.inputTokens.toLocaleString())} · ` +
          `输出 ${ansi.cyan(totalUsage.outputTokens.toLocaleString())}` +
          (totalUsage.cacheReadTokens ? ` · 缓存命中 ${ansi.green(totalUsage.cacheReadTokens.toLocaleString())}` : ''),
      )
      return 'continue'
    }

    if (cmd === 'compact') {
      const res = await manager.compactSession(sessionId)
      if (res.ok) {
        console.log(`${ansi.green('✓')} 上下文压缩完成（节省约 ${res.savedChars ?? 0} 字符）`)
      } else {
        console.log(ansi.yellow(`未能压缩：${res.reason ?? '对话过短'}`))
      }
      return 'continue'
    }

    if (cmd === 'clear') {
      const next = await openCliSession({
        manager,
        cwd: sessionCwd,
        resolvedProvider,
        permissionMode,
      })
      sessionId = next.sessionId
      userTurnCount = 0
      totalUsage = { inputTokens: 0, outputTokens: 0, cacheReadTokens: 0, cacheWriteTokens: 0 }
      process.stdout.write('\x1b[2J\x1b[H')
      printBanner(false)
      return 'continue'
    }

    if (cmd === 'resume') {
      try {
        const next = await openCliSession({
          manager,
          cwd: sessionCwd,
          resolvedProvider,
          permissionMode,
          resume: arg || true,
          pickSession: pickSessionInteractive,
        })
        sessionId = next.sessionId
        sessionCwd = next.cwd
        const hist = await manager.replaySince(sessionId, 0)
        userTurnCount = hist.filter(e => e.type === 'user_message' && (e.payload as { injected?: string } | null)?.injected !== 'swarm').length
        printBanner(true, next.title)
      } catch (err) {
        console.log(ansi.yellow((err as Error).message))
      }
      return 'continue'
    }

    if (cmd === 'undo') {
      if (userTurnCount <= 0) {
        console.log(ansi.yellow('当前会话没有可撤销的用户轮次。'))
        return 'continue'
      }
      const targetIdx = userTurnCount - 1
      try {
        const preview = await manager.previewRevertSession(sessionId, targetIdx)
        console.log(ansi.yellow(`\n将撤销到第 ${targetIdx + 1} 轮：「${preview.targetText.slice(0, 60)}」`))
        if (preview.files.length > 0) {
          console.log(ansi.dim(`涉及 ${preview.files.length} 个文件检查点：${preview.files.map(f => f.path).join(', ')}`))
        }
        const ans = (await rl.question(ansi.cyan('确认撤销并还原上述文件？[y/N]: '))).trim().toLowerCase()
        if (ans === 'y' || ans === 'yes') {
          const res = await manager.revertSession(sessionId, targetIdx, { restoreFiles: preview.files.length > 0 })
          userTurnCount = targetIdx
          console.log(`${ansi.green('✓')} 已撤销到此处（恢复文件 ${res.filesResult.restored.length} 个，移除新建 ${res.filesResult.deleted.length} 个）`)
        } else {
          console.log(ansi.dim('已取消撤销。'))
        }
      } catch (err) {
        console.log(ansi.red(`撤销失败：${(err as Error).message}`))
      }
      return 'continue'
    }

    if (cmd === 'skills') {
      const skills = manager.listSkills(sessionCwd)
      if (skills.length === 0) console.log('当前目录未发现技能。')
      else for (const s of skills) console.log(`  /${ansi.cyan(s.name)} [${s.enabled ? '启用' : '停用'}] ${ansi.dim(s.description || '')}`)
      return 'continue'
    }

    if (cmd === 'mcp') {
      const list = manager.getMcpManager().getStates()
      if (list.length === 0) console.log('未配置 MCP 服务器。')
      else for (const s of list) console.log(`  ${ansi.bold(s.name)} (${s.status})  工具数=${s.toolCount ?? 0}`)
      return 'continue'
    }

    // 匹配桌面端已安装的任意 Skill（/skill-name [args]）
    const detail = manager.getSkillDetail(sessionCwd, parsedSlash.name)
    if (detail && detail.record.enabled) {
      const expanded = expandSkillBody(detail.body, parsedSlash.args)
      console.log(ansi.dim(`▸ 调用技能 /${detail.record.name}`))
      await runTurn(expanded, { name: detail.record.name }, rawLine)
      return 'continue'
    }

    console.log(ansi.yellow(`未知斜杠命令 /${parsedSlash.name}（输入 /help 查看可用命令与技能）`))
    return 'continue'
  }

  try {
    if (parsed.prompt) {
      await runTurn(parsed.prompt)
    }

    for (;;) {
      let line: string
      try {
        line = await rl.question(`\n${ansi.bold(ansi.cyan('mutark'))} ${ansi.dim('>')} `)
      } catch {
        break
      }
      const trimmed = line.trim()
      if (!trimmed) continue
      if (trimmed.startsWith('/')) {
        const res = await handleSlashCommand(trimmed)
        if (res === 'exit') break
        if (res === 'continue') continue
      }
      await runTurn(trimmed)
    }
  } finally {
    rl.close()
    if (parsed.noSessionPersistence && sessionId) {
      await manager.deleteSession(sessionId).catch(() => {})
    }
    await manager.shutdown().catch(() => {})
  }

  return 0
}
