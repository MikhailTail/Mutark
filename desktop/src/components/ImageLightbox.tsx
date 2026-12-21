/**
 * ImageLightbox —— 应用内图片放大预览浮层
 *
 * 替代 <a target="_blank"> 打开 data: URL（Electron 下会弹出空白窗口）。
 * 任意组件只需调用 openImageLightbox(src, alt) 即可弹出。
 */

import { useEffect, useState } from 'react'

const EVENT_NAME = 'mutark:preview-image'

export function openImageLightbox(src: string, alt?: string): void {
  if (!src) return
  window.dispatchEvent(new CustomEvent(EVENT_NAME, { detail: { src, alt: alt || '' } }))
}

export function ImageLightbox() {
  const [img, setImg] = useState<{ src: string; alt: string } | null>(null)

  useEffect(() => {
    const onOpen = (e: Event) => {
      const detail = (e as CustomEvent<{ src?: string; alt?: string }>).detail
      if (detail?.src) setImg({ src: detail.src, alt: detail.alt ?? '' })
    }
    window.addEventListener(EVENT_NAME, onOpen)
    return () => window.removeEventListener(EVENT_NAME, onOpen)
  }, [])

  useEffect(() => {
    if (!img) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setImg(null)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [img])

  if (!img) return null

  return (
    <div
      className="img-lightbox"
      role="dialog"
      aria-modal="true"
      aria-label={img.alt || '图片预览'}
      onClick={() => setImg(null)}
    >
      <div className="img-lightbox-inner" onClick={e => e.stopPropagation()}>
        <button
          type="button"
          className="img-lightbox-close"
          onClick={() => setImg(null)}
          aria-label="关闭预览"
          title="关闭（Esc）"
        >
          ×
        </button>
        <img src={img.src} alt={img.alt || '预览图片'} />
        {img.alt && <div className="img-lightbox-caption">{img.alt}</div>}
      </div>
    </div>
  )
}
