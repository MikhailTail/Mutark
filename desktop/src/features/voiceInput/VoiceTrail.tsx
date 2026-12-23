/**
 * 实时声波轨迹 Canvas 组件（对齐 cc-haha VoiceTrail.tsx）
 */

import { memo, useEffect, useRef } from 'react'

const SAMPLE_SECONDS = 0.075
const SPACING = 5
const MARK_WIDTH = 2.5
const QUIET = 0.06
const OLDEST_ALPHA = 0.45
const EDGE_FADE = 28
const UNRECORDED_ALPHA = 0.24
const ATTACK_SECONDS = 0.025
const RELEASE_SECONDS = 0.09
const MAX_FRAME_SECONDS = 0.1
const SWEEP_MS = 1200
const SWEEP_WIDTH = 34
const MAX_MARKS = 600

function readVarColor(el: HTMLElement, name: string, fallback: string): string {
  const v = getComputedStyle(el).getPropertyValue(name).trim()
  return v || fallback
}

export const VoiceTrail = memo(function VoiceTrail({
  getLevel,
  frozen,
  height = 32,
}: {
  getLevel: () => number
  frozen: boolean
  height?: number
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const getLevelRef = useRef(getLevel)
  getLevelRef.current = getLevel
  const traceRef = useRef<{ marks: number[]; peak: number; elapsed: number; level: number }>({
    marks: [],
    peak: 0,
    elapsed: 0,
    level: 0,
  })

  useEffect(() => {
    const canvas = canvasRef.current
    const ctx = canvas?.getContext('2d') ?? null
    if (!canvas || !ctx) return

    const trace = traceRef.current
    let width = 0
    let dpr = 1
    let voiceColor = readVarColor(canvas, '--accent', '#2563eb')
    let quietColor = readVarColor(canvas, '--dim', '#64748b')
    let raf: number | null = null
    let lastTime = 0
    let sweepOrigin: number | null = null

    const drawMark = (x: number, h: number) => {
      const top = height / 2 - h / 2
      const left = x - MARK_WIDTH / 2
      ctx.beginPath()
      if (typeof ctx.roundRect === 'function') {
        ctx.roundRect(left, top, MARK_WIDTH, h, MARK_WIDTH / 2)
        ctx.fill()
      } else {
        ctx.fillRect(left, top, MARK_WIDTH, h)
      }
    }

    const paint = (now: number) => {
      if (width <= 0) return
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
      ctx.clearRect(0, 0, width, height)

      const tallest = height - 6
      const count = Math.floor((width - 4) / SPACING) + 2
      const progress = trace.elapsed / SAMPLE_SECONDS
      let sweep: number | null = null
      if (frozen) {
        const reach = SWEEP_WIDTH * 2
        sweepOrigin ??= now
        sweep = (((now - sweepOrigin) % SWEEP_MS) / SWEEP_MS) * (width + 2 * reach) - reach
      }

      for (let i = 0; i < count; i += 1) {
        const x = width - 3 - (i + progress) * SPACING
        if (x < 1) break
        const edge = Math.min(1, x / EDGE_FADE)
        const val = i === 0 ? trace.peak : trace.marks[trace.marks.length - i]
        if (val === undefined) {
          ctx.globalAlpha = UNRECORDED_ALPHA * edge
          ctx.fillStyle = quietColor
          drawMark(x, MARK_WIDTH)
          continue
        }
        const voiced = val >= QUIET
        const mh = voiced
          ? Math.min(tallest, MARK_WIDTH + (tallest - MARK_WIDTH) * Math.pow(Math.min(1, val * 1.25), 0.8))
          : MARK_WIDTH
        let alpha = (1 - (1 - OLDEST_ALPHA) * (i / count)) * edge
        if (frozen && sweep !== null) {
          alpha *= 0.35 + 0.65 * Math.exp(-(((x - sweep) / SWEEP_WIDTH) ** 2))
        }
        ctx.globalAlpha = alpha
        ctx.fillStyle = voiced ? voiceColor : quietColor
        drawMark(x, mh)
      }
      ctx.globalAlpha = 1
    }

    const layout = (w: number) => {
      width = Math.max(0, Math.round(w))
      dpr = window.devicePixelRatio || 1
      canvas.width = Math.round(width * dpr)
      canvas.height = Math.round(height * dpr)
      voiceColor = readVarColor(canvas, '--accent', '#2563eb')
      quietColor = readVarColor(canvas, '--dim', '#64748b')
      paint(performance.now())
    }

    const listen = (dt: number) => {
      const target = Math.max(0, Math.min(1, getLevelRef.current()))
      const tau = target > trace.level ? ATTACK_SECONDS : RELEASE_SECONDS
      trace.level += (target - trace.level) * (1 - Math.exp(-dt / tau))
      trace.peak = Math.max(trace.peak, trace.level)
      trace.elapsed += dt
      while (trace.elapsed >= SAMPLE_SECONDS) {
        trace.marks.push(trace.peak)
        trace.peak = trace.level
        trace.elapsed -= SAMPLE_SECONDS
      }
      if (trace.marks.length > MAX_MARKS) trace.marks.splice(0, trace.marks.length - MAX_MARKS)
    }

    const tick = (now: number) => {
      const dt = lastTime ? Math.min(MAX_FRAME_SECONDS, (now - lastTime) / 1000) : 0
      lastTime = now
      if (!frozen) listen(dt)
      paint(now)
      raf = requestAnimationFrame(tick)
    }

    const observer = typeof ResizeObserver === 'function'
      ? new ResizeObserver(entries => {
          const entry = entries[entries.length - 1]
          if (entry) layout(entry.contentRect.width)
        })
      : null
    observer?.observe(canvas)
    layout(canvas.clientWidth)
    raf = requestAnimationFrame(tick)

    return () => {
      if (raf !== null) cancelAnimationFrame(raf)
      observer?.disconnect()
    }
  }, [frozen, height])

  return <canvas ref={canvasRef} className="voice-trail-canvas" style={{ height }} aria-hidden="true" />
})
