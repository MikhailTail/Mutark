/**
 * 编译 electron 主进程/预加载为 CJS，输出为 .cjs
 *
 * 根 package.json 是 "type": "module"，所以 .js 会被当 ESM。
 * Electron 主进程用 CJS（require/__dirname 最稳），因此输出 .cjs 扩展名。
 */

const result = await Bun.build({
  entrypoints: ['./electron/main.ts'],
  outdir: './dist-electron',
  target: 'node',
  minify: true,
  format: 'cjs',
  naming: '[name].cjs',
  external: ['electron', 'node-pty'],
})
if (!result.success) {
  console.error(result.logs)
  process.exit(1)
}

const r2 = await Bun.build({
  entrypoints: ['./electron/preload.ts'],
  outdir: './dist-electron',
  target: 'node',
  minify: true,
  format: 'cjs',
  naming: '[name].cjs',
  external: ['electron'],
})
if (!r2.success) {
  console.error(r2.logs)
  process.exit(1)
}

console.log('[build-electron] done → dist-electron/*.cjs')
