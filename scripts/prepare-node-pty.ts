/**
 * 打包与构建前校验 node-pty 预编译产物完整性与可执行权限（对标 cc-haha prepare-node-pty.ts）
 */
import fs from 'node:fs'
import path from 'node:path'

const rootDir = path.resolve(import.meta.dirname, '..')
const prebuildsDir = path.join(rootDir, 'node_modules', 'node-pty', 'prebuilds')

if (!fs.existsSync(prebuildsDir)) {
  throw new Error(`[prepare-node-pty] prebuilds directory missing: ${prebuildsDir}`)
}

if (process.platform === 'win32') {
  const archDir = path.join(prebuildsDir, `win32-${process.arch}`)
  const required = ['conpty.node', 'pty.node', path.join('conpty', 'OpenConsole.exe')]
  for (const rel of required) {
    const full = path.join(archDir, rel)
    if (!fs.existsSync(full)) {
      throw new Error(`[prepare-node-pty] missing Windows prebuild asset: ${full}`)
    }
  }
  console.log(`[prepare-node-pty] Windows node-pty prebuilds verified (${archDir})`)
} else {
  let seen = 0
  let updated = 0
  for (const platformDir of fs.readdirSync(prebuildsDir)) {
    const helperPath = path.join(prebuildsDir, platformDir, 'spawn-helper')
    if (!fs.existsSync(helperPath)) continue
    seen += 1
    const stat = fs.statSync(helperPath)
    if (!stat.isFile()) continue
    const nextMode = stat.mode | 0o755
    if ((stat.mode & 0o777) !== (nextMode & 0o777)) {
      fs.chmodSync(helperPath, nextMode)
      updated += 1
    }
  }
  if (process.platform === 'darwin' && seen === 0) {
    throw new Error(`[prepare-node-pty] spawn-helper missing under ${prebuildsDir}`)
  }
  console.log(`[prepare-node-pty] spawn-helper permissions verified (${updated}/${seen} updated)`)
}
