/**
 * IM Adapter 子进程统一入口（由 `mutark-runtime --im-adapter <platform>` 触发）
 *
 * 读取加密配置、启动心跳上报、按平台分发对应适配器并监听 SIGINT/SIGTERM 优雅退出。
 */

import { applyProxyEnv } from '../persist/runtimeSettings.js'
import { ImConfigStore, resolvePlatformWorkspacePolicy } from './configStore.js'
import { WorkerHealthReporter } from './common/healthReporter.js'
import { isImPlatform, isPlatformEnabled, type ImPlatform } from './types.js'
import { runFeishuAdapter } from './platforms/feishu.js'
import { runDingtalkAdapter } from './platforms/dingtalk.js'
import { runWecomAdapter } from './platforms/wecom.js'
import { runWechatAdapter } from './platforms/wechat.js'
import { runTelegramAdapter } from './platforms/telegram.js'
import { runSlackAdapter } from './platforms/slack.js'
import { runQqAdapter } from './platforms/qq.js'
import { runMuseAdapter } from './platforms/muse.js'

export function parseImAdapterArg(argv: string[]): ImPlatform | null {
  const idx = argv.indexOf('--im-adapter')
  if (idx < 0) return null
  const val = argv[idx + 1]
  return isImPlatform(val) ? val : null
}

export async function runImAdapterWorker(platform: ImPlatform): Promise<void> {
  applyProxyEnv()

  const baseDir = process.env.MUTARK_IM_BASE_DIR || undefined
  const serverBaseUrl = process.env.MUTARK_IM_SERVER_URL || 'http://127.0.0.1:17456'
  const authToken = process.env.MUTARK_IM_TOKEN || ''
  const leaseId = process.env.MUTARK_IM_LEASE_ID || ''
  // 从环境变量中擦除 token 避免子调用意外泄露
  delete process.env.MUTARK_IM_TOKEN

  const store = new ImConfigStore(baseDir)
  const config = store.readDecryptedSync()
  if (!isPlatformEnabled(config, platform)) {
    process.exit(0)
  }

  const workspace = resolvePlatformWorkspacePolicy(config, platform)
  let shutdownFn: (() => Promise<void>) | null = null
  let exiting = false

  const gracefulExit = (code = 0) => {
    if (exiting) return
    exiting = true
    health.stop()
    void Promise.resolve(shutdownFn?.())
      .catch(() => {})
      .finally(() => process.exit(code))
  }

  const health = new WorkerHealthReporter({
    platform,
    serverBaseUrl,
    leaseId,
    authToken,
    onSuperseded: () => {
      console.log(`[im:${platform}] 租约已被新实例接管，正在退出`)
      gracefulExit(0)
    },
  })
  health.start()

  process.on('SIGINT', () => gracefulExit(0))
  process.on('SIGTERM', () => gracefulExit(0))

  const common = {
    serverBaseUrl,
    authToken,
    defaultWorkDir: workspace.defaultWorkDir,
    allowedProjectRoots: workspace.allowedProjectRoots,
    health,
  }

  try {
    switch (platform) {
      case 'feishu':
        shutdownFn = await runFeishuAdapter({ ...common, config: config.feishu! })
        break
      case 'dingtalk':
        shutdownFn = await runDingtalkAdapter({ ...common, config: config.dingtalk! })
        break
      case 'wecom':
        shutdownFn = await runWecomAdapter({ ...common, config: config.wecom! })
        break
      case 'wechat':
        shutdownFn = await runWechatAdapter({ ...common, config: config.wechat! })
        break
      case 'telegram':
        shutdownFn = await runTelegramAdapter({ ...common, config: config.telegram! })
        break
      case 'slack':
        shutdownFn = await runSlackAdapter({ ...common, config: config.slack! })
        break
      case 'qq':
        shutdownFn = await runQqAdapter({ ...common, config: config.qq! })
        break
      case 'muse':
        shutdownFn = await runMuseAdapter({ ...common, config: config.muse! })
        break
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error(`[im:${platform}] 启动失败:`, msg)
    health.setError(msg)
    await health.push()
    process.exit(1)
  }

  // 保持 Worker 存活直到收到退出信号
  await new Promise<never>(() => {})
}
