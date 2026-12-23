/**
 * 录音态底部工具条（参考 cc-haha VoiceRecordingBar.tsx）
 * 显示：取消 × | 实时声波轨迹 VoiceTrail | 计时/倒计时 | 停止填入 ■ | 停止并发送 ↑
 */

import { useEffect, useState } from 'react'
import { IconArrowUp } from '../../components/icons'
import type { ComposerDictation } from './useComposerDictation'
import { VoiceTrail } from './VoiceTrail'

function formatClock(sec: number): string {
  const total = Math.max(0, Math.floor(sec))
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`
}

export function VoiceRecordingBar({ dictation }: { dictation: ComposerDictation }) {
  const { phase, startedAt, limitSeconds, sendRequested, getLevel } = dictation
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    if (phase !== 'recording') return
    setNow(Date.now())
    const t = setInterval(() => setNow(Date.now()), 250)
    return () => clearInterval(t)
  }, [phase])

  if (phase === 'idle') return null

  const starting = phase === 'starting'
  const transcribing = phase === 'transcribing'
  const elapsed = phase === 'recording' ? Math.max(0, (now - startedAt) / 1000) : 0
  const remaining = limitSeconds - elapsed
  const countdown = phase === 'recording' && limitSeconds > 0 && remaining <= Math.min(15, limitSeconds / 3)

  return (
    <div className="voice-rec-bar" role="group" aria-label="语音录音控制条">
      <button
        type="button"
        className="voice-rec-icon-btn"
        title="取消录音"
        aria-label="取消录音"
        onMouseDown={e => e.preventDefault()}
        onClick={dictation.cancel}
      >
        ×
      </button>

      <div className="voice-rec-trace">
        <VoiceTrail getLevel={getLevel} frozen={transcribing} height={28} />
      </div>

      <span className={`voice-rec-clock ${countdown ? 'warn' : ''}`}>
        {transcribing
          ? sendRequested
            ? '识别并发送…'
            : '正在识别…'
          : starting
            ? '打开麦克风…'
            : countdown
              ? `剩余 ${formatClock(Math.ceil(Math.max(0, remaining)))}`
              : formatClock(elapsed)}
      </span>

      <button
        type="button"
        className="voice-rec-icon-btn stop"
        title={transcribing ? '正在识别…' : '停止并填入文字'}
        aria-label="停止并填入文字"
        disabled={transcribing}
        onMouseDown={e => e.preventDefault()}
        onClick={dictation.toggle}
      >
        <span className="voice-stop-square" />
      </button>

      <button
        type="button"
        className="composer-send send"
        title="停止识别并直接发送"
        aria-label="停止识别并直接发送"
        disabled={starting}
        onMouseDown={e => e.preventDefault()}
        onClick={dictation.stopAndSend}
      >
        <IconArrowUp size={16} />
      </button>
    </div>
  )
}
