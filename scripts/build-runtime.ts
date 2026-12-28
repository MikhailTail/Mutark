/**
 * 把 runtime server 编译成独立可执行文件（自带 Bun 运行时）
 *
 * 目的：
 *   - 目标机无需安装 bun
 *   - 闭源：不把 .ts 源码打进安装包
 *
 * 产物：dist-runtime/mutark-runtime[.exe]
 * 运行时通过 MUTARK_PORT / MUTARK_HOST 环境变量通信（与开发态一致）。
 */
import { mkdirSync } from 'node:fs'
import { assertWindowsConsoleSubsystem } from './assert-windows-console-subsystem.ts'

const outDir = 'dist-runtime'
mkdirSync(outDir, { recursive: true })
const outfile = `${outDir}/${process.platform === 'win32' ? 'mutark-runtime.exe' : 'mutark-runtime'}`

const result = await Bun.build({
  entrypoints: ['./src/runtime/server/index.ts'],
  compile: {
    outfile,
  },
  define: {
    __MUTARK_COMPILED_RUNTIME__: 'true',
  },
  minify: true,
})

if (!result.success) {
  console.error(result.logs)
  process.exit(1)
}
if (process.platform === 'win32') {
  const header = new Uint8Array(await Bun.file(outfile).slice(0, 4096).arrayBuffer())
  assertWindowsConsoleSubsystem(header, 'mutark-runtime.exe')
}
console.log(`[build-runtime] done → ${outfile}`)
