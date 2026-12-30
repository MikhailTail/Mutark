/**
 * WelcomeSeasonalAccent —— 欢迎页输入框四季与节日人类活动微场景彩蛋
 *
 * - 严格基于系统日期 + IANA 时区 + 南北半球自动判断（不可手动切换）
 * - 支持真实农历（Intl Chinese Calendar）自动识别春节与中秋（东亚时区）
 * - 支持圣诞节（含南半球夏日圣诞）、元旦跨年、万圣节等节日彩蛋
 * - 春/夏/秋/冬均配有独立的人类活动微场景与 Gemini 柔和配色
 */

import { useMemo, useState } from 'react'

export type SeasonKey = 'spring' | 'summer' | 'autumn' | 'winter'
export type FestivalKey = 'christmas' | 'newyear' | 'lunar-newyear' | 'mid-autumn' | 'halloween' | null

const STORAGE_ENABLED_KEY = 'mutark.welcome.seasonEgg'

const SOUTHERN_PREFIXES = [
  'Australia/',
  'Antarctica/',
  'America/Argentina/',
  'Indian/Antananarivo',
  'Indian/Mauritius',
  'Indian/Reunion',
  'Indian/Mayotte',
]

const SOUTHERN_EXACT = new Set([
  'Pacific/Auckland', 'Pacific/Chatham', 'Pacific/Fiji', 'Pacific/Tongatapu',
  'Pacific/Apia', 'Pacific/Port_Moresby', 'Pacific/Tahiti', 'Pacific/Noumea',
  'Pacific/Efate', 'Pacific/Rarotonga', 'America/Sao_Paulo', 'America/Rio_Branco',
  'America/Manaus', 'America/Cuiaba', 'America/Campo_Grande', 'America/Porto_Velho',
  'America/Belem', 'America/Fortaleza', 'America/Recife', 'America/Bahia',
  'America/Maceio', 'America/Araguaina', 'America/Santarem', 'America/Santiago',
  'America/Punta_Arenas', 'America/Montevideo', 'America/Asuncion', 'America/La_Paz',
  'America/Lima', 'Africa/Johannesburg', 'Africa/Maputo', 'Africa/Gaborone',
  'Africa/Harare', 'Africa/Lusaka', 'Africa/Windhoek', 'Africa/Maseru',
  'Africa/Mbabane', 'Africa/Lilongwe', 'Africa/Blantyre', 'Africa/Antananarivo',
  'Africa/Dar_es_Salaam', 'Africa/Kinshasa', 'Africa/Lubumbashi', 'Africa/Luanda',
  'Asia/Jakarta', 'Asia/Makassar', 'Asia/Jayapura',
])

const EAST_ASIA_TZ = new Set([
  'Asia/Shanghai', 'Asia/Chongqing', 'Asia/Harbin', 'Asia/Urumqi',
  'Asia/Hong_Kong', 'Asia/Taipei', 'Asia/Macau', 'Asia/Tokyo',
  'Asia/Seoul', 'Asia/Singapore',
])

function isSouthernHemisphere(tz: string): boolean {
  if (!tz) return false
  if (SOUTHERN_EXACT.has(tz)) return true
  return SOUTHERN_PREFIXES.some(p => tz.startsWith(p))
}

function getLunarMonthDay(date: Date): { month: number; day: number } | null {
  try {
    const parts = new Intl.DateTimeFormat('en-US-u-ca-chinese', { month: 'numeric', day: 'numeric' }).formatToParts(date)
    const m = Number(parts.find(p => p.type === 'month')?.value)
    const d = Number(parts.find(p => p.type === 'day')?.value)
    if (Number.isFinite(m) && Number.isFinite(d) && m >= 1 && m <= 12 && d >= 1 && d <= 30) {
      return { month: m, day: d }
    }
  } catch {
    /* ignore */
  }
  return null
}

function detectContext() {
  const now = new Date()
  const timeZone = typeof Intl !== 'undefined' ? Intl.DateTimeFormat().resolvedOptions().timeZone || '' : ''
  const southern = isSouthernHemisphere(timeZone)
  const eastAsia = EAST_ASIA_TZ.has(timeZone)
  const m = now.getMonth() + 1
  const d = now.getDate()

  let season: SeasonKey
  if (m >= 3 && m <= 5) season = southern ? 'autumn' : 'spring'
  else if (m >= 6 && m <= 8) season = southern ? 'winter' : 'summer'
  else if (m >= 9 && m <= 11) season = southern ? 'spring' : 'autumn'
  else season = southern ? 'summer' : 'winter'

  let festival: FestivalKey = null
  const lunar = getLunarMonthDay(now)
  if (eastAsia && lunar && ((lunar.month === 12 && lunar.day >= 23) || (lunar.month === 1 && lunar.day <= 15))) {
    festival = 'lunar-newyear'
  } else if (eastAsia && lunar && lunar.month === 8 && lunar.day >= 12 && lunar.day <= 17) {
    festival = 'mid-autumn'
  } else if (m === 12 && d >= 18 && d <= 26) {
    festival = 'christmas'
  } else if ((m === 12 && d >= 29) || (m === 1 && d <= 3)) {
    festival = 'newyear'
  } else if ((m === 10 && d >= 25) || (m === 11 && d === 1)) {
    festival = 'halloween'
  }

  return { season, festival, hemisphere: southern ? 'south' : 'north', eastAsia, timeZone }
}

