/**
 * Graph 回放导出动画 GIF：基于 D:\swarm/gifExport.ts，Canvas 2D 自绘 + gifenc 编码
 *
 * 固定 960x540、默认 12fps；使用 20×18 像素蜜蜂矩阵直接绘制到 Canvas，
 * 每条消息通信插入多帧顺滑飞行子帧，导出真实可播放的动画 swarm-graph.gif。
 */
import { GIFEncoder, quantize, applyPalette } from 'gifenc'
import type { SwarmMemberView } from '../../stores/swarmStore'
import { activeNodeNames, graphPositions, type GraphFrame } from './swarmLayout'
import { hiveColorFor } from './HiveGraph'
import { beePaletteFor } from './PixelBee'

const MAX_FRAMES = 150

export interface ExportGifOptions {
  frames: GraphFrame[]
  names: string[]
  members: SwarmMemberView[]
  coordinator: SwarmMemberView | null
  width?: number
  height?: number
  fps?: number
  /** 回放倍速（0.5/1/2/4x）：越大 GIF 播放越快 */
  speed?: number
  hideInactive?: boolean
  filename?: string
}

function ctrlOf(a: { x: number; y: number }, b: { x: number; y: number }, curve = 46): { x: number; y: number } {
  const dx = b.x - a.x
  const dy = b.y - a.y
  const len = Math.hypot(dx, dy) || 1
  return { x: (a.x + b.x) / 2 + (-dy / len) * curve, y: (a.y + b.y) / 2 + (dx / len) * curve }
}

function quadAt(a: { x: number; y: number }, c: { x: number; y: number }, b: { x: number; y: number }, t: number) {
  const mt = 1 - t
  return {
    x: mt * mt * a.x + 2 * mt * t * c.x + t * t * b.x,
    y: mt * mt * a.y + 2 * mt * t * c.y + t * t * b.y,
    dx: 2 * mt * (c.x - a.x) + 2 * t * (b.x - c.x),
  }
}

function colorForState(state: string): string {
  if (state === 'working') return '#4cc38a'
  if (state === 'waiting') return '#8fd6b3'
  if (state === 'stopped') return '#6b7078'
  if (state === 'killed') return '#4a4d52'
  return '#8a8f96'
}

function hexPathAt(ctx: CanvasRenderingContext2D, cx: number, cy: number, r: number): void {
  ctx.beginPath()
  for (let i = 0; i < 6; i++) {
    const ang = (Math.PI / 3) * i - Math.PI / 6
    const x = cx + r * Math.cos(ang)
    const y = cy + r * Math.sin(ang)
    if (i === 0) ctx.moveTo(x, y)
    else ctx.lineTo(x, y)
  }
  ctx.closePath()
}

