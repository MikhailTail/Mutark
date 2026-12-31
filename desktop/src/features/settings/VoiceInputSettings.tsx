/**
 * 设置 → 语音输入（参考 cc-haha VoiceInputSettings.tsx）
 */

import { useEffect, useState } from 'react'
import type { VoiceDownloadSource, VoiceLanguage } from '../../api/voice'
import { selectActiveVoiceProvider, useVoiceInputStore } from '../../stores/voiceInputStore'
import { startRecording, type ActiveRecording } from '../voiceInput/recorder'
import { voiceApi } from '../../api/voice'
import { VoiceTrail } from '../voiceInput/VoiceTrail'
import { RichSelect } from '../chat/RichSelect'
import { appConfirm } from '../../lib/appDialog'

const LANG_LABEL: Record<VoiceLanguage, string> = {
  auto: '自动检测（推荐）',
  zh: '中文',
  en: '英语',
  ja: '日语',
  ko: '韩语',
  yue: '粤语',
}

const SOURCE_LABEL: Record<VoiceDownloadSource, string> = {
  auto: '自动（优先国内镜像）',
  mirror: '国内镜像（npmmirror + hf-mirror）',
  official: '官方源（npmjs + Hugging Face）',
}

const PHASE_LABEL: Record<string, string> = {
  unprepared: '未下载',
  downloading: '下载中',
  verifying: '校验中',
  ready: '已就绪',
  failed: '下载失败',
  cancelled: '已取消',
}