const SEASON_META: Record<SeasonKey, { label: string; glyph: string; count: number }> = {
  spring: { label: '春日踏青', glyph: '❀', count: 11 },
  summer: { label: '夏日海风', glyph: '✦', count: 11 },
  autumn: { label: '秋意露营', glyph: '🍂', count: 10 },
  winter: { label: '冬日初雪', glyph: '❄', count: 16 },
}

const FESTIVAL_LABEL: Record<Exclude<FestivalKey, null>, { label: string; glyph: string }> = {
  christmas: { label: '圣诞快乐', glyph: '🎄' },
  newyear: { label: '新年快乐', glyph: '✨' },
  'lunar-newyear': { label: '新春佳节', glyph: '🏮' },
  'mid-autumn': { label: '中秋团圆', glyph: '🌕' },
  halloween: { label: '万圣之夜', glyph: '🎃' },
}

function seeded(i: number, salt: number): number {
  const x = Math.sin(i * 127.1 + salt * 311.7) * 43758.5453123
  return x - Math.floor(x)
}

/** 节日装饰挂件（按日期/时区叠加在任意季节顶缘） */
function FestivalProps({ festival }: { festival: FestivalKey }) {
  if (!festival) return null

  if (festival === 'christmas') {
    return (
      <div className="ws-festival-xmas" title="圣诞彩蛋">
        <svg width="46" height="32" viewBox="0 0 46 32" fill="none">
          {/* 迷你圣诞树 */}
          <rect x="13" y="24" width="4" height="5" rx="1" fill="#92400e" />
          <path d="M15 4L6.5 16h17L15 4z" fill="#34a853" />
          <path d="M15 10L5 24h20L15 10z" fill="#2e944b" />
          {/* 顶星 */}
          <circle cx="15" cy="3.5" r="2.2" fill="#fbbc04" className="ws-twinkle" />
          {/* 彩灯 */}
          <circle cx="12" cy="13" r="1.2" fill="#ea4335" className="ws-twinkle-a" />
          <circle cx="18" cy="14" r="1.2" fill="#fbbc04" className="ws-twinkle-b" />
          <circle cx="10.5" cy="20" r="1.3" fill="#4285f4" className="ws-twinkle-b" />
          <circle cx="19" cy="20.5" r="1.3" fill="#ea4335" className="ws-twinkle-a" />
          {/* 小礼物盒 */}
          <rect x="27" y="20" width="10" height="9" rx="1.5" fill="#ea4335" />
          <path d="M32 20v9M27 24h10" stroke="#fbbc04" strokeWidth="1.5" />
        </svg>
      </div>
    )
  }

  if (festival === 'newyear') {
    return (
      <div className="ws-festival-newyear" title="元旦烟花彩蛋">
        <svg width="44" height="28" viewBox="0 0 44 28" fill="none">
          <g className="ws-twinkle-a" stroke="#fbbc04" strokeWidth="1.4" strokeLinecap="round">
            <path d="M12 4v3M12 13v3M6 10h3M15 10h3M8 6l2 2M14 12l2 2M16 6l-2 2M10 12l-2 2" />
          </g>
          <g className="ws-twinkle-b" stroke="#60a5fa" strokeWidth="1.3" strokeLinecap="round">
            <path d="M32 6v2.5M32 13.5v2.5M27.5 11h2.5M34 11h2.5" />
          </g>
        </svg>
      </div>
    )
  }

  if (festival === 'lunar-newyear') {
    return (
      <div className="ws-festival-lanterns" title="春节红灯笼彩蛋">
        <svg width="42" height="30" viewBox="0 0 42 30" fill="none">
          <g className="ws-lantern-sway">
            <path d="M12 0v6" stroke="#d97706" strokeWidth="1.2" />
            <ellipse cx="12" cy="13" rx="6" ry="7" fill="#ef4444" stroke="#f59e0b" strokeWidth="1" />
            <path d="M12 20v6" stroke="#f59e0b" strokeWidth="1.5" strokeLinecap="round" />
          </g>
          <g className="ws-lantern-sway-b">
            <path d="M30 0v8" stroke="#d97706" strokeWidth="1.2" />
            <ellipse cx="30" cy="14" rx="5.5" ry="6" fill="#dc2626" stroke="#fbbf24" strokeWidth="1" />
            <path d="M30 20v5" stroke="#fbbf24" strokeWidth="1.5" strokeLinecap="round" />
          </g>
        </svg>
      </div>
    )
  }

  if (festival === 'mid-autumn') {
    return (
      <div className="ws-festival-moon" title="中秋明月彩蛋">
        <svg width="46" height="28" viewBox="0 0 46 28" fill="none">
          <circle cx="24" cy="12" r="8" fill="#fef08a" className="ws-twinkle" />
          <path d="M8 18c4-3 10-3 14 0" stroke="rgba(255,255,255,0.85)" strokeWidth="3" strokeLinecap="round" />
        </svg>
      </div>
    )
  }

  if (festival === 'halloween') {
    return (
      <div className="ws-festival-halloween" title="万圣节彩蛋">
        <svg width="44" height="28" viewBox="0 0 44 28" fill="none">
          <rect x="13" y="9" width="2.5" height="4" rx="0.8" fill="#15803d" />
          <ellipse cx="14" cy="19" rx="7.5" ry="6.2" fill="#f97316" />
          <circle cx="11.5" cy="18" r="1.1" fill="#fef08a" />
          <circle cx="16.5" cy="18" r="1.1" fill="#fef08a" />
          <path d="M10.5 21.5l1.5 1 2-1 2 1 1.5-1" stroke="#fef08a" strokeWidth="1" strokeLinecap="round" />
          <path d="M28 9c2-2 4-2 5 0 1-2 3-2 5 0-2 1-3.5 1-5 2-1.5-1-3-1-5-2z" fill="#334155" className="ws-bat-flutter" />
        </svg>
      </div>
    )
  }

  return null
}

