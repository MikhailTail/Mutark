/**
 * PixelBee —— 对齐 Antigravity Swarm 的 20×18 像素风小蜜蜂精灵与蜂巢头像框
 *
 * - Coordinator：暖金黑纹 + 像素小皇冠 + 冰蓝双翼，待命态左上角带像素 Z 睡眠标
 * - Worker / Verifier / Monitor / Narrator：带完整 1px 深色像素描边、可爱双竖眼与高饱和蜜蜂色板
 * - 使用 crispEdges 精确像素网格渲染，在 26px / 30px / 46px / 58px 等任意尺寸下都锐利精致
 */

import { useId } from 'react'

export interface BeePalette {
  highlight: string
  light: string
  main: string
  dark: string
  stripe: string
  outline: string
  bg: string
}

const QUEEN_PALETTE: BeePalette = {
  highlight: '#FFF7C2',
  light: '#FDE047',
  main: '#F5A623',
  dark: '#C97010',
  stripe: '#3B1E10',
  outline: '#241109',
  bg: '#16171d',
}

const WORKER_PALETTES: BeePalette[] = [
  // 玫粉（对齐 Antigravity 截图中的 @reviewer）
  {
    highlight: '#FCE7F3',
    light: '#F9A8D4',
    main: '#EC4899',
    dark: '#BE185D',
    stripe: '#32102C',
    outline: '#1D091B',
    bg: '#1f1428',
  },
  // 紫罗兰（对齐 Antigravity 截图中的 @writer）
  {
    highlight: '#F3E8FF',
    light: '#C4B5FD',
    main: '#8B5CF6',
    dark: '#6D28D9',
    stripe: '#231340',
    outline: '#140A29',
    bg: '#191529',
  },
  // 天青蓝
  {
    highlight: '#E0F2FE',
    light: '#7DD3FC',
    main: '#38BDF8',
    dark: '#0284C7',
    stripe: '#0E2438',
    outline: '#091624',
    bg: '#121f2a',
  },
  // 翠绿
  {
    highlight: '#D1FAE5',
    light: '#6EE7B7',
    main: '#10B981',
    dark: '#047857',
    stripe: '#0B2B22',
    outline: '#061B15',
    bg: '#11221e',
  },
  // 珊瑚橘
  {
    highlight: '#FFEDD5',
    light: '#FDBA74',
    main: '#FB923C',
    dark: '#C2410C',
    stripe: '#381B0E',
    outline: '#220E06',
    bg: '#241813',
  },
  // 玫瑰红
  {
    highlight: '#FFE4E6',
    light: '#FDA4AF',
    main: '#F43F5E',
    dark: '#BE123C',
    stripe: '#38101C',
    outline: '#210810',
    bg: '#24141b',
  },
]

export function beePaletteFor(name: string): BeePalette {
  if (name === 'coordinator') return QUEEN_PALETTE
  let h = 0
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) | 0
  return WORKER_PALETTES[Math.abs(h) % WORKER_PALETTES.length]!
}

