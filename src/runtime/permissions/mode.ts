/**
 * 执行权限策略 —— 照搬 cc-haha 的 PermissionMode 语义
 *
 * 五个用户可用模式：
 *   default           —— 写/执行操作都需用户确认
 *   plan              —— 所有非只读操作需显式审批（只读探索会自动放行）
 *   acceptEdits       —— 自动接受文件编辑（写文件），其他（shell 等）仍需确认
 *   bypassPermissions —— 跳过所有权限检查（全部自动放行）
 *   dontAsk           —— 拒绝所有未预批准的操作（相当于自动拒绝写/执行）
 *
 * 判定输入是一批工具调用的元数据（是否只读、类别），返回该调用是否需要弹审批、
 * 以及若无需审批时的默认结果（allow / deny）。
 */

export const PERMISSION_MODES = ['default', 'plan', 'acceptEdits', 'bypassPermissions', 'dontAsk'] as const
export type PermissionMode = (typeof PERMISSION_MODES)[number]

/** 运行时白名单校验，防止非法字符串通过 TS 断言绕过权限分支 */
export function isPermissionMode(value: unknown): value is PermissionMode {
  return typeof value === 'string' && (PERMISSION_MODES as readonly string[]).includes(value)
}

export const PERMISSION_MODE_LABEL: Record<PermissionMode, string> = {
  default: '默认（写/执行需确认）',
  plan: '计划（只读，所有改动需审批）',
  acceptEdits: '自动接受编辑（写文件免审）',
  bypassPermissions: '跳过所有权限检查',
  dontAsk: '拒绝未预批准操作',
}

export interface ToolDescriptor {
  /** tool 原始名 */
  name: string
  /** 是否只读（读工具永不需审批，除非命中显式 deny/ask 规则） */
  isReadOnly: boolean
  /** 类别 */
  category: 'read' | 'write' | 'shell'
  /**
   * 命令有越界或高危迹象（..、cwd 外绝对路径、Provider 访问、破坏性删除、重定向越界等）。
   * 置位时即使在 bypassPermissions 或 allow 规则下也强制弹确认——Bash 不是沙箱。
   */
  risky?: boolean
  /** 风险详情（供弹窗与拒绝理由展示） */
  riskReason?: string
  /** 硬拒绝原因（如访问 ~/.mutark/secret.key、cd 越界等） */
  hardDenyReason?: string
  /** 命令是否经静态分析证明为安全只读 Bash 命令 */
  safeReadOnlyShell?: boolean
  /** 命中的规则裁决（由 rulesStore 预先匹配后传入） */
  matchedRule?: { kind: 'deny' | 'ask' | 'allow'; rule: string } | null
}

export type PermissionDecision =
  | { kind: 'allow'; matchedRule?: string } // 无需审批，直接执行
  | { kind: 'ask'; reason?: string; matchedRule?: string } // 弹窗等用户确认
  | { kind: 'deny'; reason: string; matchedRule?: string } // 直接拒绝

/**
 * 根据权限模式与细粒度规则裁定单个工具是否需要审批。
 *
 * 严格优先级：
 *   1. 硬拒绝（hardDenyReason）            → deny
 *   2. 显式 deny 规则                       → deny
 *   3. 高危/越界命令（risky）               → 强制 ask（dontAsk 下 deny），绝不被 allow / bypassPermissions 穿透
 *   4. 显式 ask 规则                        → ask（dontAsk 下 deny）
 *   5. 只读工具 / 安全只读 Shell / allow 规则 → allow
 *   6. 回落 PermissionMode 默认裁定
 */
export function decidePermission(mode: PermissionMode, tool: ToolDescriptor): PermissionDecision {
  // 1. 绝对硬禁（敏感主密钥、规则文件自改、硬越界）
  if (tool.hardDenyReason) {
    return { kind: 'deny', reason: tool.hardDenyReason }
  }

  // 2. 用户显式 deny 规则（高于一切模式与 allow）
  if (tool.matchedRule?.kind === 'deny') {
    return {
      kind: 'deny',
      reason: `已被安全规则拒绝（匹配规则：${tool.matchedRule.rule}）`,
      matchedRule: tool.matchedRule.rule,
    }
  }

  // 3. 有越界或高危迹象的 shell 命令：任何模式和 allow 规则都要用户确认（dontAsk 下直接拒绝）
  if (tool.risky) {
    if (mode === 'dontAsk') {
      return {
        kind: 'deny',
        reason: tool.riskReason
          ? `高危命令被拒绝（${tool.riskReason}），且当前模式（dontAsk）不允许确认执行`
          : '命令疑似越出工作目录，且当前模式（dontAsk）不允许确认执行',
      }
    }
    return { kind: 'ask', reason: tool.riskReason }
  }

  // 4. 用户显式 ask 规则（压过 allow 与 acceptEdits）
  if (tool.matchedRule?.kind === 'ask') {
    if (mode === 'dontAsk') {
      return {
        kind: 'deny',
        reason: `命令命中强制审批规则（${tool.matchedRule.rule}），且当前模式（dontAsk）不允许确认执行`,
        matchedRule: tool.matchedRule.rule,
      }
    }
    return { kind: 'ask', matchedRule: tool.matchedRule.rule }
  }

  // 5. 只读工具（未命中 deny/ask）直接放行
  if (tool.isReadOnly || tool.category === 'read') return { kind: 'allow' }

  // 6. 经静态分析证明的安全只读 Shell 命令（在非 dontAsk 模式下免审放行）
  if (tool.safeReadOnlyShell && mode !== 'dontAsk') {
    return { kind: 'allow' }
  }

  // 7. 命中持久化或本会话细粒度 allow 规则（在非 dontAsk 模式下放行）
  if (tool.matchedRule?.kind === 'allow' && mode !== 'dontAsk') {
    return { kind: 'allow', matchedRule: tool.matchedRule.rule }
  }

  switch (mode) {
    case 'bypassPermissions':
      return { kind: 'allow' }
    case 'dontAsk':
      return { kind: 'deny', reason: '当前权限模式（dontAsk）不允许该操作，且未预批准' }
    case 'acceptEdits':
      // 自动接受文件写入（write 类），shell 仍需确认
      if (tool.category === 'write') return { kind: 'allow' }
      return { kind: 'ask' }
    case 'plan':
    case 'default':
    default:
      return { kind: 'ask' }
  }
}
