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
  /** 是否只读（读工具永不需审批） */
  isReadOnly: boolean
  /** 类别 */
  category: 'read' | 'write' | 'shell'
  /**
   * 命令有越出工作目录的迹象（..、cwd 外绝对路径、git -C、Set-Location 等）。
   * 置位时即使在 bypassPermissions 下也强制弹确认——Bash 不是沙箱。
   */
  risky?: boolean
}

export type PermissionDecision =
  | { kind: 'allow' } // 无需审批，直接执行
  | { kind: 'ask' } // 弹窗等用户确认
  | { kind: 'deny'; reason: string } // 直接拒绝

/** 根据权限模式裁定单个工具是否需要审批 */
export function decidePermission(mode: PermissionMode, tool: ToolDescriptor): PermissionDecision {
  // 只读工具：任何模式都直接放行
  if (tool.isReadOnly || tool.category === 'read') return { kind: 'allow' }

  // 有越界迹象的 shell 命令：任何模式都要用户确认（dontAsk 下直接拒绝）
  if (tool.risky) {
    if (mode === 'dontAsk') return { kind: 'deny', reason: '命令疑似越出工作目录，且当前模式（dontAsk）不允许确认执行' }
    return { kind: 'ask' }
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