/** 冬季顶缘微场景：雪坡 + 滑冰小人 + 堆雪人（圣诞季戴红帽） + 打雪仗 */
function WinterRimScene({ isChristmas }: { isChristmas: boolean }) {
  return (
    <div className="ws-scene ws-scene-winter" aria-hidden="true">
      <svg className="ws-snow-bank" viewBox="0 0 720 26" preserveAspectRatio="none">
        <defs>
          <linearGradient id="wsSnowGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="rgba(255,255,255,0.94)" />
            <stop offset="100%" stopColor="rgba(219,234,254,0.78)" />
          </linearGradient>
        </defs>
        <path
          d="M0 19 C90 10, 175 23, 270 15 C365 8, 450 22, 545 14 C625 8, 675 18, 720 13 L720 26 L0 26 Z"
          fill="url(#wsSnowGrad)"
        />
        <path
          d="M0 19 C90 10, 175 23, 270 15 C365 8, 450 22, 545 14 C625 8, 675 18, 720 13"
          fill="none"
          stroke="rgba(168,199,250,0.68)"
          strokeWidth="1.2"
        />
      </svg>

      {/* 滑冰小人 */}
      <div className="ws-skater">
        <svg width="26" height="26" viewBox="0 0 28 28" fill="none">
          <path d="M3 24.5h9" stroke="#93c5fd" strokeWidth="1.2" strokeLinecap="round" opacity="0.6" />
          <path d="M12.5 11.5c-2.5 0.5-4.5-0.2-6-1.4" stroke={isChristmas ? '#ef4444' : '#60a5fa'} strokeWidth="2.1" strokeLinecap="round" />
          <path d="M14 17l-2.8 5.2M15.5 17l3.2 4.2" stroke="#334155" strokeWidth="1.8" strokeLinecap="round" />
          <path d="M9.6 22.8h3.4M17.4 21.8l3 .8" stroke="#1e40af" strokeWidth="1.7" strokeLinecap="round" />
          <path d="M13 11.5c1.5 0 3.2 1 3.4 3l.1 3.2h-4.4l-.2-3.4c-.1-1.5.2-2.8 1.1-2.8z" fill="#4285f4" />
          <path d="M14.8 12.6l4.6-1.8M12 13.2l-3.6 2.1" stroke="#3b82f6" strokeWidth="1.8" strokeLinecap="round" />
          <circle cx="15" cy="7.8" r="3.1" fill="#fde6d2" />
          <path d="M12 7.2c.4-2.5 5.4-2.5 6 0z" fill={isChristmas ? '#ef4444' : '#60a5fa'} />
          <circle cx="15" cy="4.2" r="1.2" fill="#ffffff" />
        </svg>
      </div>

      {/* 堆雪人 */}
      <div className="ws-snowman">
        <svg width="26" height="28" viewBox="0 0 28 30" fill="none">
          <path d="M8.5 16L4.5 13M19.5 16l4-2.8" stroke="#92400e" strokeWidth="1.4" strokeLinecap="round" />
          <circle cx="14" cy="21.5" r="6.2" fill="#f8fafc" stroke="#bfdbfe" strokeWidth="1.1" />
          <circle cx="14" cy="20" r="0.9" fill="#475569" />
          <circle cx="14" cy="23.2" r="0.9" fill="#475569" />
          <circle cx="14" cy="11.6" r="4.4" fill="#ffffff" stroke="#bfdbfe" strokeWidth="1.1" />
          <path d="M10.1 15.2h7.8" stroke={isChristmas ? '#ef4444' : '#60a5fa'} strokeWidth="2.4" strokeLinecap="round" />
          <path d="M16.2 15.5l1.6 4.2" stroke={isChristmas ? '#dc2626' : '#3b82f6'} strokeWidth="2" strokeLinecap="round" />
          <circle cx="12.6" cy="10.9" r="0.7" fill="#334155" />
          <circle cx="15.4" cy="10.9" r="0.7" fill="#334155" />
          <path d="M14 12.1l3.6.7-3.6.8z" fill="#fb923c" />
          <path d="M9.8 8.3h8.4" stroke={isChristmas ? '#dc2626' : '#4285f4'} strokeWidth="1.8" strokeLinecap="round" />
          <path d="M11 8.3c.3-2.9 5.7-2.9 6 0z" fill={isChristmas ? '#ef4444' : '#60a5fa'} />
          <circle cx="14" cy="4.8" r="1.2" fill="#ffffff" />
        </svg>
      </div>

      {/* 打雪仗：弯腰捡球（地面余量 3→2→1→0）→ 挥臂抛物线命中 → 空弹时双人蹲地堆雪球补弹 */}
      <div className="ws-snowfight">
        <svg width="104" height="34" viewBox="0 0 104 34" fill="none">
          <defs>
            <linearGradient id="wsMoundGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="rgba(255,255,255,0.98)" />
              <stop offset="100%" stopColor="rgba(219,234,254,0.38)" />
            </linearGradient>
            <radialGradient id="wsBallGrad" cx="35%" cy="32%" r="68%">
              <stop offset="0%" stopColor="#ffffff" />
              <stop offset="68%" stopColor="#eff6ff" />
              <stop offset="100%" stopColor="#bfdbfe" />
            </radialGradient>
          </defs>

          {/* 中间柔和雪丘（无平底硬边，自然融入下方雪坡） */}
          <path d="M40 33.5 C44.5 25.5, 59.5 25.5, 64 33.5 Z" fill="url(#wsMoundGrad)" />
          <path
            d="M41.5 32.4 C45.5 26.2, 58.5 26.2, 62.5 32.4"
            stroke="rgba(147,197,253,0.78)"
            strokeWidth="0.9"
            strokeLinecap="round"
          />

          {/* 脚边备用雪球堆（每扔一次减少 1 颗：顶球 1 → 前底球 2 → 后底球 3；归零后堆雪球时按 3→2→1 逐颗堆回） */}
          <g className="ws-snow-ammo">
            <circle className="ws-ammo ws-ammo-l3" cx="24.5" cy="31.3" r="1.45" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.55" />
            <circle className="ws-ammo ws-ammo-l2" cx="27.3" cy="31.3" r="1.45" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.55" />
            <circle className="ws-ammo ws-ammo-l1" cx="25.9" cy="28.9" r="1.4" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.55" />
            <circle className="ws-ammo ws-ammo-r3" cx="79.5" cy="31.3" r="1.45" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.55" />
            <circle className="ws-ammo ws-ammo-r2" cx="76.7" cy="31.3" r="1.45" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.55" />
            <circle className="ws-ammo ws-ammo-r1" cx="78.1" cy="28.9" r="1.4" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.55" />
          </g>

          {/* 左侧小人（面向右） */}
          <g className="ws-thrower-left">
            {/* 副手：投掷时维持平衡，堆雪球时前伸与主手一起揉雪拍打 */}
            <g className="ws-offarm-left">
              <path d="M14.2 21.0 L11.4 23.8" stroke="#5b7bf0" strokeWidth="1.65" strokeLinecap="round" />
              <circle cx="11.3" cy="23.9" r="0.8" fill="#a5b4fc" />
            </g>
            <path className="ws-leg" d="M14.6 25.6 L12.8 31.2 M17.4 25.6 L19.2 31.2" stroke="#52627a" strokeWidth="1.75" strokeLinecap="round" />
            <path className="ws-boot" d="M12.2 31.3 h2.0 M18.6 31.3 h2.2" stroke="#334155" strokeWidth="1.5" strokeLinecap="round" />
            <rect x="12.7" y="19.0" width="6.6" height="7.4" rx="2.9" fill="#6384f6" />
            <path d="M13.1 19.3 h5.8" stroke="#a5b4fc" strokeWidth="2.0" strokeLinecap="round" />
            <path d="M13.2 19.6 L10.2 21.2" stroke="#818cf8" strokeWidth="1.55" strokeLinecap="round" />
            <circle cx="16.3" cy="15.4" r="3.1" fill="#fde6d2" />
            <circle cx="17.8" cy="15.2" r="0.65" fill="#334155" />
            <circle cx="17.3" cy="16.3" r="0.65" fill="#fda4af" opacity="0.8" />
            <path d="M13.4 14.3 C13.5 11.2, 19.1 11.2, 19.2 14.3 Z" fill="#6366f1" />
            <path d="M13.3 14.3 h6.0" stroke="#4f46e5" strokeWidth="1.2" strokeLinecap="round" />
            <circle cx="16.3" cy="11.1" r="1.2" fill="#ffffff" stroke="#a5b4fc" strokeWidth="0.45" />
            {/* 独立挥动的投掷手臂与手中待抛雪球 */}
            <g className="ws-arm-left">
              <path d="M17.0 20.6 L21.8 19.2" stroke="#4f46e5" strokeWidth="1.75" strokeLinecap="round" />
              <circle cx="22.0" cy="19.1" r="0.9" fill="#a5b4fc" />
              <circle className="ws-handball-left" cx="22.4" cy="18.9" r="2.15" fill="url(#wsBallGrad)" stroke="#60a5fa" strokeWidth="0.65" />
            </g>
          </g>

          {/* 右侧小人（面向左） */}
          <g className="ws-thrower-right">
            <g className="ws-offarm-right">
              <path d="M89.8 21.0 L92.6 23.8" stroke="#0ea5e9" strokeWidth="1.65" strokeLinecap="round" />
              <circle cx="92.7" cy="23.9" r="0.8" fill="#bae6fd" />
            </g>
            <path className="ws-leg" d="M89.4 25.6 L91.2 31.2 M86.6 25.6 L84.8 31.2" stroke="#52627a" strokeWidth="1.75" strokeLinecap="round" />
            <path className="ws-boot" d="M89.8 31.3 h2.0 M83.2 31.3 h2.2" stroke="#334155" strokeWidth="1.5" strokeLinecap="round" />
            <rect x="84.7" y="19.0" width="6.6" height="7.4" rx="2.9" fill="#38bdf8" />
            <path d="M85.1 19.3 h5.8" stroke={isChristmas ? '#fca5a5' : '#fda4af'} strokeWidth="2.0" strokeLinecap="round" />
            <path d="M90.8 19.6 L93.8 21.2" stroke={isChristmas ? '#ef4444' : '#fb7185'} strokeWidth="1.55" strokeLinecap="round" />
            <circle cx="87.7" cy="15.4" r="3.1" fill="#fde6d2" />
            <circle cx="86.2" cy="15.2" r="0.65" fill="#334155" />
            <circle cx="86.7" cy="16.3" r="0.65" fill="#fda4af" opacity="0.8" />
            <path d="M90.6 14.3 C90.5 11.2, 84.9 11.2, 84.8 14.3 Z" fill={isChristmas ? '#ef4444' : '#0284c7'} />
            <path d="M84.7 14.3 h6.0" stroke={isChristmas ? '#dc2626' : '#0369a1'} strokeWidth="1.2" strokeLinecap="round" />
            <circle cx="87.7" cy="11.1" r="1.2" fill="#ffffff" stroke={isChristmas ? '#fca5a5' : '#7dd3fc'} strokeWidth="0.45" />
            {/* 独立挥动的投掷手臂与手中待抛雪球 */}
            <g className="ws-arm-right">
              <path d="M87.0 20.6 L82.2 19.2" stroke="#0284c7" strokeWidth="1.75" strokeLinecap="round" />
              <circle cx="82.0" cy="19.1" r="0.9" fill="#bae6fd" />
              <circle className="ws-handball-right" cx="81.6" cy="18.9" r="2.15" fill="url(#wsBallGrad)" stroke="#60a5fa" strokeWidth="0.65" />
            </g>
          </g>

          {/* 堆雪球揉雪微溅粒子（补弹阶段每次拍雪时轻扬） */}
          <g className="ws-pack-left">
            <circle cx="23.6" cy="27.2" r="0.85" fill="#ffffff" stroke="#93c5fd" strokeWidth="0.4" />
            <circle cx="26.1" cy="25.6" r="0.95" fill="#e0f2fe" stroke="#93c5fd" strokeWidth="0.4" />
            <circle cx="28.3" cy="27.4" r="0.8" fill="#ffffff" stroke="#93c5fd" strokeWidth="0.4" />
          </g>
          <g className="ws-pack-right">
            <circle cx="80.4" cy="27.2" r="0.85" fill="#ffffff" stroke="#93c5fd" strokeWidth="0.4" />
            <circle cx="77.9" cy="25.6" r="0.95" fill="#e0f2fe" stroke="#93c5fd" strokeWidth="0.4" />
            <circle cx="75.7" cy="27.4" r="0.8" fill="#ffffff" stroke="#93c5fd" strokeWidth="0.4" />
          </g>

          {/* 飞行雪球（精确衔接出手瞬间坐标，置于最上层防止被身体遮挡） */}
          <circle className="ws-ball-lr" cx="24.3" cy="19.2" r="2.2" fill="url(#wsBallGrad)" stroke="#60a5fa" strokeWidth="0.65" />
          <circle className="ws-ball-rl" cx="79.7" cy="19.2" r="2.2" fill="url(#wsBallGrad)" stroke="#60a5fa" strokeWidth="0.65" />

          {/* 命中雪花炸开粒子（右侧受击 & 左侧受击） */}
          <g className="ws-splat-right">
            <circle cx="84.7" cy="19.2" r="2.6" fill="none" stroke="#93c5fd" strokeWidth="0.85" opacity="0.72" />
            <circle cx="82.2" cy="16.4" r="1.2" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.45" />
            <circle cx="87.4" cy="16.8" r="1.05" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.45" />
            <circle cx="81.6" cy="20.4" r="1.0" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.45" />
            <circle cx="86.9" cy="22.1" r="1.15" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.45" />
            <circle cx="84.4" cy="15.3" r="0.9" fill="#e0f2fe" />
          </g>
          <g className="ws-splat-left">
            <circle cx="19.3" cy="19.2" r="2.6" fill="none" stroke="#93c5fd" strokeWidth="0.85" opacity="0.72" />
            <circle cx="21.8" cy="16.4" r="1.2" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.45" />
            <circle cx="16.6" cy="16.8" r="1.05" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.45" />
            <circle cx="22.4" cy="20.4" r="1.0" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.45" />
            <circle cx="17.1" cy="22.1" r="1.15" fill="url(#wsBallGrad)" stroke="#93c5fd" strokeWidth="0.45" />
            <circle cx="19.6" cy="15.3" r="0.9" fill="#e0f2fe" />
          </g>
        </svg>
      </div>
    </div>
  )
}

