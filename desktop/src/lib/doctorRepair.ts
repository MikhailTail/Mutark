/**
 * Doctor 本地安全 UI 状态重置（对齐 cc-haha desktop/src/lib/doctorRepair.ts）
 *
 * 严格白名单：仅清除可自动再生的纯 UI 布局 / 面板 / 主题本地存储键，
 * 绝不触碰模型供应商（mutark.providers）、API Key、会话历史、Skills、MCP 或 IM 配置。
 */

export const SAFE_DOCTOR_STORAGE_KEYS = [
  'mutark.theme',
  'mutark.sidebarCollapsed',
  'mutark.sidebarWidth',
  'mutark.rightCollapsed',
  'mutark.settings.tabs',
  'mutark.terminal.workspace.v1',
] as const

export interface LocalDoctorRepairResult {
  removedKeys: string[]
  missingKeys: string[]
  failedKeys: string[]
}

type DoctorStorage = Pick<Storage, 'getItem' | 'removeItem'>

function getDefaultStorage(): DoctorStorage | null {
  try {
    return globalThis.localStorage ?? null
  } catch {
    return null
  }
}

export function runLocalDoctorRepair(
  storage: DoctorStorage | null = getDefaultStorage(),
): LocalDoctorRepairResult {
  if (!storage) {
    return {
      removedKeys: [],
      missingKeys: [...SAFE_DOCTOR_STORAGE_KEYS],
      failedKeys: [],
    }
  }

  const removedKeys: string[] = []
  const missingKeys: string[] = []
  const failedKeys: string[] = []

  for (const key of SAFE_DOCTOR_STORAGE_KEYS) {
    try {
      if (storage.getItem(key) === null) {
        missingKeys.push(key)
        continue
      }
      storage.removeItem(key)
      removedKeys.push(key)
    } catch {
      failedKeys.push(key)
    }
  }

  return { removedKeys, missingKeys, failedKeys }
}
