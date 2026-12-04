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

/** 文件类型图标：按扩展名给不同色调（跟随主题用 currentColor，不硬编码色） */
export function FileIcon({ ext, size = 15 }: { ext: string; size?: number }) {
  const e = ext.toLowerCase()
  // 代码类：尖括号；配置：齿轮；文档：横线；图片：山形+太阳；样式：笔刷；默认：折角页
  if (['ts', 'tsx', 'js', 'jsx', 'mjs', 'cjs', 'json', 'css', 'scss', 'html', 'py', 'go', 'rs', 'java', 'c', 'cpp', 'rb', 'php', 'sh', 'yml', 'yaml', 'toml', 'xml'].includes(e)) {
    return (
      <Svg size={size}>
        <path d="M8 7l-4 5 4 5M16 7l4 5-4 5M13.5 5l-3 14" />
      </Svg>
    )
  }
  if (['png', 'jpg', 'jpeg', 'gif', 'svg', 'webp', 'ico'].includes(e)) {
    return (
      <Svg size={size}>
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <circle cx="8.5" cy="9.5" r="1.5" />
        <path d="M21 16l-5-5-9 9" />
      </Svg>
    )
  }
  if (['md', 'txt', 'log'].includes(e)) {
    return (
      <Svg size={size}>
        <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9l-6-6z" />
        <path d="M14 3v6h6M8 13h8M8 17h6" />
      </Svg>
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