/** 春季顶缘微场景：草坡 + 赏樱野餐 + 放风筝小人 + 蝴蝶 */
function SpringRimScene() {
  return (
    <div className="ws-scene ws-scene-spring" aria-hidden="true">
      <svg className="ws-snow-bank" viewBox="0 0 720 24" preserveAspectRatio="none">
        <path d="M0 18 C140 10, 290 21, 450 13 C580 8, 650 18, 720 14 L720 24 L0 24 Z" fill="rgba(252,231,243,0.72)" />
        <path d="M0 18 C140 10, 290 21, 450 13 C580 8, 650 18, 720 14" fill="none" stroke="rgba(244,167,185,0.58)" strokeWidth="1.2" />
      </svg>
      {/* 樱花树与野餐垫 */}
      <div className="ws-spring-picnic">
        <svg width="56" height="30" viewBox="0 0 56 30" fill="none">
          <path d="M16 26v-11" stroke="#92400e" strokeWidth="2.4" strokeLinecap="round" />
          <circle cx="16" cy="11" r="7.5" fill="#fbcfe8" />
          <circle cx="11" cy="13" r="4.5" fill="#f9a8d4" />
          <circle cx="21" cy="13" r="4.5" fill="#f9a8d4" />
          <path d="M26 26h20l-2-3H28l-2 3z" fill="#fde68a" />
          <circle cx="34" cy="19" r="2.7" fill="#fde6d2" />
          <rect x="31.5" y="21.5" width="5" height="4" rx="1.5" fill="#ec4899" />
          <rect x="39" y="22.5" width="3" height="2.4" rx="0.6" fill="#ffffff" stroke="#cbd5e1" strokeWidth="0.6" />
        </svg>
      </div>
      {/* 放风筝小人 */}
      <div className="ws-spring-kite">
        <svg width="64" height="32" viewBox="0 0 64 32" fill="none">
          <g className="ws-kite-bob">
            <path d="M46 4l5 5-5 5-5-5 5-5z" fill="#f472b6" />
            <path d="M46 14c-3 3-6 2-8 5" stroke="#c084fc" strokeWidth="1" strokeLinecap="round" />
          </g>
          <path d="M16 20 Q30 16 44 10" stroke="#94a3b8" strokeWidth="0.9" fill="none" />
          <path d="M12 24l-2 5M15 24l2 5" stroke="#334155" strokeWidth="1.6" strokeLinecap="round" />
          <rect x="10.5" y="18" width="5.5" height="6.5" rx="2.2" fill="#a78bfa" />
          <circle cx="13.2" cy="15" r="2.7" fill="#fde6d2" />
        </svg>
      </div>
    </div>
  )
}

