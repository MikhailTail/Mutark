/**
 * Icons —— 细线条矢量图标（cc-haha 风格）
 *
 * 全部为内联 SVG，stroke=currentColor，跟随主题色。尺寸通过 size 控制。
 * 用于替换原来当作图标的 emoji（🛡 ⚡ 📁 等），保证跨平台一致、可着色。
 */

import type { ReactNode } from 'react'

function Svg({
  size = 16,
  viewBox = '0 0 24 24',
  children,
  filled,
  strokeWidth = 1.8,
  fillRule,
}: {
  size?: number
  viewBox?: string
  children: ReactNode
  filled?: boolean
  strokeWidth?: number
  fillRule?: 'nonzero' | 'evenodd'
}) {
  return (
    <svg
      width={size}
      height={size}
      viewBox={viewBox}
      fill={filled ? 'currentColor' : 'none'}
      fillRule={fillRule}
      clipRule={fillRule}
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      style={{ display: 'block', flex: 'none' }}
    >
      {children}
    </svg>
  )
}

/** 盾牌（询问权限 / 安全） */
export const IconShield = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6l7-3z" />
  </Svg>
)

/** 闪电（自动接受编辑 / 快速） */
export const IconBolt = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M13 2L4.5 13.5H11l-1 8.5L19.5 10H13l0-8z" />
  </Svg>
)

/** 播放三角（计划模式） */
export const IconPlay = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M7 4l12 8-12 8V4z" />
  </Svg>
)

/** 禁止（拒绝未批准） */
export const IconBan = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <circle cx="12" cy="12" r="9" />
    <path d="M5.6 5.6l12.8 12.8" />
  </Svg>
)

/** 锤镐（跳过权限 / 高风险） */
export const IconPick = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M14 4c3 0 5 1 6 3-2-1-4-1-5 0l-9 9-2-2 9-9c-1-1-1-3 0-5 1 2 3 3 5 3" transform="translate(-1 0)" />
  </Svg>
)

/** 模型（菱形/芯片） */
export const IconChip = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <rect x="7" y="7" width="10" height="10" rx="2" transform="rotate(45 12 12)" />
  </Svg>
)

/** 标签（供应商预设） */
export const IconTag = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M3 12V5a2 2 0 0 1 2-2h7l9 9-9 9-9-9z" />
    <circle cx="8" cy="8" r="1.3" />
  </Svg>
)

/** 最小化到托盘 */
export const IconMinimize = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M6 9h12M9 15h6" />
    <rect x="3" y="4" width="18" height="16" rx="2" />
  </Svg>
)

/** 退出电源 */
export const IconPower = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M12 3v9" />
    <path d="M7.5 6.5a8 8 0 1 0 9 0" />
  </Svg>
)

/** 打开文件夹（预览头按钮） */
export const IconFolderOpen = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M3 8a2 2 0 0 1 2-2h4l2 2h6a2 2 0 0 1 2 2" />
    <path d="M3 8v9a2 2 0 0 0 2 2h12.5a1 1 0 0 0 .95-.68L21 11H6.5a2 2 0 0 0-1.9 1.37z" />
  </Svg>
)

/** 文件夹（收起 / 展开用 filled 与否） */
export const IconFolder = ({ size, filled }: { size?: number; filled?: boolean }) => (
  <Svg size={size} filled={filled}>
    <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7z" />
  </Svg>
)

/** 太阳（浅色主题） */
export const IconSun = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <circle cx="12" cy="12" r="4" />
    <path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5 5l1.4 1.4M17.6 17.6L19 19M19 5l-1.4 1.4M6.4 17.6L5 19" />
  </Svg>
)

/** 月亮（深色主题） */
export const IconMoon = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a7 7 0 1 0 10.5 10.5z" />
  </Svg>
)

/** 显示器（跟随系统） */
export const IconMonitor = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <rect x="3" y="4" width="18" height="12" rx="2" />
    <path d="M8 20h8M12 16v4" />
  </Svg>
)

/** 新建对话 / 编辑（方框内笔） */
export const IconNewChat = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M4 20h4L20 8a2 2 0 0 0-2.8-2.8L5 17.2V20z" transform="translate(-1 1)" />
    <path d="M13.5 6.5l3 3" transform="translate(-1 1)" />
  </Svg>
)

/** 对话气泡 */
export const IconChat = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M4 5h16a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H9l-4 3v-3H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z" />
  </Svg>
)

