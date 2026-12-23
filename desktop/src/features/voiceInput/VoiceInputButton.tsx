/**
 * 输入框麦克风按钮（参考 cc-haha VoiceInputButton.tsx）
 * - 未下载模型时点击可跳转「设置 → 语音输入」
 * - 已就绪时点击开始/停止语音输入
 */

import { useEffect, useState } from 'react'
import { IconMic } from '../../components/icons'
import {
  selectActiveVoiceProvider,
  selectVoiceInputNeedsModel,
  selectVoiceInputReady,
  useVoiceInputStore,
} from '../../stores/voiceInputStore'
import { isVoiceCaptureSupported } from './recorder'
import type { ComposerDictation } from './useComposerDictation'

export function VoiceInputButton({
  dictation,
  baseUrl,
  disabled,
  onOpenVoiceSettings,
}: {
  dictation: ComposerDictation
  baseUrl?: string
  disabled?: boolean
  onOpenVoiceSettings?: () => void
}) {
  const ready = useVoiceInputStore(selectVoiceInputReady)
  const needsModel = useVoiceInputStore(selectVoiceInputNeedsModel)
  const phase = useVoiceInputStore(s => selectActiveVoiceProvider(s)?.preparation.phase)
  const loadCatalog = useVoiceInputStore(s => s.loadCatalog)
  const [supported] = useState(() => isVoiceCaptureSupported())

  useEffect(() => {
    if (supported && baseUrl) void loadCatalog({ baseUrl })
  }, [supported, baseUrl, loadCatalog])

  if (!supported || (!ready && !needsModel && !dictation.issue)) return null

  const title = needsModel
    ? phase === 'downloading' || phase === 'verifying'
      ? '正在下载语音识别模型…'
      : '点击前往设置下载本地语音模型'
    : '语音输入'

  return (
    <div className="voice-btn-wrap">
      <button
        type="button"
        className={`voice-mic-btn ${needsModel ? 'needs-model' : ''}`}
        title={title}
        aria-label={title}
        disabled={disabled}
        onMouseDown={e => e.preventDefault()}
        onClick={() => {
          if (needsModel) onOpenVoiceSettings?.()
          else dictation.toggle()
        }}
      >
        <IconMic size={15} />
      </button>

      {dictation.issue && (
        <div className="voice-issue-popover" role="alert">
          <span>{dictation.issue}</span>
          <button type="button" onClick={dictation.dismissIssue} aria-label="关闭提示">×</button>
        </div>
      )}
    </div>
  )
}