function withAlpha(hex: string, alpha: number): string {
  const m = /^#([0-9a-f]{6})$/i.exec(hex)
  if (!m) return hex
  const n = parseInt(m[1]!, 16)
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`
}

/** 在 Canvas 上按 20×18 精确像素网格绘制像素小蜜蜂（与 HiveGraph 实时画面一致） */
function drawPixelBee(
  ctx: CanvasRenderingContext2D,
  name: string,
  cx: number,
  cy: number,
  size: number,
  facing: 'left' | 'right',
  wingUp: boolean,
): void {
  const p = beePaletteFor(name)
  const isQueen = name === 'coordinator'
  const u = size / 20
  const h = (size * 18) / 20
  const ox = cx - size / 2
  const oy = cy - h / 2

  ctx.save()
  if (facing === 'right') {
    ctx.translate(cx * 2, 0)
    ctx.scale(-1, 1)
  }
  const px = (x: number, y: number, w: number, hh: number, fill: string) => {
    ctx.fillStyle = fill
    ctx.fillRect(Math.round(ox + x * u), Math.round(oy + y * u), Math.max(1, Math.round(w * u)), Math.max(1, Math.round(hh * u)))
  }

  // 像素双翼（带振翅位移）
  const wy = wingUp ? -1 : 0
  px(10, 2 + wy, 4, 1, '#93C5FD')
  px(9, 3 + wy, 6, 2, '#DBEAFE')
  px(11, 3 + wy, 3, 1, '#FFFFFF')
  px(13, 4 + wy, 3, 2, '#BFDBFE')

  // Queen 像素小皇冠
  if (isQueen) {
    px(4, 2, 1, 2, '#FEF08A')
    px(6, 1, 1, 3, '#FEF08A')
    px(8, 2, 1, 2, '#FACC15')
    px(4, 4, 5, 1, '#EA580C')
  }

  // 1px 深色轮廓
  px(5, 5, 8, 1, p.outline)
  px(3, 6, 2, 1, p.outline)
  px(13, 6, 2, 1, p.outline)
  px(2, 7, 1, 5, p.outline)
  px(15, 7, 1, 5, p.outline)
  px(3, 12, 2, 1, p.outline)
  px(13, 12, 2, 1, p.outline)
  px(5, 13, 8, 1, p.outline)

  // 圆滚滚躯干
  px(5, 6, 8, 1, p.highlight)
  px(4, 7, 11, 2, p.light)
  px(3, 8, 12, 3, p.main)
  px(4, 11, 10, 2, p.dark)
  px(4, 7, 4, 4, p.light)

  // 纵向条纹
  px(9, 6, 2, 7, p.stripe)
  px(12, 6, 2, 7, p.stripe)

  // 双竖眼
  px(4, 8, 1, 2, '#111116')
  px(6, 8, 1, 2, '#111116')

  // 尾刺与小脚
  px(16, 9, 2, 2, p.outline)
  px(6, 14, 1, 1, p.outline)
  px(10, 14, 1, 1, p.outline)
  ctx.restore()
}

export async function exportSwarmGif(opts: ExportGifOptions): Promise<Blob> {
  const width = opts.width ?? 960
  const height = opts.height ?? 540
  const fps = opts.fps ?? 12
  const speed = opts.speed && opts.speed > 0 ? opts.speed : 1
  const delay = Math.max(20, Math.round(1000 / fps / speed))
  const frames = opts.frames
  if (frames.length === 0) throw new Error('没有可导出的 @ 记录')

  const sampled: GraphFrame[] =
    frames.length <= MAX_FRAMES
      ? frames
      : Array.from({ length: MAX_FRAMES }, (_, i) => frames[Math.round((i * (frames.length - 1)) / (MAX_FRAMES - 1))]!)

  const canvas = document.createElement('canvas')
  canvas.width = width
  canvas.height = height
  const ctx = canvas.getContext('2d', { willReadFrequently: true })
  if (!ctx) throw new Error('canvas 2d 不可用')

  const positions = graphPositions(opts.names, width, height)
  const encoder = GIFEncoder()

  let tick = 0
  const write = () => {
    const data = ctx.getImageData(0, 0, width, height).data
    const palette = quantize(data, 256)
    const index = applyPalette(data, palette)
    encoder.writeFrame(index, width, height, { palette, delay })
    tick++
  }

  const drawScene = (
    frame: GraphFrame,
    bee?: { from: string; to: string; t: number },
    caption?: string,
  ) => {
    const edges = [...frame.edges.values()]
    const active = activeNodeNames({
      names: opts.names,
      hideInactive: Boolean(opts.hideInactive),
      frame,
      liveEdges: edges,
    })

    ctx.fillStyle = '#111216'
    ctx.fillRect(0, 0, width, height)
    ctx.strokeStyle = 'rgba(234,179,76,0.10)'
    ctx.lineWidth = 1
    for (let yy = 0; yy < height + 40; yy += 42) {
      for (let xx = 0; xx < width + 48; xx += 48) {
        const off = Math.floor(yy / 42) % 2 === 0 ? 0 : 24
        hexPathAt(ctx, xx + off, yy, 14)
        ctx.stroke()
      }
    }
    ctx.font = '13px system-ui, sans-serif'
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'

    const maxCount = Math.max(1, ...edges.map(e => e.count))
    for (const e of edges) {
      const a = positions.get(e.from)
      const b = positions.get(e.to)
      if (!a || !b) continue
      if (!active.has(e.from) || !active.has(e.to)) continue
      const c = ctrlOf(a, b)
      const color = e.from === 'coordinator' ? '#F6B73C' : hiveColorFor(e.from)
      ctx.beginPath()
      ctx.moveTo(a.x, a.y)
      ctx.quadraticCurveTo(c.x, c.y, b.x, b.y)
      ctx.strokeStyle = withAlpha(color, 0.42)
      ctx.lineWidth = 1.2 + (e.count / maxCount) * 2.4
      ctx.setLineDash([5, 6])
      ctx.stroke()
      ctx.setLineDash([])
      ctx.fillStyle = '#9aa0a6'
      ctx.font = '11px system-ui, sans-serif'
      ctx.fillText(String(e.count), c.x, c.y - 6)
    }

    for (const name of opts.names) {
      if (!active.has(name)) continue
      const p = positions.get(name)
      if (!p) continue
      const isCoord = name === 'coordinator'
      const member = opts.members.find(m => m.name === name)
      const state = isCoord ? opts.coordinator?.state ?? 'waiting' : member?.state ?? 'waiting'
      const r = isCoord ? 34 : 25
      const color = isCoord ? '#F6B73C' : hiveColorFor(name)
      hexPathAt(ctx, p.x, p.y, r)
      ctx.fillStyle = withAlpha(color, isCoord ? 0.28 : 0.18)
      ctx.fill()
      ctx.strokeStyle = color
      ctx.lineWidth = 2
      ctx.stroke()

      drawPixelBee(
        ctx,
        name,
        p.x,
        p.y,
        isCoord ? 40 : 30,
        p.x < width / 2 ? 'right' : 'left',
        state === 'working' && tick % 2 === 0,
      )

      ctx.beginPath()
      ctx.arc(p.x + r * 0.62, p.y + r * 0.5, 4, 0, Math.PI * 2)
      ctx.fillStyle = colorForState(state)
      ctx.fill()
      if (state === 'waiting') {
        ctx.strokeStyle = '#4cc38a'
        ctx.lineWidth = 1.5
        ctx.stroke()
      }
      ctx.fillStyle = '#e6e6e6'
      ctx.font = '600 12px system-ui, sans-serif'
      ctx.fillText(isCoord ? 'coordinator' : name, p.x, p.y + r + 16)
      if (member?.role && member.role !== 'worker') {
        ctx.fillStyle = '#9aa0a6'
        ctx.font = '10px system-ui, sans-serif'
        ctx.fillText(member.role, p.x, p.y + r + 30)
      }
    }

    // 飞行中的像素小蜜蜂（沿有向弧线振翅飞行 + 花粉尾迹）
    if (bee) {
      const a = positions.get(bee.from)
      const b = positions.get(bee.to)
      if (a && b) {
        const c = ctrlOf(a, b)
        const pt = quadAt(a, c, b, bee.t)
        const color = bee.from === 'coordinator' ? '#F6B73C' : hiveColorFor(bee.from)
        ctx.beginPath()
        ctx.moveTo(a.x, a.y)
        ctx.quadraticCurveTo(c.x, c.y, pt.x, pt.y)
        ctx.strokeStyle = withAlpha(color, 0.92)
        ctx.lineWidth = 2.4
        ctx.setLineDash([6, 5])
        ctx.stroke()
        ctx.setLineDash([])

        drawPixelBee(ctx, bee.from, pt.x, pt.y, 30, pt.dx >= 0 ? 'right' : 'left', tick % 2 === 0)

        const fromName = bee.from
        const toName = bee.to
        ctx.font = '600 12px system-ui, sans-serif'
        ctx.textAlign = 'center'
        ctx.fillStyle = '#f6d79a'
        ctx.fillText(`${fromName} → ${toName}`, pt.x, pt.y - 20)
      }
    }

    ctx.fillStyle = '#9aa0a6'
    ctx.font = '11px system-ui, sans-serif'
    ctx.textAlign = 'left'
    ctx.fillText(caption ?? `#${frame.seq} · ${frame.sender ?? ''}`, 14, height - 14)
    ctx.textAlign = 'right'
    ctx.fillText(`${speed}x`, width - 14, height - 14)
    ctx.textAlign = 'center'
  }

  const FLIGHT_SUBFRAMES = 6
  let prevEdges = new Map<string, number>()

  for (let fi = 0; fi < sampled.length; fi++) {
    const frame = sampled[fi]!
    const edges = [...frame.edges.values()]
    const nowCount = new Map(edges.map(e => [`${e.from}->${e.to}`, e.count] as const))

    const newEdges: Array<{ from: string; to: string }> = []
    for (const e of edges) {
      const key = `${e.from}->${e.to}`
      if ((prevEdges.get(key) ?? 0) < e.count) newEdges.push({ from: e.from, to: e.to })
    }

    if (fi > 0 && newEdges.length > 0) {
      const prevFrame = sampled[fi - 1]!
      for (let k = 1; k <= FLIGHT_SUBFRAMES; k++) {
        const t = k / (FLIGHT_SUBFRAMES + 1)
        drawScene(
          prevFrame,
          { from: newEdges[0]!.from, to: newEdges[0]!.to, t },
          `飞行中 · ${newEdges[0]!.from} → ${newEdges[0]!.to}`,
        )
        write()
      }
    }

    drawScene(frame, newEdges[0] ? { from: newEdges[0].from, to: newEdges[0].to, t: 1 } : undefined)
    write()
    prevEdges = nowCount
  }

  encoder.finish()
  const bytes = encoder.bytes()
  const blob = new Blob([bytes as BlobPart], { type: 'image/gif' })
  const filename = opts.filename ?? 'swarm-graph.gif'
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 4000)
  return blob
}