function fmtBytes(n?: number): string {
  if (!n || n <= 0) return '0 B'
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

export function VoiceInputSettings({ baseUrl }: { baseUrl: string }) {
  const catalog = useVoiceInputStore(s => s.catalog)
  const loading = useVoiceInputStore(s => s.loading)
  const error = useVoiceInputStore(s => s.error)
  const loadCatalog = useVoiceInputStore(s => s.loadCatalog)
  const updatePreferences = useVoiceInputStore(s => s.updatePreferences)
  const prepare = useVoiceInputStore(s => s.prepare)
  const cancelPrepare = useVoiceInputStore(s => s.cancelPrepare)
  const removeAssets = useVoiceInputStore(s => s.removeAssets)

  const [testing, setTesting] = useState<'idle' | 'recording' | 'transcribing'>('idle')
  const [testRec, setTestRec] = useState<ActiveRecording | null>(null)
  const [testResult, setTestResult] = useState<{ ok: boolean; text: string } | null>(null)
  const [probeBusy, setProbeBusy] = useState(false)
  const [probeResult, setProbeResult] = useState<{ ok: boolean; text: string } | null>(null)
  const [dirDraft, setDirDraft] = useState('')
  const [dirSaving, setDirSaving] = useState(false)
  const [dirMsg, setDirMsg] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    const nextDir = catalog?.paths?.installDir ?? catalog?.preferences.installDir ?? ''
    if (nextDir) setDirDraft(nextDir)
  }, [catalog?.paths?.installDir, catalog?.preferences.installDir])

  useEffect(() => {
    if (baseUrl) void loadCatalog({ baseUrl, force: true })
  }, [baseUrl, loadCatalog])

  useEffect(() => {
    return () => {
      testRec?.cancel()
    }
  }, [testRec])

  if (!catalog) {
    return (
      <section className="settings-section">
        <h3>语音输入</h3>
        {error ? (
          <div className="settings-probe err">✗ 加载失败：{error}</div>
        ) : (
          <div className="settings-empty">{loading ? '正在加载语音引擎信息…' : '暂无语音引擎数据'}</div>
        )}
      </section>
    )
  }

  const provider = selectActiveVoiceProvider({ catalog }) ?? catalog.providers[0]
  const prep = provider?.preparation
  const phase = prep?.phase ?? 'unprepared'
  const isBusy = phase === 'downloading' || phase === 'verifying'
  const isReady = phase === 'ready'
  const totalBytes = prep?.totalBytes ?? provider?.info.downloadBytes ?? 0
  const doneBytes = prep?.completedBytes ?? 0
  const pct = totalBytes > 0 ? Math.min(100, Math.round((doneBytes / totalBytes) * 100)) : 0

  const runEnvProbe = async () => {
    setProbeBusy(true)
    setProbeResult(null)
    try {
      const hasMedia =
        typeof navigator !== 'undefined' &&
        typeof navigator.mediaDevices?.getUserMedia === 'function' &&
        typeof MediaRecorder !== 'undefined'
      if (!hasMedia) {
        setProbeResult({ ok: false, text: '当前环境不支持麦克风录音（缺少 MediaRecorder / getUserMedia）' })
        return
      }
      const fresh = await voiceApi.catalog(baseUrl)
      const p = fresh.providers.find(x => x.info.id === fresh.preferences.providerId) ?? fresh.providers[0]
      if (!fresh.supported) {
        setProbeResult({ ok: false, text: '当前平台暂不支持本地 SenseVoice 推理引擎' })
      } else if (p?.preparation.phase !== 'ready') {
        setProbeResult({
          ok: false,
          text: `后端服务连通正常，但模型尚未就绪（当前状态：${PHASE_LABEL[p?.preparation.phase ?? 'unprepared'] ?? p?.preparation.phase}），请先下载模型`,
        })
      } else {
        setProbeResult({
          ok: true,
          text: `测试通过：录音接口可用，后端服务与本地模型（${p.info.name}）已就绪`,
        })
      }
    } catch (e) {
      setProbeResult({ ok: false, text: `后端语音接口连通失败：${(e as Error).message}` })
    } finally {
      setProbeBusy(false)
    }
  }

  const startTest = async () => {
    setTestResult(null)
    try {
      const rec = await startRecording({ maxSeconds: 30 })
      setTestRec(rec)
      setTesting('recording')
    } catch (e) {
      setTestResult({ ok: false, text: `无法打开麦克风：${(e as Error).message}` })
    }
  }

  const stopTest = async () => {
    if (!testRec || !provider) return
    setTesting('transcribing')
    try {
      const { wav, seconds } = await testRec.stop()
      setTestRec(null)
      if (!isReady) {
        setTestResult({
          ok: seconds > 0.2,
          text:
            seconds > 0.2
              ? `麦克风录音正常（录制 ${seconds.toFixed(1)}s），但本地模型尚未下载，暂无法转写文字`
              : '录音时间过短，请重试',
        })
        return
      }
      const res = await voiceApi.transcribe(wav, {
        baseUrl,
        providerId: provider.info.id,
        language: catalog.preferences.language,
      })
      setTestResult({
        ok: true,
        text: `识别成功（音频 ${res.audioSeconds.toFixed(1)}s · 耗时 ${res.inferenceSeconds.toFixed(2)}s）：${res.text || '（未识别到文字）'}`,
      })
    } catch (e) {
      setTestResult({ ok: false, text: `测试失败：${(e as Error).message}` })
    } finally {
      setTesting('idle')
    }
  }

  const saveInstallDir = async (rawPath: string) => {
    setDirSaving(true)
    setDirMsg(null)
    try {
      await updatePreferences({ installDir: rawPath.trim() })
      const latest = useVoiceInputStore.getState().catalog
      const p = latest ? selectActiveVoiceProvider({ catalog: latest }) : undefined
      setDirMsg({
        ok: true,
        text:
          p?.preparation.phase === 'ready'
            ? '已保存路径，并检测到完整离线模型，已可直接识别！'
            : '已保存安装位置。若为离线环境，请将模型与运行时放入该目录后点击「重新检测」。',
      })
    } catch (e) {
      setDirMsg({ ok: false, text: `保存失败：${(e as Error).message}` })
    } finally {
      setDirSaving(false)
    }
  }

  return (
    <section className="settings-section">
      <div className="skill-header">
        <div>
          <h3>语音输入</h3>
          <p className="provider-desc">
            本地离线语音识别（SenseVoice Small INT8），音频全程在本地处理不上传云端。下载后即可在输入框点击麦克风说话转文字。
          </p>
        </div>
        <button className="settings-btn" onClick={() => void loadCatalog({ baseUrl, force: true })} disabled={loading}>
          {loading ? '…' : '↻ 刷新'}
        </button>
      </div>

      {/* 基本开关与偏好 */}
      <div className="cu-card">
        <div className="cu-row">
          <div className="cu-row-main">
            <div className="cu-row-title">启用语音输入</div>
            <div className="cu-row-desc">在对话输入框工具栏显示麦克风按钮</div>
          </div>
          <label className="skill-toggle">
            <input
              type="checkbox"
              checked={catalog.preferences.enabled}
              onChange={e => void updatePreferences({ enabled: e.target.checked })}
            />
            <span className="skill-toggle-track"><span className="skill-toggle-thumb" /></span>
          </label>
        </div>

        <div className="cu-row">
          <div className="cu-row-main">
            <div className="cu-row-title">识别语言</div>
            <div className="cu-row-desc">默认自动检测，也可固定语言提升准确率</div>
          </div>
          <div style={{ width: 180, flex: 'none' }}>
            <RichSelect
              fullWidth
              direction="down"
              value={catalog.preferences.language}
              options={(Object.keys(LANG_LABEL) as VoiceLanguage[]).map(l => ({
                value: l,
                label: LANG_LABEL[l],
              }))}
              onChange={v => void updatePreferences({ language: v as VoiceLanguage })}
              triggerLabel={LANG_LABEL[catalog.preferences.language]}
            />
          </div>
        </div>

        <div className="cu-row">
          <div className="cu-row-main">
            <div className="cu-row-title">下载源</div>
            <div className="cu-row-desc">模型与运行时首次使用需下载约 {fmtBytes(provider?.info.downloadBytes)}</div>
          </div>
          <div style={{ width: 240, flex: 'none' }}>
            <RichSelect
              fullWidth
              direction="down"
              value={catalog.preferences.downloadSource}
              options={(Object.keys(SOURCE_LABEL) as VoiceDownloadSource[]).map(s => ({
                value: s,
                label: SOURCE_LABEL[s],
              }))}
              onChange={v => void updatePreferences({ downloadSource: v as VoiceDownloadSource })}
              triggerLabel={SOURCE_LABEL[catalog.preferences.downloadSource]}
            />
          </div>
        </div>
      </div>

      {/* 模型安装卡片 */}
      {provider && (
        <div className="cu-card" style={{ marginTop: 14 }}>
          <div className="cu-row">
            <div className="cu-row-main">
              <div className="cu-row-title">
                {provider.info.name}{' '}
                <span className={`voice-phase-badge ${phase}`}>{PHASE_LABEL[phase] ?? phase}</span>
              </div>
              <div className="cu-row-desc">
                {isReady
                  ? '本地识别引擎与模型已就绪，支持离线识别中/英/日/韩/粤语。'
                  : isBusy
                    ? `${prep?.resource ? `正在处理 ${prep.resource} · ` : ''}${fmtBytes(doneBytes)} / ${fmtBytes(totalBytes)} (${pct}%)`
                    : prep?.error
                      ? `失败：${prep.error.message}`
                      : `首次使用需下载运行时与模型（约 ${fmtBytes(provider.info.downloadBytes)}），支持断点续传。`}
              </div>
            </div>
            <div style={{ display: 'flex', gap: 8, flex: 'none' }}>
              {isBusy ? (
                <button className="settings-btn" onClick={() => void cancelPrepare(provider.info.id)}>
                  取消下载
                </button>
              ) : isReady ? (
                <button
                  className="settings-btn danger"
                  onClick={() => {
                    void appConfirm('确定删除本地下载的语音模型与运行时吗？删除后需重新下载才能使用语音输入。', { title: '删除语音模型', confirmText: '删除', danger: true }).then(ok => {
                      if (ok) void removeAssets(provider.info.id)
                    })
                  }}
                >
                  删除模型
                </button>
              ) : (
                <button className="settings-btn primary" onClick={() => void prepare(provider.info.id)}>
                  {phase === 'failed' || phase === 'cancelled' || doneBytes > 0 ? '继续下载' : '下载模型'}
                </button>
              )}
            </div>
          </div>

          {isBusy && (
            <div className="voice-progress-wrap">
              <div className="voice-progress-bar">
                <div className="voice-progress-fill" style={{ width: `${pct}%` }} />
              </div>
            </div>
          )}

          {/* 模型安装位置与离线目录说明 */}
          <div className="cu-row voice-test-row" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 10 }}>
            <div className="cu-row-main">
              <div className="cu-row-title">模型安装位置（支持离线加载）</div>
              <div className="cu-row-desc">
                默认路径：<code>{catalog.paths?.defaultInstallDir ?? '~/.mutark/voice/sensevoice'}</code>。离线时可将已下载的文件放入下方目录并点击「重新检测」。
              </div>
            </div>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              <input
                type="text"
                className="settings-input"
                style={{ flex: 1, minWidth: 0, fontFamily: 'var(--font-mono)', fontSize: 12.5 }}
                value={dirDraft}
                onChange={e => setDirDraft(e.target.value)}
                placeholder={catalog.paths?.defaultInstallDir ?? '~/.mutark/voice/sensevoice'}
                spellCheck={false}
              />
              {window.mutarkHost?.pickDir && (
                <button
                  type="button"
                  className="settings-btn"
                  style={{ whiteSpace: 'nowrap', flex: 'none' }}
                  onClick={() => {
                    void window.mutarkHost?.pickDir?.().then(p => {
                      if (p) setDirDraft(p)
                    })
                  }}
                >
                  浏览…
                </button>
              )}
              {window.mutarkHost?.openDir && (
                <button
                  type="button"
                  className="settings-btn"
                  style={{ whiteSpace: 'nowrap', flex: 'none' }}
                  onClick={() => {
                    const target = dirDraft.trim() || catalog.paths?.installDir || ''
                    if (target) void window.mutarkHost?.openDir?.(target)
                  }}
                >
                  打开目录
                </button>
              )}
              <button
                type="button"
                className="settings-btn primary"
                style={{ whiteSpace: 'nowrap', flex: 'none' }}
                disabled={dirSaving}
                onClick={() => void saveInstallDir(dirDraft)}
              >
                {dirSaving ? '保存中…' : '保存路径'}
              </button>
              <button
                type="button"
                className="settings-btn"
                style={{ whiteSpace: 'nowrap', flex: 'none' }}
                disabled={dirSaving}
                onClick={() => void saveInstallDir('')}
              >
                恢复默认
              </button>
            </div>
            <div className="cu-row-desc" style={{ fontFamily: 'var(--font-mono)', fontSize: 11.5, lineHeight: 1.6 }}>
              离线所需目录结构：
              <br />• <code>{catalog.paths?.modelsDir ?? '<安装目录>/models'}</code>（放 <code>model.int8.onnx</code>、<code>tokens.txt</code>、<code>silero_vad.onnx</code>）
              <br />• <code>{catalog.paths?.runtimeDir ?? '<安装目录>/runtime/1.13.8'}</code><code>\node_modules\</code>（放 <code>sherpa-onnx-node</code>、<code>sherpa-onnx-win-x64</code>）
            </div>
            {dirMsg && (
              <div className={`settings-probe ${dirMsg.ok ? 'ok' : 'err'}`} style={{ marginTop: 0 }}>
                {dirMsg.ok ? '✓' : '✗'} {dirMsg.text}
              </div>
            )}
          </div>
        </div>
      )}

      {/* 环境与识别测试卡片（常驻显示，样式对齐模型「测试连接」） */}
      <div className="cu-card" style={{ marginTop: 14 }}>
        <div className="cu-row">
          <div className="cu-row-main">
            <div className="cu-row-title">连通性与环境测试</div>
            <div className="cu-row-desc">检测麦克风接口、后端语音服务及本地模型是否就绪</div>
          </div>
          <button
            className="settings-btn"
            style={{ whiteSpace: 'nowrap', flex: 'none' }}
            disabled={probeBusy}
            onClick={() => void runEnvProbe()}
          >
            {probeBusy ? '检测中…' : '测试连接'}
          </button>
        </div>
        {probeResult && (
          <div style={{ padding: '0 14px 12px' }}>
            <div className={`settings-probe ${probeResult.ok ? 'ok' : 'err'}`} style={{ marginTop: 0 }}>
              {probeResult.ok ? '✓' : '✗'} {probeResult.text}
            </div>
          </div>
        )}

        <div className="cu-row voice-test-row">
          <div className="cu-row-main">
            <div className="cu-row-title">麦克风与识别测试</div>
            <div className="cu-row-desc">
              {testing === 'recording'
                ? '正在录音，请对麦克风说一句话，完成后点击「停止并测试」…'
                : testing === 'transcribing'
                  ? '正在本地识别…'
                  : isReady
                    ? '录制一段语音并调用本地模型转写，同时显示音频时长与识别耗时'
                    : '未下载模型时也可测试麦克风录音是否正常；下载后支持完整转写测试'}
            </div>
            {testing !== 'idle' && (
              <div style={{ marginTop: 8 }}>
                <VoiceTrail getLevel={() => testRec?.getLevel() ?? 0} frozen={testing === 'transcribing'} height={24} />
              </div>
            )}
          </div>
          <button
            className="settings-btn"
            style={{ whiteSpace: 'nowrap', flex: 'none' }}
            disabled={testing === 'transcribing'}
            onClick={() => void (testing === 'recording' ? stopTest() : startTest())}
          >
            {testing === 'recording' ? '停止并测试' : testing === 'transcribing' ? '识别中…' : '测试语音'}
          </button>
        </div>
        {testResult && (
          <div style={{ padding: '0 14px 12px' }}>
            <div className={`settings-probe ${testResult.ok ? 'ok' : 'err'}`} style={{ marginTop: 0 }}>
              {testResult.ok ? '✓' : '✗'} {testResult.text}
            </div>
          </div>
        )}
      </div>
    </section>
  )
}