/** 轨迹（折线/时间线） */
export const IconTrajectory = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M4 6h10M4 12h16M4 18h8" />
    <circle cx="17" cy="6" r="1.6" />
    <circle cx="9" cy="18" r="1.6" />
  </Svg>
)

/** 清单（活动） */
export const IconList = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M9 6h11M9 12h11M9 18h11" />
    <path d="M4 6l1.2 1.2L7.5 5M4 12l1.2 1.2L7.5 11M4 18l1.2 1.2L7.5 17" />
  </Svg>
)

/** 左侧栏面板 */
export const IconPanelLeft = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <rect x="3" y="4" width="18" height="16" rx="2" />
    <path d="M9 4v16" />
  </Svg>
)

/** 右侧栏面板 */
export const IconPanelRight = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <rect x="3" y="4" width="18" height="16" rx="2" />
    <path d="M15 4v16" />
  </Svg>
)

/** 多人（团队） */
export const IconUsers = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <circle cx="9" cy="8" r="3" />
    <path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6" />
    <path d="M16 5.5a3 3 0 0 1 0 5.8M17.5 14.2c2 .6 3.5 2.5 3.5 4.8" />
  </Svg>
)

/** 集群/蜂巢（Swarm） */
export const IconSwarm = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <circle cx="12" cy="5" r="2.2" />
    <circle cx="5" cy="16" r="2.2" />
    <circle cx="19" cy="16" r="2.2" />
    <path d="M10.4 6.8L6.6 14M13.6 6.8L17.4 14M7.2 16h9.6" />
  </Svg>
)

/** 技能（六边形节点/拼图感） */
export const IconSkill = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <path d="M12 3l7 4v8l-7 4-7-4V7l7-4z" />
    <path d="M12 3v8m0 0l7 4m-7-4l-7 4" />
  </Svg>
)

/** 地球（浏览器 / 网址） */
export const IconGlobe = ({ size }: { size?: number }) => (
  <Svg size={size}>
    <circle cx="12" cy="12" r="9" />
    <path d="M3 12h18M12 3c2.5 2.5 2.5 15.5 0 18M12 3c-2.5 2.5-2.5 15.5 0 18" />
  </Svg>
)

/** 折叠箭头（右 / 下） */
export const IconChevron = ({ size, open }: { size?: number; open?: boolean }) => (
  <Svg size={size}>
    <path d={open ? 'M6 9l6 6 6-6' : 'M9 6l6 6-6 6'} />
  </Svg>
)

/** 加号（输入框左下角） */
export const IconPlus = ({ size = 16 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M12 5v14M5 12h14" />
  </Svg>
)

/** 搜索放大镜 */
export const IconSearch = ({ size = 15 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.8}>
    <circle cx="11" cy="11" r="7" />
    <path d="M20 20l-3.5-3.5" />
  </Svg>
)

/** 回形针（添加文件或图片） */
export const IconPaperclip = ({ size = 16 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48" />
  </Svg>
)

/** 向上箭头（发送按钮） */
export const IconArrowUp = ({ size = 16 }: { size?: number }) => (
  <Svg size={size} strokeWidth={2}>
    <path d="M12 19V5M6 11l6-6 6 6" />
  </Svg>
)

/** 插头/连接器 */
export const IconPlug = ({ size = 16 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0V8zM12 17v4" />
  </Svg>
)

/** 终端命令（Bash / PowerShell） */
export const IconTerminal = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <rect x="3" y="4" width="18" height="16" rx="2.5" />
    <path d="M7.5 9.5L10.5 12l-3 2.5M12.5 14.5h4" />
  </Svg>
)

/** 文档文件（Read） */
export const IconFileText = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
    <path d="M14 3v6h6M8 13h8M8 17h5" />
  </Svg>
)

/** 编辑铅笔（Edit / MultiEdit / Write） */
export const IconEditPencil = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M12 20h9" />
    <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z" />
  </Svg>
)

/** MCP 服务器图标 */
export const IconServer = ({ size = 15 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <rect x="3" y="4" width="18" height="6" rx="1.5" />
    <rect x="3" y="14" width="18" height="6" rx="1.5" />
    <circle cx="7" cy="7" r="0.8" fill="currentColor" stroke="none" />
    <circle cx="7" cy="17" r="0.8" fill="currentColor" stroke="none" />
    <path d="M11 7h6M11 17h6" />
  </Svg>
)

/** 书签/记忆图标 */
export const IconBookmark = ({ size = 15 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M6 4h12a1 1 0 0 1 1 1v16l-7-4-7 4V5a1 1 0 0 1 1-1z" />
  </Svg>
)

/** 分支/派生对话（Fork）图标 */
export const IconFork = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <circle cx="6" cy="5" r="2.2" />
    <circle cx="18" cy="5" r="2.2" />
    <circle cx="12" cy="19" r="2.2" />
    <path d="M6 7.2v2.3a3 3 0 0 0 3 3h6a3 3 0 0 0 3-3V7.2M12 12.5v4.3" />
  </Svg>
)

/** 复制图标 */
export const IconCopy = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <rect x="9" y="9" width="11" height="11" rx="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </Svg>
)

