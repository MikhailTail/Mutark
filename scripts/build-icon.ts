/**
 * 图标生成：从 build/icon.svg 生成多尺寸 PNG + Windows ICO
 *
 * 输出：
 *   build/icon.png              512x512 （打包用）
 *   electron/icon.png           512x512 （窗口图标）
 *   desktop/public/icon-256.png         （渲染进程/favicon 用）
 *   desktop/public/icon-64.png
 *   build/icon.ico              多尺寸 （Windows 打包/任务栏）
 *
 * ICO 自 Vista 起支持直接内嵌 PNG，这里手写 ICO 容器，零额外依赖。
 */
import sharp from 'sharp'
import { readFileSync, writeFileSync } from 'node:fs'

const svg = readFileSync('build/icon.svg')

/** 渲染 SVG 到指定尺寸的 PNG buffer */
async function renderPng(size: number): Promise<Buffer> {
  return sharp(svg, { density: Math.max(72, (size / 512) * 72 * 4) })
    .resize(size, size)
    .png()
    .toBuffer()
}

const targets: Array<[string, number]> = [
  ['build/icon.png', 512],
  ['electron/icon.png', 512],
  ['desktop/public/icon-256.png', 256],
  ['desktop/public/icon-64.png', 64],
]

for (const [out, size] of targets) {
  await sharp(svg, { density: Math.max(72, (size / 512) * 72 * 4) })
    .resize(size, size)
    .png()
    .toFile(out)
  console.log(`[icon] ${out} (${size}px)`)
}

/**
 * 把多个尺寸的 PNG 打包成 ICO（内嵌 PNG 格式）。
 * 结构：ICONDIR(6B) + N*ICONDIRENTRY(16B) + 各 PNG 数据。
 */
function buildIco(images: Array<{ size: number; data: Buffer }>): Buffer {
  const count = images.length
  const header = Buffer.alloc(6)
  header.writeUInt16LE(0, 0) // reserved
  header.writeUInt16LE(1, 2) // type: 1 = icon
  header.writeUInt16LE(count, 4)

  const entries = Buffer.alloc(16 * count)
  let offset = 6 + 16 * count
  images.forEach((img, i) => {
    const b = entries.subarray(i * 16, i * 16 + 16)
    // 宽高：0 表示 256
    b.writeUInt8(img.size >= 256 ? 0 : img.size, 0)
    b.writeUInt8(img.size >= 256 ? 0 : img.size, 1)
    b.writeUInt8(0, 2) // color count
    b.writeUInt8(0, 3) // reserved
    b.writeUInt16LE(1, 4) // color planes
    b.writeUInt16LE(32, 6) // bits per pixel
    b.writeUInt32LE(img.data.length, 8) // size of image data
    b.writeUInt32LE(offset, 12) // offset of image data
    offset += img.data.length
  })

  return Buffer.concat([header, entries, ...images.map(i => i.data)])
}

const ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]
const icoImages = await Promise.all(
  ICO_SIZES.map(async size => ({ size, data: await renderPng(size) })),
)
writeFileSync('build/icon.ico', buildIco(icoImages))
console.log(`[icon] build/icon.ico (${ICO_SIZES.join(',')}px)`)
console.log('[icon] done')
