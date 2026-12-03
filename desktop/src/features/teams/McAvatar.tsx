/**
 * McAvatar —— Minecraft 皮肤头像
 *
 * 在线拉取 https://mc-heads.net/{head|body}/<skin>/<size>；加载失败/超时（离线、限速）
 * 时降级为 CSS 像素小人兜底，体量小且稳定。
 */

import { useEffect, useRef, useState } from 'react'
import { memberSkinName } from './teamLayout'

export interface McAvatarProps {
  name: string
  agentId: string
  role?: string
  color?: string
  size: number
  variant?: 'head' | 'body'
}

type Status = 'loading' | 'ok' | 'fallback'

export function McAvatar({ name, agentId, role, color, size, variant = 'head' }: McAvatarProps) {
  const skin = memberSkinName({ name, role, agentId })
  // 优先本地打包的头像（离线可用、全团队风格一致），失败再回退远程
  const localSrc = `/avatar/${skin}.png`
  const remoteSrc = `https://mc-heads.net/${variant}/${skin}/${Math.round(size * 2)}`
  const [src, setSrc] = useState(localSrc)
  const [status, setStatus] = useState<Status>('loading')
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const isLeader = agentId === 'main'

  useEffect(() => {
    setSrc(localSrc)
    setStatus('loading')
    timerRef.current = setTimeout(() => setStatus(s => (s === 'loading' ? 'fallback' : s)), 4000)
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current)
    }
  }, [localSrc])

  const clearTimer = () => {
    if (timerRef.current) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }
  }
  const initial = (name || '?').charAt(0).toUpperCase()

  return (
    <span
      className={`mc-avatar ${isLeader ? 'mc-avatar-leader' : ''}`}
      style={{ width: size, height: size }}
      title={`${name} · ${skin}`}
      aria-label={`${name} 头像`}
    >
      {status !== 'fallback' && (
        <img
          className="mc-avatar-img"
          src={src}
          width={size}
          height={size}
          decoding="async"
          referrerPolicy="no-referrer"
          onLoad={() => {
            clearTimer()
            setStatus('ok')
          }}
          onError={() => {
            // 本地失败 → 试远程；远程也失败 → 兜底像素头
            if (src === localSrc) {
              setSrc(remoteSrc)
            } else {
              clearTimer()
              setStatus('fallback')
            }
          }}
          alt=""
          style={{ opacity: status === 'ok' ? 1 : 0 }}
        />
      )}
      {status === 'loading' && <span className="mc-avatar-placeholder" />}
      {status === 'fallback' && (
        // Minecraft 风格像素头像（方块头 + 像素脸），与其他头像风格一致
        <span className="mc-pixel" style={{ ['--mc-color' as string]: color ?? '#61afef' }}>
          <span className="mc-pixel-head" />
          <span className="mc-pixel-hair" />
          <span className="mc-pixel-eye l" />
          <span className="mc-pixel-eye r" />
          <span className="mc-pixel-mouth" />
          <span className="mc-pixel-initial">{initial}</span>
        </span>
      )}
      {isLeader && status === 'ok' && <span className="mc-avatar-crown" title="leader">👑</span>}
    </span>
  )
}