/** 归档盒图标（替代丑陋的 🗄 emoji） */
export const IconArchive = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <rect x="2.5" y="4" width="19" height="4.5" rx="1.2" />
    <path d="M4.5 8.5V19a1.5 1.5 0 0 0 1.5 1.5h12a1.5 1.5 0 0 0 1.5-1.5V8.5" />
    <path d="M10 12.5h4" />
  </Svg>
)

/** 置顶图钉图标 */
export const IconPin = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M12 17v5" />
    <path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V17h14v-1.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V6a1 1 0 0 1 1-1V3H8v2a1 1 0 0 1 1 1z" />
  </Svg>
)

/** 隐藏/闭眼图标 */
export const IconEyeOff = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19" />
    <path d="M14.12 14.12a3 3 0 1 1-4.24-4.24M3 3l18 18" />
  </Svg>
)

/** 下载/导出图标 */
export const IconDownload = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M12 3v12M7 10l5 5 5-5" />
    <path d="M5 19h14" />
  </Svg>
)

/** 垃圾桶/删除图标 */
export const IconTrash = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M3 6h18M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2" />
    <path d="M6 6l1 14a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-14" />
  </Svg>
)

/** 撤销/取消归档图标 */
export const IconUndo = ({ size = 14 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M9 14L4 9l5-5" />
    <path d="M20 20v-7a4 4 0 0 0-4-4H4" />
  </Svg>
)

/** 文件改动 Diff 图标（文档内含 + / −，对齐 cc-haha） */
export const IconFileDiff = ({ size = 15 }: { size?: number }) => (
  <Svg size={size} strokeWidth={1.7}>
    <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
    <path d="M14 3v6h6" />
    <path d="M12 11.5v4M10 13.5h4M10 17.5h4" />
  </Svg>
)

/** 文件类型图标：按扩展名区分颜色与微徽标（cc-haha 风格） */
export function FileIcon({ ext, size = 15 }: { ext: string; size?: number }) {
  const e = ext.toLowerCase()
  const badge = (label: string, bg: string, fg: string) => (
    <span
      aria-hidden="true"
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        width: size + 1,
        height: size + 1,
        borderRadius: 4,
        background: bg,
        color: fg,
        fontSize: Math.max(7, Math.round(size * 0.48)),
        fontWeight: 800,
        fontFamily: 'var(--font-mono)',
        lineHeight: 1,
        letterSpacing: '-0.03em',
        flex: 'none',
        userSelect: 'none',
      }}
    >
      {label}
    </span>
  )

  if (['ts', 'tsx', 'mts', 'cts'].includes(e)) return badge('TS', 'rgba(49,120,198,0.16)', '#2563eb')
  if (['js', 'jsx', 'mjs', 'cjs'].includes(e)) return badge('JS', 'rgba(234,179,8,0.22)', '#a16207')
  if (e === 'pdf') return badge('PDF', 'rgba(220,38,38,0.14)', '#dc2626')
  if (['png', 'jpg', 'jpeg', 'gif', 'svg', 'webp', 'ico', 'bmp'].includes(e)) {
    return (
      <span style={{ color: '#2563eb', display: 'inline-flex', flex: 'none' }}>
        <Svg size={size} strokeWidth={1.8}>
          <rect x="3" y="4" width="18" height="16" rx="2.5" />
          <circle cx="8.5" cy="9.5" r="1.5" />
          <path d="M21 16l-5-5-9 9" />
        </Svg>
      </span>
    )
  }
  if (['zip', 'tar', 'gz', '7z', 'rar', 'bz2', 'xz'].includes(e)) {
    return (
      <span style={{ color: 'var(--dim)', display: 'inline-flex', flex: 'none' }}>
        <Svg size={size} strokeWidth={1.7}>
          <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
          <path d="M14 3v6h6M10 8v1M10 11v1M10 14v2" />
        </Svg>
      </span>
    )
  }
  if (['json', 'jsonc'].includes(e)) {
    return (
      <span style={{ color: '#d97706', display: 'inline-flex', flex: 'none' }}>
        <Svg size={size} strokeWidth={1.8}>
          <path d="M8 5c-1.5 0-2.5 1-2.5 2.5v2c0 1-.8 2-1.5 2.5.7.5 1.5 1.5 1.5 2.5v2C5.5 18 6.5 19 8 19M16 5c1.5 0 2.5 1 2.5 2.5v2c0 1 .8 2 1.5 2.5-.7.5-1.5 1.5-1.5 2.5v2c0 1.5-1 2.5-2.5 2.5" />
        </Svg>
      </span>
    )
  }
  if (['html', 'htm', 'xml'].includes(e)) {
    return (
      <span style={{ color: '#ea580c', display: 'inline-flex', flex: 'none' }}>
        <Svg size={size} strokeWidth={1.8}>
          <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
          <path d="M10 13l-2 2 2 2M14 13l2 2-2 2" />
        </Svg>
      </span>
    )
  }
  if (['css', 'scss', 'less', 'sass'].includes(e)) {
    return (
      <span style={{ color: '#7c3aed', display: 'inline-flex', flex: 'none' }}>
        <Svg size={size} strokeWidth={1.8}>
          <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
          <path d="M10 13l-2 2 2 2M14 13l2 2-2 2" />
        </Svg>
      </span>
    )
  }
  if (['py', 'go', 'rs', 'java', 'c', 'cpp', 'h', 'hpp', 'cs', 'rb', 'php', 'sql', 'kt', 'swift'].includes(e)) {
    return (
      <span style={{ color: 'var(--text-2)', display: 'inline-flex', flex: 'none' }}>
        <Svg size={size} strokeWidth={1.7}>
          <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
          <path d="M10 13l-2 2 2 2M14 13l2 2-2 2" />
        </Svg>
      </span>
    )
  }
  if (['sh', 'bash', 'zsh', 'ps1', 'bat', 'cmd'].includes(e)) {
    return (
      <span style={{ color: '#059669', display: 'inline-flex', flex: 'none' }}>
        <Svg size={size} strokeWidth={1.7}>
          <rect x="3" y="4" width="18" height="16" rx="2.5" />
          <path d="M7.5 9.5L10.5 12l-3 2.5M12.5 14.5h4" />
        </Svg>
      </span>
    )
  }
  if (['md', 'markdown', 'mdx', 'txt', 'log', 'ini', 'toml', 'yml', 'yaml', 'env'].includes(e)) {
    return (
      <span style={{ color: 'var(--dim)', display: 'inline-flex', flex: 'none' }}>
        <Svg size={size} strokeWidth={1.7}>
          <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
          <path d="M14 3v6h6M8 13h8M8 17h6" />
        </Svg>
      </span>
    )
  }
  return (
    <Svg size={size}>
      <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
      <path d="M14 3v6h6" />
    </Svg>
  )
}