/** 夏季顶缘微场景：海浪 + 遮阳伞（南半球圣诞带红帽） + 冲浪小人 */
function SummerRimScene({ isChristmas }: { isChristmas: boolean }) {
  return (
    <div className="ws-scene ws-scene-summer" aria-hidden="true">
      <svg className="ws-snow-bank" viewBox="0 0 720 24" preserveAspectRatio="none">
        <path d="M0 17 C120 9, 250 22, 380 13 C510 6, 620 19, 720 12 L720 24 L0 24 Z" fill="rgba(224,242,254,0.78)" />
        <path d="M0 17 C120 9, 250 22, 380 13 C510 6, 620 19, 720 12" fill="none" stroke="rgba(56,189,248,0.55)" strokeWidth="1.2" />
      </svg>
      {/* 海滩遮阳伞与躺椅 */}
      <div className="ws-summer-beach">
        <svg width="46" height="30" viewBox="0 0 46 30" fill="none">
          <path d="M16 26l4-16" stroke="#92400e" strokeWidth="1.6" strokeLinecap="round" />
          <path d="M8 13c3-6 17-7 22 0z" fill={isChristmas ? '#ef4444' : '#38bdf8'} />
          <path d="M14 12.5c2-4 7-4 9 0z" fill="#ffffff" opacity="0.85" />
          <path d="M26 24h12l-2-4" stroke="#f59e0b" strokeWidth="2" strokeLinecap="round" />
        </svg>
      </div>
      {/* 冲浪小人 */}
      <div className="ws-summer-surfer">
        <svg width="34" height="28" viewBox="0 0 34 28" fill="none">
          <ellipse cx="17" cy="24" rx="11" ry="2.6" fill="#0ea5e9" />
          <path d="M15 17l-2.5 5.5M18 17l2.5 5.5" stroke="#334155" strokeWidth="1.7" strokeLinecap="round" />
          <rect x="13.5" y="11" width="6" height="6.5" rx="2.2" fill="#f59e0b" />
          <path d="M19.5 13l5-2M13.5 13l-5 1.5" stroke="#fbbf24" strokeWidth="1.6" strokeLinecap="round" />
          <circle cx="16.5" cy="8" r="2.7" fill="#fde6d2" />
        </svg>
      </div>
    </div>
  )
}

