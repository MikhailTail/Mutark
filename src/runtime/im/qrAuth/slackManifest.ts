/**
 * Slack App Manifest 生成器（Socket Mode，零公网地址）
 */

const CREATE_APP_URL = 'https://api.slack.com/apps'

export const SLACK_BOT_SCOPES = [
  'chat:write',
  'im:history',
  'files:write',
  'files:read',
  'users:read',
] as const

export function buildSlackAppManifest(appName = 'Mutark'): Record<string, unknown> {
  return {
    display_information: {
      name: appName,
      description: '通过 Slack 私聊远程驱动本机 Mutark 会话。',
      background_color: '#1a1a1a',
    },
    features: {
      bot_user: {
        display_name: appName,
        always_online: false,
      },
      app_home: {
        home_tab_enabled: false,
        messages_tab_enabled: true,
        messages_tab_read_only_enabled: false,
      },
    },
    oauth_config: {
      scopes: {
        bot: [...SLACK_BOT_SCOPES],
      },
    },
    settings: {
      event_subscriptions: {
        bot_events: ['message.im'],
      },
      interactivity: {
        is_enabled: false,
      },
      org_deploy_enabled: false,
      socket_mode_enabled: true,
      token_rotation_enabled: false,
    },
  }
}

export function buildSlackManifestJson(appName = 'Mutark'): string {
  return JSON.stringify(buildSlackAppManifest(appName), null, 2)
}

export function buildSlackCreateAppUrl(appName = 'Mutark'): string {
  const url = new URL(CREATE_APP_URL)
  url.searchParams.set('new_app', '1')
  url.searchParams.set('manifest_json', buildSlackManifestJson(appName))
  return url.toString()
}