/**
 * 纸飞机（发送，直接使用用户提供的 Telegram 风格 SVG 造型）
 * 独立 viewBox 0 0 512 512；背景圆由按钮 CSS 提供，这里只画机身与折翼。
 */
export const IconSend = ({ size }: { size?: number }) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 512 512"
    fill="none"
    aria-hidden="true"
    style={{ display: 'block', flex: 'none' }}
  >
    <path fill="#c8daea" d="M199 404c-11 0-10-4-13-14l-32-105 245-144" />
    <path fill="#a9c9dd" d="M199 404c7 0 11-4 16-8l45-43-56-34" />
    <path
      fill="#ffffff"
      d="M204 319l135 99c14 9 26 4 30-14l55-258c5-22-9-32-24-25L79 245c-21 8-21 21-4 26l83 26 190-121c9-5 17-3 11 4"
    />
  </svg>
)

/** 时钟 / 定时任务图标 */
export const IconClock = ({ size = 15 }: { size?: number }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="8" cy="8" r="6" />
    <path d="M8 4.6V8l2.3 1.4" />
  </svg>
)

/** 麦克风 / 语音输入图标 */
export const IconMic = ({ size = 15 }: { size?: number }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <rect x="5.5" y="1.8" width="5" height="8" rx="2.5" />
    <path d="M3.2 7.8a4.8 4.8 0 0 0 9.6 0M8 12.6V14.5M5.8 14.5h4.4" />
  </svg>
)