/** 秋季顶缘微场景：金秋丘陵 + 露营小帐篷与篝火 + 散步喝咖啡小人 */
function AutumnRimScene() {
  return (
    <div className="ws-scene ws-scene-autumn" aria-hidden="true">
      <svg className="ws-snow-bank" viewBox="0 0 720 24" preserveAspectRatio="none">
        <path d="M0 17 C130 9, 280 21, 430 13 C560 7, 650 18, 720 13 L720 24 L0 24 Z" fill="rgba(254,243,199,0.72)" />
        <path d="M0 17 C130 9, 280 21, 430 13 C560 7, 650 18, 720 13" fill="none" stroke="rgba(245,158,11,0.52)" strokeWidth="1.2" />
      </svg>
      {/* 露营帐篷 + 篝火 */}
      <div className="ws-autumn-camp">
        <svg width="56" height="30" viewBox="0 0 56 30" fill="none">
          <path d="M6 26L18 9l12 17H6z" fill="#ea580c" opacity="0.88" />
          <path d="M18 9l-3 17h6L18 9z" fill="#fed7aa" />
          <path d="M36 25l8-3M36 22l8 3" stroke="#78350f" strokeWidth="1.6" strokeLinecap="round" />
          <path d="M40 15c2 3 3.5 5 2 8-1.5 1-3.5 1-4.5 0-1-3 .5-5 2.5-8z" fill="#f59e0b" className="ws-twinkle-a" />
        </svg>
      </div>
      {/* 散步喝咖啡小人 */}
      <div className="ws-autumn-walker">
        <svg width="26" height="28" viewBox="0 0 26 28" fill="none">
          <path d="M11 19l-2 6M14 19l2 6" stroke="#334155" strokeWidth="1.7" strokeLinecap="round" />
          <rect x="9.5" y="12" width="6.2" height="7.5" rx="2.4" fill="#d97706" />
          <path d="M9.8 12.5h6" stroke="#fef3c7" strokeWidth="2" strokeLinecap="round" />
          <rect x="17" y="14.5" width="3.6" height="4.2" rx="0.8" fill="#ffffff" stroke="#b45309" strokeWidth="0.8" />
          <circle cx="12.6" cy="8.5" r="2.8" fill="#fde6d2" />
        </svg>
      </div>
    </div>
  )
}