/** 纯像素小蜜蜂 SVG（20×18 经典 RPG 像素描边精灵，可直接放入 Graph 蜂室或头像框） */
export function PixelBeeSprite({
  name,
  size = 44,
  facing = 'left',
  sleeping = false,
  working = false,
  dimmed = false,
}: {
  name: string
  size?: number
  facing?: 'left' | 'right'
  sleeping?: boolean
  working?: boolean
  dimmed?: boolean
}) {
  const isQueen = name === 'coordinator'
  const p = beePaletteFor(name)
  const flip = facing === 'right'

  return (
    <svg
      width={size}
      height={Math.round((size * 18) / 20)}
      viewBox="0 0 20 18"
      shapeRendering="crispEdges"
      aria-hidden="true"
      className={`px-bee ${working ? 'is-working' : ''} ${dimmed ? 'is-dimmed' : ''}`}
    >
      <g transform={flip ? 'translate(20,0) scale(-1,1)' : undefined}>
        {/* 后侧与前侧冰蓝透明像素双翼 */}
        <g className="px-bee-wing">
          <rect x="10" y="2" width="4" height="1" fill="#93C5FD" opacity="0.85" />
          <rect x="9" y="3" width="6" height="2" fill="#DBEAFE" />
          <rect x="10" y="5" width="5" height="1" fill="#93C5FD" />
          <rect x="11" y="3" width="3" height="1" fill="#FFFFFF" />
          {/* 第二片微错位翼尖 */}
          <rect x="13" y="4" width="3" height="2" fill="#BFDBFE" opacity="0.9" />
          <rect x="14" y="5" width="2" height="1" fill="#60A5FA" opacity="0.8" />
        </g>

        {/* Coordinator 金色像素小皇冠（3 齿 + 暖红底座） */}
        {isQueen && (
          <g>
            <rect x="4" y="2" width="1" height="2" fill="#FEF08A" />
            <rect x="6" y="1" width="1" height="3" fill="#FEF08A" />
            <rect x="8" y="2" width="1" height="2" fill="#FACC15" />
            <rect x="4" y="4" width="5" height="1" fill="#EA580C" />
            <rect x="5" y="3" width="1" height="1" fill="#F59E0B" />
            <rect x="7" y="3" width="1" height="1" fill="#F59E0B" />
          </g>
        )}

        {/* 1px 深色像素外轮廓（让圆滚滚的蜜蜂在暗黑蜂室上极具像素立体感） */}
        <rect x="5" y="5" width="8" height="1" fill={p.outline} />
        <rect x="3" y="6" width="2" height="1" fill={p.outline} />
        <rect x="13" y="6" width="2" height="1" fill={p.outline} />
        <rect x="2" y="7" width="1" height="5" fill={p.outline} />
        <rect x="15" y="7" width="1" height="5" fill={p.outline} />
        <rect x="3" y="12" width="2" height="1" fill={p.outline} />
        <rect x="13" y="12" width="2" height="1" fill={p.outline} />
        <rect x="5" y="13" width="8" height="1" fill={p.outline} />

        {/* 圆润躯干四阶像素着色 */}
        <rect x="5" y="6" width="8" height="1" fill={p.highlight} />
        <rect x="4" y="7" width="11" height="2" fill={p.light} />
        <rect x="3" y="8" width="12" height="3" fill={p.main} />
        <rect x="4" y="11" width="10" height="1" fill={p.dark} />
        <rect x="5" y="12" width="8" height="1" fill={p.dark} />

        {/* 脸部高光区（更亮的正面圆脸） */}
        <rect x="4" y="7" width="4" height="4" fill={p.light} />
        <rect x="4" y="7" width="3" height="2" fill={p.highlight} />

        {/* 两条清晰纵向深色条纹 */}
        <rect x="9" y="6" width="2" height="7" fill={p.stripe} />
        <rect x="12" y="6" width="2" height="7" fill={p.stripe} />
        {/* 条纹顶部微高光保持圆球体积感 */}
        <rect x="9" y="7" width="1" height="1" fill={p.dark} opacity="0.5" />
        <rect x="12" y="7" width="1" height="1" fill={p.dark} opacity="0.5" />

        {/* 可爱像素双竖眼（1×2px 深眸） */}
        <rect x="4" y="8" width="1" height="2" fill="#111116" />
        <rect x="6" y="8" width="1" height="2" fill="#111116" />
        {/* 极细眼神高光 */}
        <rect x="4" y="8" width="1" height="1" fill="#FFFFFF" opacity="0.45" />

        {/* 尾部小刺 */}
        <rect x="16" y="9" width="2" height="2" fill={p.outline} />
        <rect x="16" y="9" width="1" height="1" fill={p.stripe} />

        {/* 像素小脚 */}
        <rect x="6" y="14" width="1" height="1" fill={p.outline} />
        <rect x="8" y="14" width="1" height="1" fill={p.outline} />
        <rect x="11" y="14" width="1" height="1" fill={p.outline} />
      </g>

      {/* 待命睡眠像素 "Z"（左上角，对齐 Antigravity Coordinator 卡片） */}
      {sleeping && (
        <g className="px-bee-zzz" fill="#A5B4FC" opacity="0.9">
          <rect x="0" y="1" width="3" height="1" />
          <rect x="1" y="2" width="1" height="1" />
          <rect x="0" y="3" width="3" height="1" />
        </g>
      )}
    </svg>
  )
}

/** 带微弱六边形蜂巢暗纹的像素蜜蜂头像方块（Overview / Board / Members / Drawer 共用） */
export function PixelBeeAvatar({
  name,
  size = 44,
  sleeping = false,
  working = false,
  dimmed = false,
}: {
  name: string
  size?: number
  sleeping?: boolean
  working?: boolean
  dimmed?: boolean
}) {
  const uid = useId().replace(/:/g, '')
  const p = beePaletteFor(name)
  const beeSize = Math.round(size * 0.8)
  const radius = size >= 40 ? 10 : size >= 28 ? 7 : 6

  return (
    <span
      className={`px-bee-avatar ${working ? 'is-working' : ''} ${dimmed ? 'is-dimmed' : ''}`}
      style={{
        width: size,
        height: size,
        borderRadius: radius,
        background: p.bg,
        borderColor: working ? p.main : undefined,
      }}
    >
      <svg className="px-bee-avatar-bg" width={size} height={size} viewBox="0 0 44 44" aria-hidden="true">
        <defs>
          <pattern id={`abg-${uid}`} width="16" height="14" patternUnits="userSpaceOnUse">
            <path
              d="M4 0 L12 0 L16 7 L12 14 L4 14 L0 7 Z"
              fill="none"
              stroke="rgba(255,255,255,0.07)"
              strokeWidth="0.9"
            />
          </pattern>
        </defs>
        <rect width="44" height="44" fill={`url(#abg-${uid})`} />
      </svg>
      <PixelBeeSprite
        name={name}
        size={beeSize}
        sleeping={sleeping}
        working={working}
        dimmed={dimmed}
      />
    </span>
  )
}