/** 魔法棒 / 优化提示词图标（对齐 cc-haha v0.9.6 Wand） */
export const IconSparkle = ({ size = 15 }: { size?: number }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round">
    <path d="M11.6 2.2l2.2 2.2L4.9 13.3 2.7 11.1 11.6 2.2z" />
    <path d="M9.6 4.2l2.2 2.2" />
    <path d="M3.2 2.2v1.6M2.4 3h1.6M13 10.6v1.8M12.1 11.5h1.8" />
  </svg>
)

/** 手机连接图标 */
export const IconSmartphone = ({ size = 15 }: { size?: number }) => (
  <Svg size={size}>
    <rect x="6" y="2.5" width="12" height="19" rx="2.5" />
    <path d="M11 18h2" />
  </Svg>
)

/** 平板设备图标 */
export const IconTablet = ({ size = 15 }: { size?: number }) => (
  <Svg size={size}>
    <rect x="3.5" y="2.5" width="17" height="19" rx="2.5" />
    <path d="M11 18h2" />
  </Svg>
)

/** Wi-Fi 局域网图标 */
export const IconWifi = ({ size = 15 }: { size?: number }) => (
  <Svg size={size}>
    <path d="M5 12.55a11 11 0 0 1 14.08 0" />
    <path d="M1.42 9a16 16 0 0 1 21.16 0" />
    <path d="M8.53 16.11a6 6 0 0 1 6.95 0" />
    <path d="M12 20h.01" />
  </Svg>
)

/** 二维码图标 */
export const IconQrCode = ({ size = 16 }: { size?: number }) => (
  <Svg size={size}>
    <rect x="3" y="3" width="7" height="7" rx="1" />
    <rect x="14" y="3" width="7" height="7" rx="1" />
    <rect x="3" y="14" width="7" height="7" rx="1" />
    <path d="M14 14h3v3h-3zM20 14h1v3M14 20h3M19 19h2v2h-2z" />
  </Svg>
)

/** 显示密码/令牌 */
export const IconEye = ({ size = 14 }: { size?: number }) => (
  <Svg size={size}>
    <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z" />
    <circle cx="12" cy="12" r="3" />
  </Svg>
)

/** 刷新 / 重新生成 */
export const IconRefresh = ({ size = 14 }: { size?: number }) => (
  <Svg size={size}>
    <path d="M21 12a9 9 0 1 1-2.64-6.36" />
    <path d="M21 3v6h-6" />
  </Svg>
)

/** 锁定（桌面专属设置只读标志） */
export const IconLock = ({ size = 14 }: { size?: number }) => (
  <Svg size={size}>
    <rect x="4" y="11" width="16" height="10" rx="2" />
    <path d="M8 11V7a4 4 0 0 1 8 0v4" />
  </Svg>
)

/** 左返回箭头 */
export const IconChevronLeft = ({ size = 16 }: { size?: number }) => (
  <Svg size={size}>
    <path d="M15 18l-6-6 6-6" />
  </Svg>
)

/** 右箭头 */
export const IconChevronRight = ({ size = 15 }: { size?: number }) => (
  <Svg size={size}>
    <path d="M9 6l6 6-6 6" />
  </Svg>
)

/** 断开连接 */
export const IconUnplug = ({ size = 15 }: { size?: number }) => (
  <Svg size={size}>
    <path d="M19 5l-3 3M5 19l3-3M9 7l8 8-2.5 2.5a3.5 3.5 0 0 1-5 0l-3-3a3.5 3.5 0 0 1 0-5L9 7z" />
    <path d="M12.5 6.5l2-2M15.5 9.5l2-2" />
  </Svg>
)

/** 诊断 / 健康脉冲 */
export const IconHeartPulse = ({ size = 15 }: { size?: number }) => (
  <Svg size={size}>
    <path d="M19 14c1.49-1.46 3-3.21 3-5.5A5.5 5.5 0 0 0 16.5 3c-1.76 0-3 .5-4.5 2-1.5-1.5-2.74-2-4.5-2A5.5 5.5 0 0 0 2 8.5c0 2.3 1.5 4.05 3 5.5l7 7Z" />
    <path d="M3.22 12H9.5l.5-1 2 4.5 2-7 1.5 3.5h5.27" />
  </Svg>
)

/** 关于 / 信息 */
export const IconInfo = ({ size = 15 }: { size?: number }) => (
  <Svg size={size}>
    <circle cx="12" cy="12" r="9" />
    <path d="M12 16v-4" />
    <path d="M12 8h.01" />
  </Svg>
)