export function WelcomeSeasonalAccent() {
  const ctx = useMemo(detectContext, [])
  const [enabled, setEnabled] = useState<boolean>(() => {
    try {
      return localStorage.getItem(STORAGE_ENABLED_KEY) !== '0'
    } catch {
      return true
    }
  })

  const meta = SEASON_META[ctx.season]
  const fest = ctx.festival ? FESTIVAL_LABEL[ctx.festival] : null
  const displayGlyph = fest ? fest.glyph : meta.glyph
  const displayLabel = fest ? `${meta.label} · ${fest.label}` : meta.label
  const hemisphereText = ctx.hemisphere === 'south' ? '南半球' : '北半球'
  const tooltip = `${hemisphereText} · ${displayLabel}${ctx.timeZone ? `（${ctx.timeZone}）` : ''} · 随系统时间与时区自动变化`

  const particles = useMemo(() => {
    return Array.from({ length: meta.count }, (_, i) => {
      const left = 2 + seeded(i, 1) * 96
      const size =
        ctx.season === 'winter'
          ? 2.8 + seeded(i, 2) * 3.8
          : ctx.season === 'summer'
            ? 2.8 + seeded(i, 2) * 3
            : 5.5 + seeded(i, 2) * 4.2
      const delay = seeded(i, 3) * 7
      const duration = 6.2 + seeded(i, 4) * 5.2
      const drift = (seeded(i, 5) - 0.5) * 32
      const opacity = 0.38 + seeded(i, 6) * 0.48
      return { id: `${ctx.season}-${i}`, left, size, delay, duration, drift, opacity }
    })
  }, [ctx.season, meta.count])

  const setEnabledPersist = (next: boolean) => {
    setEnabled(next)
    try {
      localStorage.setItem(STORAGE_ENABLED_KEY, next ? '1' : '0')
    } catch {
      /* ignore */
    }
  }

  if (!enabled) {
    return (
      <button
        type="button"
        className="welcome-season-restore"
        title={`显示${displayLabel}彩蛋`}
        aria-label={`显示${displayLabel}彩蛋`}
        onClick={() => setEnabledPersist(true)}
      >
        <span>{displayGlyph}</span>
      </button>
    )
  }

  return (
    <>
      <button
        type="button"
        className={`welcome-season-close-btn season-${ctx.season}`}
        title={`关闭彩蛋（${tooltip}）`}
        aria-label="关闭季节彩蛋"
        onClick={() => setEnabledPersist(false)}
      >
        ×
      </button>

      {ctx.season === 'winter' && <WinterRimScene isChristmas={ctx.festival === 'christmas'} />}
      {ctx.season === 'spring' && <SpringRimScene />}
      {ctx.season === 'summer' && <SummerRimScene isChristmas={ctx.festival === 'christmas'} />}
      {ctx.season === 'autumn' && <AutumnRimScene />}
      <FestivalProps festival={ctx.festival} />

      <div className={`welcome-season-overlay season-${ctx.season}`} aria-hidden="true">
        <div className="welcome-season-rim" />
        <div className="welcome-season-particles">
          {particles.map(p => (
            <span
              key={p.id}
              className="welcome-season-particle"
              style={{
                left: `${p.left}%`,
                width: `${p.size}px`,
                height: `${p.size}px`,
                opacity: p.opacity,
                animationDelay: `-${p.delay.toFixed(2)}s`,
                animationDuration: `${p.duration.toFixed(2)}s`,
                ['--season-drift' as string]: `${p.drift.toFixed(1)}px`,
              }}
            />
          ))}
        </div>
      </div>
    </>
  )
}
