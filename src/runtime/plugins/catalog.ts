/**
 * Mutark 连接器市场完整目录 —— 1:1 对齐 cc-haha（55 项：3 CLI + 43 远程 MCP + 9 技能工具包）
 * 图标位于 desktop/public/connectors/<id>.svg（与 id 严格对应）。
 */

export type ConnectorCategory =
  | 'office'
  | 'productivity'
  | 'development'
  | 'data'
  | 'search'
  | 'design'
  | 'maps'
  | 'legal'
  | 'finance'

export type ConnectorRegion = 'china' | 'global'
export type ConnectorTransport = 'cli' | 'mcp' | 'skills'
export type ConnectorCollection = 'services' | 'tools'

export type RemoteAuthSpec =
  | { type: 'none' }
  | { type: 'oauth'; endpoint?: string; clientId?: string }
  | { type: 'api-key'; in: 'header' | 'query'; name: string; prefix?: string }

export interface FullConnectorEntry {
  id: string
  name: string
  category: ConnectorCategory
  region: ConnectorRegion
  collection: ConnectorCollection
  transport: ConnectorTransport
  description: string
  example: string
  requirements: string
  source?: string
  /** 远程 MCP 端点 */
  endpoint?: string
  /** 主认证方式 */
  auth?: RemoteAuthSpec
  /** 备选认证方式（如 OAuth 与 API Key 可切换） */
  alternateAuth?: RemoteAuthSpec
  credentialUrl?: string
  credentialHint?: string
  apiKeyPlaceholder?: string
  /** 工具包/CLI 信息 */
  version?: string
  packageName?: string
}

const bearer: RemoteAuthSpec = { type: 'api-key', in: 'header', name: 'Authorization', prefix: 'Bearer ' }
const oauth: RemoteAuthSpec = { type: 'oauth' }
const anonymous: RemoteAuthSpec = { type: 'none' }
const keyQuery = (name: string): RemoteAuthSpec => ({ type: 'api-key', in: 'query', name })

