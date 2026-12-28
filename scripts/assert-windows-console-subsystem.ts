/**
 * 校验 Windows 编译出的 mutark-runtime.exe 保持为 CUI（控制台子系统，值 3），
 * 防止误切为 GUI 子系统（值 2）导致子进程闪黑框或 CLI 无法接管终端 stdio。
 * （参考 cc-haha desktop/scripts/assert-windows-console-subsystem.ts）
 */

const IMAGE_SUBSYSTEM_WINDOWS_GUI = 2
const IMAGE_SUBSYSTEM_WINDOWS_CUI = 3

export function readWindowsSubsystem(executable: Uint8Array): number {
  const view = new DataView(executable.buffer, executable.byteOffset, executable.byteLength)
  if (executable.byteLength < 0x40 || view.getUint16(0, true) !== 0x5a4d) {
    throw new Error('Not a PE executable: missing MZ header')
  }
  const peOffset = view.getUint32(0x3c, true)
  const subsystemOffset = peOffset + 24 + 68
  if (subsystemOffset + 2 > executable.byteLength || view.getUint32(peOffset, true) !== 0x00004550) {
    throw new Error('Not a PE executable: missing PE header')
  }
  return view.getUint16(subsystemOffset, true)
}

export function assertWindowsConsoleSubsystem(executable: Uint8Array, label: string): void {
  const subsystem = readWindowsSubsystem(executable)
  if (subsystem === IMAGE_SUBSYSTEM_WINDOWS_CUI) return
  const actual = subsystem === IMAGE_SUBSYSTEM_WINDOWS_GUI ? 'GUI (2)' : `subsystem ${subsystem}`
  throw new Error(
    `${label} must be Windows CUI (3) but got ${actual}; CLI stdio and child windowsHide require CUI`,
  )
}