export const FULL_CONNECTOR_CATALOG: readonly FullConnectorEntry[] = [
  // ── 3 CLI 办公连接器 ────────────────────────────────────────────────
  {
    id: 'feishu', name: '飞书', category: 'office', region: 'china', collection: 'services', transport: 'cli',
    version: '1.0.95', packageName: '@larksuite/cli', source: 'https://github.com/larksuite/cli',
    description: '管理飞书文档、日历与办公协作（CLI / 技能引导读取与整理）。',
    example: '查找飞书文档中与项目计划相关的资料并整理要点。',
    requirements: '通过 @larksuite/cli 或飞书客户端/网页读取内容；写回线上文档前须经用户确认。',
  },
  {
    id: 'dingtalk', name: '钉钉', category: 'office', region: 'china', collection: 'services', transport: 'cli',
    version: '1.0.61', packageName: 'dingtalk-workspace-cli', source: 'https://gitee.com/DingTalk-Real-AI/dingtalk-workspace-cli',
    description: '钉钉群聊纪要整理与待办提取（需用户点名授权读取）。',
    example: '整理钉钉群聊中的项目周报结论与待办清单。',
    requirements: '通过 dingtalk-workspace-cli 或由用户粘贴/授权读取群消息，不得自动发言。',
  },
  {
    id: 'wecom', name: '企业微信', category: 'office', region: 'china', collection: 'services', transport: 'cli',
    version: '1.2.1', packageName: '@wecom/cli', source: 'https://github.com/WecomTeam/wecom-cli',
    description: '企微群消息汇总与待办整理（需用户粘贴或点名授权读取）。',
    example: '汇总企业微信群中本周的关键决策与未闭环事项。',
    requirements: '通过 @wecom/cli 或由用户粘贴/授权读取内容，不得自动发送任何消息。',
  },

  // ── 国内远程 MCP 连接器（19 项） ────────────────────────────────────
  {
    id: 'tencent-docs', name: '腾讯文档', category: 'office', region: 'china', collection: 'services', transport: 'mcp',
    description: '读取和整理在线文档、表格与协作资料。',
    example: '查找腾讯文档中与项目计划相关的资料。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换腾讯文档 MCP 个人访问令牌；仅可访问账号已有权限的文档。',
    source: 'https://developer.cloud.tencent.com.cn/mcp/server/11803', endpoint: 'https://docs.qq.com/openapi/mcp',
    auth: oauth, alternateAuth: { type: 'api-key', in: 'header', name: 'Authorization' },
    credentialUrl: 'https://docs.qq.com/open/auth/mcp.html', credentialHint: '打开腾讯文档 MCP 授权页登录并生成个人 Token。',
  },
  {
    id: 'jinshuju', name: '金数据', category: 'productivity', region: 'china', collection: 'services', transport: 'mcp',
    description: '查询表单与收集的数据，辅助统计和整理。',
    example: '查看金数据中最近收集的问卷结果并整理摘要。',
    requirements: '需要金数据账号，通过浏览器授权表单与数据访问权限。',
    source: 'https://open.jinshuju.net/mcp/oauth/', endpoint: 'https://jinshuju.net/mcp', auth: oauth,
  },
  {
    id: 'qingflow', name: '轻流', category: 'productivity', region: 'china', collection: 'services', transport: 'mcp',
    description: '查询轻流工作区应用与业务数据，辅助流程协作。',
    example: '查看轻流工作区中我有权限的应用，并整理待处理事项。',
    requirements: '需要轻流账号，通过浏览器授权；可访问范围继承工作区和应用权限，具体能力受套餐限制。',
    source: 'https://help-center.qingflow.com/docs/product-guides/qingflow-ai/atgqmmsnnnvogbo3/', endpoint: 'https://mcp.qingflow.com/mcp', auth: oauth,
  },
  {
    id: 'qcc', name: '企查查', category: 'data', region: 'china', collection: 'services', transport: 'mcp',
    description: '检索企业主体信息，核验工商登记与关联资料。',
    example: '查询我指定企业的工商登记信息，并列出来源。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换企查查 Agent 平台 API Key；查询受账号权限与积分限制。',
    source: 'https://agent.qcc.com/guide', endpoint: 'https://agent.qcc.com/mcp/company/stream',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://agent.qcc.com/guide', credentialHint: '登录企查查 Agent 平台控制台生成 API Key。',
  },
  {
    id: 'kuaicha', name: '同花顺快查', category: 'data', region: 'china', collection: 'services', transport: 'mcp',
    description: '检索企业工商、经营和风险资料，辅助主体核验。',
    example: '查询我指定企业的工商登记与经营异常信息，并区分已查到和缺失的数据。',
    requirements: '需要快查开放平台 API Key；服务仅限大陆 IP 访问，查询受账号额度与权限限制。',
    source: 'https://open.kuaicha365.com/mcp/', endpoint: 'https://bizveris.kuaicha365.com/mcp',
    auth: { type: 'api-key', in: 'header', name: 'open-authorization', prefix: 'Bearer ' },
    credentialUrl: 'https://open.kuaicha365.com/mcp/', credentialHint: '登录同花顺快查开放平台 MCP 页面获取 API Key。',
  },
  {
    id: 'bazhuayu', name: '八爪鱼', category: 'data', region: 'china', collection: 'services', transport: 'mcp',
    description: '查找采集模板、查看云任务状态与已采集数据。',
    example: '列出八爪鱼数据中心支持的平台，不创建或启动采集任务。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换八爪鱼账户中心 API Key；仅支持云端采集能力，运行任务可能消耗余额。',
    source: 'https://www.bazhuayu.com/docs/zh/mcp/guides/clients', endpoint: 'https://mcp.bazhuayu.com',
    auth: oauth, alternateAuth: { type: 'api-key', in: 'header', name: 'x-api-key' },
    credentialUrl: 'https://www.bazhuayu.com/docs/zh/mcp/guides/clients', credentialHint: '登录八爪鱼账户中心，在 MCP 配置指引中生成 x-api-key。',
  },
  {
    id: 'sorftime', name: 'Sorftime', category: 'data', region: 'china', collection: 'services', transport: 'mcp',
    description: '查询跨境电商市场、商品与关键词数据。',
    example: '查询我指定商品的市场趋势并注明站点、时间范围与数据来源。',
    requirements: '需要开通 Sorftime MCP 服务并获取 Account-SK；平台、站点及查询次数受所购服务与额度限制。',
    source: 'https://www.sorftime.com/zh-CN/mcp/Codex', endpoint: 'https://mcp.sorftime.com/',
    auth: bearer, credentialUrl: 'https://www.sorftime.com/zh-CN/mcp/Codex', credentialHint: '登录 Sorftime 开通 MCP 服务并复制 Account-SK。',
  },
  {
    id: 'xmind', name: 'Xmind', category: 'design', region: 'china', collection: 'services', transport: 'mcp',
    description: '读取与整理在线思维导图，辅助规划和知识归纳。',
    example: '列出 Xmind 最近打开的在线思维导图，读取我选择的导图并总结。',
    requirements: '需要 Xmind 国内版账号，通过浏览器授权；仅访问已授权团队的在线导图，编辑能力受账号套餐限制。',
    source: 'https://xmind.cn/user-guide/xmind-mcp', endpoint: 'https://app.xmind.cn/api/mcp', auth: oauth,
  },
  {
    id: 'listinggood', name: 'ListingGood', category: 'productivity', region: 'china', collection: 'services', transport: 'mcp',
    description: '分析亚马逊商品文案，辅助合规检查和内容优化。',
    example: '检查我提供的亚马逊商品文案，给出合规与可读性改进建议。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 ListingGood 国内站 API Key；国内站与海外站密钥不通用。',
    source: 'https://listinggood.cn/connect', endpoint: 'https://listinggood.cn/mcp',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://listinggood.cn/connect', credentialHint: '登录 ListingGood 国内站连接页复制 API Key。',
  },
  {
    id: 'pkulaw', name: '北大法宝', category: 'legal', region: 'china', collection: 'services', transport: 'mcp',
    description: '检索法律法规，追溯法律条文和原始出处。',
    example: '检索与劳动合同试用期相关的法律条文并注明出处。',
    requirements: '需要北大法宝 MCP access token 及相应资料权限；检索结果需核对现行有效性。',
    source: 'https://mcp.pkulaw.com/docs', endpoint: 'https://apim-gateway.pkulaw.com/mcp-law-search-service',
    auth: bearer, credentialUrl: 'https://mcp.pkulaw.com/docs', credentialHint: '登录北大法宝 MCP 平台获取法律法规检索 ACCESS_TOKEN。',
  },
  {
    id: 'jufa', name: '聚法案例', category: 'legal', region: 'china', collection: 'services', transport: 'mcp',
    description: '检索司法案例，辅助类案研究与裁判观点整理。',
    example: '检索建设工程合同纠纷案例，整理案号、法院及裁判观点并注明出处。',
    requirements: '需要聚法智能体数据平台 API Key（亦支持切换 OAuth 授权）；数据受套餐与调用额度限制。',
    source: 'https://www.jufaai.com/agent', endpoint: 'https://www.jufaai.com/mcp/case',
    auth: bearer, alternateAuth: oauth, credentialUrl: 'https://www.jufaai.com/agent', credentialHint: '登录聚法智能体数据平台，在案例研究专题页获取 API Key。',
  },
  {
    id: 'datayes', name: '通联数据', category: 'finance', region: 'china', collection: 'services', transport: 'mcp',
    description: '查询股票行情与金融市场数据，辅助研究。',
    example: '查询我指定股票的历史行情并整理数据来源。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换通联数据 MCP Token；数据范围受账号权限和额度限制。',
    source: 'https://mcp.datayes.com/#/manual', endpoint: 'https://dataapi-mcp-server.datayes.com/stock-mkt/mcp',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://mcp.datayes.com/#/manual', credentialHint: '登录通联数据 MCP 平台，在个人中心获取访问 Token。',
  },
  {
    id: 'tencent-search', name: '腾讯云智能搜索', category: 'search', region: 'china', collection: 'services', transport: 'mcp',
    description: '检索网络资料，为研究提供可追溯信息。',
    example: '搜索国内低空经济产业发展资料，并整理官方来源。',
    requirements: '需要开通腾讯云 WSA 服务并获取 API Key，调用按账号额度与计费规则执行。',
    source: 'https://developer.cloud.tencent.com/mcp/server/11764', endpoint: 'https://api.wsa.cloud.tencent.com/Mcp',
    auth: bearer, credentialUrl: 'https://console.cloud.tencent.com/wsa', credentialHint: '登录腾讯云 WSA 控制台开通联网搜索 API 并创建 API Key。',
  },
  {
    id: 'zhipu-search', name: '智谱联网搜索', category: 'search', region: 'china', collection: 'services', transport: 'mcp',
    description: '检索中文网页、新闻与实时信息，保留来源。',
    example: '搜索近期国内新能源汽车政策，并列出原始来源。',
    requirements: '需要 GLM Coding Plan 套餐 API Key；团队套餐密钥与平台通用密钥不通用。',
    source: 'https://docs.bigmodel.cn/cn/coding-plan/mcp/search-mcp-server', endpoint: 'https://open.bigmodel.cn/api/mcp/web_search_prime/mcp',
    auth: bearer, credentialUrl: 'https://bigmodel.cn/usercenter/proj-mgmt/apikeys', credentialHint: '智谱开放平台 → 个人中心 → API Keys（需 GLM Coding Plan 套餐密钥）。',
  },
  {
    id: 'qveris', name: 'QVeris', category: 'search', region: 'china', collection: 'services', transport: 'mcp',
    description: '发现和查阅可调用的数据工具，辅助信息研究。',
    example: '查找 QVeris 中适合企业资料检索的工具，并说明所需参数和费用条件，暂不执行。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 QVeris API Key；工具范围与调用费用由服务商决定。',
    source: 'https://qveris.cn/hosted-mcp', endpoint: 'https://mcp.qveris.cn/mcp',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://qveris.cn/hosted-mcp', credentialHint: '登录 QVeris Hosted MCP 控制台获取 API Key。',
  },
  {
    id: 'amap', name: '高德地图', category: 'maps', region: 'china', collection: 'services', transport: 'mcp',
    description: '搜索地点、规划路线，查询天气与出行信息。',
    example: '帮我规划从杭州东站到西湖的公共交通路线。',
    requirements: '需要高德开放平台 Web 服务 API Key；地图服务按账号权限和配额提供。',
    source: 'https://developer.amap.com/api/mcp-server/gettingstarted', endpoint: 'https://mcp.amap.com/mcp',
    auth: keyQuery('key'), credentialUrl: 'https://console.amap.com/dev/key/app', credentialHint: '高德开放平台 → 应用管理 → 创建应用并添加「Web 服务」类型 Key。',
  },
  {
    id: 'baidu-maps', name: '百度地图', category: 'maps', region: 'china', collection: 'services', transport: 'mcp',
    description: '地址解析、周边检索与路线规划。',
    example: '查询上海虹桥站附近的酒店和交通方式。',
    requirements: '需要百度地图开放平台服务器端 AK 及对应服务权限。',
    source: 'https://lbsyun.baidu.com/docs/ai?title=mcpserver%2Fquickstart', endpoint: 'https://mcp.map.baidu.com/mcp',
    auth: keyQuery('ak'), credentialUrl: 'https://lbsyun.baidu.com/apiconsole/key', credentialHint: '百度地图开放平台 → 控制台 → 创建「服务端」类型应用获取 AK。',
  },
  {
    id: 'tencent-maps', name: '腾讯地图', category: 'maps', region: 'china', collection: 'services', transport: 'mcp',
    description: '查询位置、距离和路线，辅助出行安排。',
    example: '比较广州南站到广州塔的公共交通与驾车路线。',
    requirements: '需要腾讯位置服务 Key，并开通 WebServiceAPI 权限与配额。',
    source: 'https://lbs.qq.com/service/MCPServer/MCPServerGuide/userGuide', endpoint: 'https://mcp.map.qq.com/mcp?format=0',
    auth: keyQuery('key'), credentialUrl: 'https://lbs.qq.com/dev/console/application/mine', credentialHint: '腾讯位置服务控制台 → 应用管理 → 创建 Key 并开启 WebServiceAPI。',
  },
  {
    id: 'variflight', name: '飞常准', category: 'maps', region: 'china', collection: 'services', transport: 'mcp',
    description: '查询航班动态、机场信息与航旅行程。',
    example: '查询我指定航班的计划时间与当前动态，并注明查询时间。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换飞常准 MCP Key；个人行程须有相应账号权限。',
    source: 'https://app.variflight.com/html/mcp/', endpoint: 'https://c-gw.variflight.com/chat_message/mcp/api',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://app.variflight.com/html/mcp/', credentialHint: '登录飞常准 MCP 开放平台生成 MCP Key。',
  },

  // ── 国际远程 MCP 连接器（24 项） ────────────────────────────────────
  {
    id: 'github', name: 'GitHub', category: 'development', region: 'global', collection: 'services', transport: 'mcp',
    description: '检索仓库代码、Issue 和 Pull Request。',
    example: '查看我的 GitHub 仓库中等待评审的 Pull Request。',
    requirements: '需要 GitHub Personal Access Token；按所需仓库与操作授予权限，组织策略仍然适用。',
    source: 'https://github.com/github/github-mcp-server/blob/main/docs/host-integration.md', endpoint: 'https://api.githubcopilot.com/mcp/',
    auth: bearer, credentialUrl: 'https://github.com/settings/personal-access-tokens/new',
    credentialHint: 'GitHub → Settings → Developer settings → Personal access tokens。', apiKeyPlaceholder: 'github_pat_... / ghp_...',
  },
  {
    id: 'notion', name: 'Notion', category: 'office', region: 'global', collection: 'services', transport: 'mcp',
    description: '搜索工作区资料，整理页面与项目知识。',
    example: '查找 Notion 中最近的项目周报并总结进展。',
    requirements: '需要 Notion 账号，浏览器授权后仅能访问该账号允许的工作区内容。',
    source: 'https://developers.notion.com/guides/mcp/get-started-with-mcp', endpoint: 'https://mcp.notion.com/mcp', auth: oauth,
  },
  {
    id: 'linear', name: 'Linear', category: 'productivity', region: 'global', collection: 'services', transport: 'mcp',
    description: '查询问题、项目与迭代，跟进团队任务。',
    example: '列出 Linear 中分配给我的未完成问题。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 Linear Personal API Key。',
    source: 'https://linear.app/docs/mcp', endpoint: 'https://mcp.linear.app/mcp',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://linear.app/settings/api',
    credentialHint: 'Linear → Settings → Security & access → Personal API keys。', apiKeyPlaceholder: 'lin_api_...',
  },
  {
    id: 'context7', name: 'Context7', category: 'development', region: 'global', collection: 'services', transport: 'mcp',
    description: '查阅软件库的最新文档与用法示例。',
    example: '查找 React useEffect 的官方文档和清理函数示例。',
    requirements: '默认支持官方匿名访问额度，也可切换浏览器 OAuth 登录获取更高配额。',
    source: 'https://github.com/upstash/context7/blob/master/server.json', endpoint: 'https://mcp.context7.com/mcp',
    auth: anonymous, alternateAuth: oauth,
  },
  {
    id: 'exa', name: 'Exa', category: 'search', region: 'global', collection: 'services', transport: 'mcp',
    description: '搜索网页与代码资料，发现相关信息。',
    example: '寻找关于分布式系统可观测性的技术文章。',
    requirements: '默认支持官方基础匿名访问额度，也可切换浏览器 OAuth 登录解锁更多额度。',
    source: 'https://exa.ai/docs/reference/exa-mcp', endpoint: 'https://mcp.exa.ai/mcp',
    auth: anonymous, alternateAuth: oauth,
  },
  {
    id: 'tavily', name: 'Tavily', category: 'search', region: 'global', collection: 'services', transport: 'mcp',
    description: '搜索网页、提取内容，支持资料研究。',
    example: '研究开源向量数据库的主要差异，并给出来源。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 Tavily API Key；调用按账号订阅与额度计费。',
    source: 'https://docs.tavily.com/documentation/mcp', endpoint: 'https://mcp.tavily.com/mcp/',
    auth: oauth, alternateAuth: keyQuery('tavilyApiKey'), credentialUrl: 'https://app.tavily.com/home',
    credentialHint: '登录 Tavily 控制台首页，在 API Keys 区域复制密钥。', apiKeyPlaceholder: 'tvly-...',
  },
  {
    id: 'firecrawl', name: 'Firecrawl', category: 'search', region: 'global', collection: 'services', transport: 'mcp',
    description: '搜索网页、提取页面并整理研究资料。',
    example: '搜索关于浏览器自动化的技术资料并保留来源。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 Firecrawl API Key；调用按账户额度计费。',
    source: 'https://github.com/firecrawl/firecrawl-mcp-server', endpoint: 'https://mcp.firecrawl.dev/v2/mcp',
    auth: { type: 'oauth', endpoint: 'https://mcp.firecrawl.dev/v2/mcp-oauth' }, alternateAuth: bearer,
    credentialUrl: 'https://www.firecrawl.dev/app/api-keys', credentialHint: 'Firecrawl 控制台 → API Keys 页面复制或新建密钥。', apiKeyPlaceholder: 'fc-...',
  },
  {
    id: 'sentry', name: 'Sentry', category: 'development', region: 'global', collection: 'services', transport: 'mcp',
    description: '查看异常、追踪问题与应用运行信息。',
    example: '总结 Sentry 中最近一天新出现的错误。',
    requirements: '需要 Sentry 账号及组织、项目权限，通过浏览器授权。',
    source: 'https://mcp.sentry.dev/', endpoint: 'https://mcp.sentry.dev/mcp', auth: oauth,
  },
  {
    id: 'supabase', name: 'Supabase', category: 'data', region: 'global', collection: 'services', transport: 'mcp',
    description: '查看项目、数据库结构和开发资料。',
    example: '查看 Supabase 项目的数据表结构，不修改数据。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 Supabase Access Token；数据库写操作仍需明确任务授权。',
    source: 'https://supabase.com/docs/guides/ai-tools/mcp', endpoint: 'https://mcp.supabase.com/mcp',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://supabase.com/dashboard/account/tokens',
    credentialHint: 'Supabase Dashboard → Account → Access Tokens → Generate new token。', apiKeyPlaceholder: 'sbp_...',
  },
  {
    id: 'neon', name: 'Neon', category: 'data', region: 'global', collection: 'services', transport: 'mcp',
    description: '查看数据库项目、分支与开发数据结构。',
    example: '查看 Neon 开发项目的数据库结构，不修改数据。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 Neon API Key；官方建议优先用于开发和测试数据库。',
    source: 'https://neon.com/docs/ai/neon-mcp-server', endpoint: 'https://mcp.neon.tech/mcp',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://console.neon.tech/app/settings#api-keys',
    credentialHint: 'Neon 控制台 → Account Settings → API Keys → Create new API key。', apiKeyPlaceholder: 'napi_...',
  },
  {
    id: 'cloudflare', name: 'Cloudflare', category: 'development', region: 'global', collection: 'services', transport: 'mcp',
    description: '查询和管理网站、网络及云开发资源。',
    example: '查看我的 Cloudflare 资源并汇总当前配置。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换受限 API Token；部署和配置变更需明确任务授权。',
    source: 'https://developers.cloudflare.com/agents/model-context-protocol/cloudflare/servers-for-cloudflare/', endpoint: 'https://mcp.cloudflare.com/mcp',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://dash.cloudflare.com/profile/api-tokens',
    credentialHint: 'Cloudflare 控制台 → My Profile → API Tokens → Create Token。', apiKeyPlaceholder: 'Cloudflare API Token',
  },
  {
    id: 'render', name: 'Render', category: 'development', region: 'global', collection: 'services', transport: 'mcp',
    description: '查看部署服务、数据库、运行日志与指标。',
    example: '查看 Render 服务最近的运行日志并总结异常。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 Render API Key；部署等写操作需明确任务授权。',
    source: 'https://render.com/docs/mcp-server', endpoint: 'https://mcp.render.com/mcp',
    auth: { type: 'oauth', clientId: 'claude' }, alternateAuth: bearer,
    credentialUrl: 'https://dashboard.render.com/u/settings#api-keys', credentialHint: 'Render 控制台 → Account Settings → API Keys → Create API Key。', apiKeyPlaceholder: 'rnd_...',
  },
  {
    id: 'postman', name: 'Postman', category: 'development', region: 'global', collection: 'services', transport: 'mcp',
    description: '查询 API 工作区、集合与开发资料。',
    example: '查找 Postman 工作区中与用户登录相关的 API。',
    requirements: '使用美国区域 Postman 账号浏览器授权；此条目采用精简工具集。',
    source: 'https://learning.postman.com/docs/reference/postman-api/postman-mcp-server/postman-mcp-remote-server', endpoint: 'https://mcp.postman.com/minimal', auth: oauth,
  },
  {
    id: 'huggingface', name: 'Hugging Face', category: 'data', region: 'global', collection: 'services', transport: 'mcp',
    description: '发现模型、数据集与机器学习研究资源。',
    example: '寻找适合中文文本分类的公开模型与数据集。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 Hugging Face Access Token（建议仅勾选 Read）。',
    source: 'https://github.com/huggingface/hf-mcp-server', endpoint: 'https://huggingface.co/mcp',
    auth: { type: 'oauth', endpoint: 'https://huggingface.co/mcp?login' }, alternateAuth: bearer,
    credentialUrl: 'https://huggingface.co/settings/tokens', credentialHint: 'Hugging Face → Settings → Access Tokens → Create new token。', apiKeyPlaceholder: 'hf_...',
  },
  {
    id: 'figma', name: 'Figma', category: 'design', region: 'global', collection: 'services', transport: 'mcp',
    description: '读取设计上下文，理解组件与界面结构。',
    example: '分析我提供的 Figma 设计链接中的组件结构。',
    requirements: '需要 Figma 账号授权；设计访问权限、席位和套餐决定可用工具及次数。',
    source: 'https://developers.figma.com/docs/figma-mcp-server/remote-server-installation/', endpoint: 'https://mcp.figma.com/mcp', auth: oauth,
  },
  {
    id: 'canva', name: 'Canva', category: 'design', region: 'global', collection: 'services', transport: 'mcp',
    description: '搜索和整理设计素材，协作处理设计内容。',
    example: '查找 Canva 中最近的品牌设计素材。',
    requirements: '每位用户使用自己的 Canva 账号授权；部分能力受订阅和团队权限限制。',
    source: 'https://www.canva.dev/docs/mcp/', endpoint: 'https://mcp.canva.com/mcp', auth: oauth,
  },
  {
    id: 'miro', name: 'Miro', category: 'design', region: 'global', collection: 'services', transport: 'mcp',
    description: '查阅协作白板，整理设计与讨论内容。',
    example: '总结我指定 Miro 白板中的主要想法和待办。',
    requirements: '需要 Miro 账号和白板访问权限，组织管理员可能需要启用 MCP。',
    source: 'https://developers.miro.com/docs/miro-mcp-server-frequently-asked-questions', endpoint: 'https://mcp.miro.com', auth: oauth,
  },
  {
    id: 'webflow', name: 'Webflow', category: 'design', region: 'global', collection: 'services', transport: 'mcp',
    description: '读取网站结构、CMS 内容与设计资料。',
    example: '查看我的 Webflow 网站中的 CMS 集合和字段。',
    requirements: '需要至少一个可访问站点的 Webflow 账号；浏览器授权自动安装 MCP Bridge App。',
    source: 'https://developers.webflow.com/mcp/reference/getting-started', endpoint: 'https://mcp.webflow.com/mcp', auth: oauth,
  },
  {
    id: 'stripe', name: 'Stripe', category: 'finance', region: 'global', collection: 'services', transport: 'mcp',
    description: '查询客户、账单和支付业务资料。',
    example: '查看 Stripe 中最近的账单概况，不创建支付或退款。',
    requirements: '默认通过浏览器 OAuth 授权，也支持切换 Stripe Restricted API Key；写操作需明确授权。',
    source: 'https://docs.stripe.com/mcp', endpoint: 'https://mcp.stripe.com',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://dashboard.stripe.com/apikeys',
    credentialHint: 'Stripe Dashboard → Developers → API keys，建议创建最小权限 Restricted Key。', apiKeyPlaceholder: 'rk_...',
  },
  {
    id: 'intercom', name: 'Intercom', category: 'office', region: 'global', collection: 'services', transport: 'mcp',
    description: '检索客户对话、联系人和帮助中心资料。',
    example: '查找最近客户反馈中的常见问题并汇总。',
    requirements: '目前仅支持美国托管工作区；默认通过浏览器 OAuth 授权，也支持访问令牌接入。',
    source: 'https://developers.intercom.com/docs/guides/mcp', endpoint: 'https://mcp.intercom.com/mcp',
    auth: oauth, alternateAuth: bearer, credentialUrl: 'https://app.intercom.com/a/apps/_/developer-hub',
    credentialHint: 'Intercom Developer Hub → 选择应用 → Configure → Authentication 获取 Access Token。',
  },
  {
    id: 'airtable', name: 'Airtable', category: 'data', region: 'global', collection: 'services', transport: 'mcp',
    description: '查询数据表、记录与团队协作资料。',
    example: '查看 Airtable 中最近更新的项目记录。',
    requirements: '通过浏览器授权目标工作区或数据表；企业管理员可能限制客户端访问。',
    source: 'https://support.airtable.com/articles/9897799762-using-the-airtable-mcp-server', endpoint: 'https://mcp.airtable.com/mcp', auth: oauth,
  },
  {
    id: 'atlassian', name: 'Atlassian', category: 'productivity', region: 'global', collection: 'services', transport: 'mcp',
    description: '检索 Jira、Confluence 与项目协作资料。',
    example: '汇总 Jira 中分配给我的问题并关联 Confluence 资料。',
    requirements: '需要 Atlassian Cloud 账号及产品权限，通过浏览器授权。',
    source: 'https://atlassian.github.io/atlassian-mcp-server/', endpoint: 'https://mcp.atlassian.com/v2/mcp', auth: oauth,
  },
  {
    id: 'clickup', name: 'ClickUp', category: 'productivity', region: 'global', collection: 'services', transport: 'mcp',
    description: '查找项目、任务和团队工作资料。',
    example: '列出 ClickUp 中分配给我的未完成任务。',
    requirements: '需要 ClickUp 账号及工作区权限，通过浏览器授权；服务仍为公开测试版。',
    source: 'https://developer.clickup.com/docs/connect-an-ai-assistant-to-clickups-mcp-server-1', endpoint: 'https://mcp.clickup.com/mcp', auth: oauth,
  },
  {
    id: 'todoist', name: 'Todoist', category: 'productivity', region: 'global', collection: 'services', transport: 'mcp',
    description: '查看待办、项目和个人任务安排。',
    example: '列出 Todoist 中今天到期和已经逾期的任务。',
    requirements: '需要 Todoist 账号，通过浏览器授权任务和项目访问权限。',
    source: 'https://developer.todoist.com/api/v1/', endpoint: 'https://ai.todoist.net/mcp', auth: oauth,
  },

  // ── 9 技能工具包 ────────────────────────────────────────────────────
  {
    id: 'hyperframes', name: 'HyperFrames', category: 'design', region: 'global', collection: 'tools', transport: 'skills',
    description: '用 HTML 和动画代码制作视频、字幕与产品演示。',
    example: '用 HyperFrames 为产品制作一段 20 秒的介绍视频。',
    requirements: '实际渲染需要 Node.js 22+、HyperFrames CLI 与 FFmpeg。',
  },
  {
    id: 'obsidian', name: 'Obsidian 工具包', category: 'productivity', region: 'global', collection: 'tools', transport: 'skills',
    description: '编辑 Markdown 笔记、Canvas 画布与 Bases 数据视图。',
    example: '把这些项目笔记整理为 Obsidian Canvas 关系图。',
    requirements: '本地文件编辑无需云端账号；CLI 操作需安装并运行 Obsidian。',
  },
  {
    id: 'drawio', name: 'draw.io 图表', category: 'design', region: 'global', collection: 'tools', transport: 'skills',
    description: '生成可编辑的架构图、流程图和关系图。',
    example: '把这段系统说明整理成可编辑的 draw.io 架构图。',
    requirements: '可直接编写 .drawio XML 文件；图片导出需 draw.io 桌面版 CLI。',
  },
  {
    id: 'frontend-design', name: '前端界面设计', category: 'design', region: 'global', collection: 'tools', transport: 'skills',
    description: '为网页和应用编写具有清晰视觉层次的前端界面。',
    example: '为我的知识管理应用设计并实现首页。',
    requirements: '预览与构建需要目标项目的前端依赖和运行环境。',
  },
  {
    id: 'canvas-design', name: '海报与视觉画布', category: 'design', region: 'global', collection: 'tools', transport: 'skills',
    description: '创作海报、静态视觉作品与 PDF 画布，附带字体。',
    example: '设计一张科技活动海报，并导出为 PDF。',
    requirements: '生成图像或 PDF 需要 Python 和相应绘图依赖。',
  },
  {
    id: 'algorithmic-art', name: '生成式艺术', category: 'design', region: 'global', collection: 'tools', transport: 'skills',
    description: '用 p5.js 创建可调参数的算法艺术与交互画面。',
    example: '制作一个可调整颜色与密度的流场艺术页面。',
    requirements: '预览需要浏览器及 p5.js 资源。',
  },
  {
    id: 'webapp-testing', name: '网页测试工具包', category: 'development', region: 'global', collection: 'tools', transport: 'skills',
    description: '使用 Playwright 检查本地网页、交互行为与截图。',
    example: '检查本地应用的登录表单校验和页面布局。',
    requirements: '实际运行需要 Python、Playwright 和浏览器。',
  },
  {
    id: 'mcp-builder', name: 'MCP 开发工具包', category: 'development', region: 'global', collection: 'tools', transport: 'skills',
    description: '构建与评估 MCP 服务，提供 TypeScript 和 Python 参考。',
    example: '为我们的内部知识库设计一个 MCP 服务。',
    requirements: '开发需 Node.js 或 Python 及 MCP SDK。',
  },
  {
    id: 'remotion', name: 'Remotion', category: 'design', region: 'global', collection: 'tools', transport: 'skills',
    description: '用 React 制作程序化视频，涵盖动画、音频、字幕和渲染。',
    example: '用 Remotion 制作一段带字幕和配乐的 20 秒产品介绍视频。',
    requirements: '创建和渲染视频需要目标项目依赖、Node.js 与浏览器。',
  },
]

export const CONNECTOR_CATEGORY_LABELS: Record<ConnectorCategory, string> = {
  office: '办公协作',
  productivity: '效率工具',
  development: '开发运维',
  data: '数据与库',
  search: '搜索研究',
  design: '设计创意',
  maps: '地图出行',
  legal: '法律合规',
  finance: '金融支付',
}
