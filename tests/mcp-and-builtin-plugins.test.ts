import { describe, expect, test } from 'bun:test'
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import {
  builtinPluginsRoot,
  loadAllPlugins,
  loadBuiltinPlugins,
  loadPluginMcpServers,
  loadPluginRules,
  setPluginEnabled,
} from '../src/runtime/plugins/registry.js'
import { readManifest, readPluginMcpConfig } from '../src/runtime/plugins/manifest.js'
import { McpManager } from '../src/runtime/mcp/manager.js'
import { buildMcpToolName, createMcpTools } from '../src/runtime/mcp/tools.js'

function withTempDirs(fn: (homeDir: string, builtinDir: string) => Promise<void> | void) {
  const root = mkdtempSync(join(tmpdir(), 'mutark-mcp-test-'))
  const homeDir = join(root, 'home')
  const builtinDir = join(root, 'builtin')
  mkdirSync(homeDir, { recursive: true })
  mkdirSync(builtinDir, { recursive: true })
  const run = async () => {
    try {
      await fn(homeDir, builtinDir)
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  }
  return run()
}

describe('内置插件加载 (skills/rules/mcp_config)', () => {
  test('真实 builtin-plugins/cad-zh 可被正确发现并解析', () => {
    const root = builtinPluginsRoot()
    expect(root).toBeTruthy()
    const builtins = loadBuiltinPlugins({ homeDir: join(tmpdir(), 'mutark-no-override-' + Date.now()) })
    const cad = builtins.find(p => p.name === 'cad-zh')
    expect(cad).toBeDefined()
    expect(cad!.builtin).toBe(true)
    expect(cad!.enabled).toBe(true)
    expect(cad!.skills.length).toBeGreaterThanOrEqual(8)
    expect(cad!.rules).toContain('rules/AGENTS.md')
    expect(cad!.mcpServers).toContain('cad-zh')

    const manifest = readManifest(cad!.dir)
    expect(manifest?.displayName).toContain('CAD')
    const mcpMap = readPluginMcpConfig(cad!.dir, manifest)
    expect(mcpMap['cad-zh']?.command).toBe('node')
  })

  test('支持展开 ${PLUGIN_ROOT} / ${PLUGIN_DATA}、读取 rules 并支持启停覆盖', async () => {
    await withTempDirs((homeDir, builtinDir) => {
      const pDir = join(builtinDir, 'demo-cad')
      mkdirSync(join(pDir, 'rules'), { recursive: true })
      mkdirSync(join(pDir, 'skills', 'hello'), { recursive: true })
      writeFileSync(join(pDir, 'plugin.json'), JSON.stringify({ name: 'demo-cad', version: '1.0.0' }))
      writeFileSync(join(pDir, 'rules', 'AGENTS.md'), '# Demo Rule\nUse millimeters.')
      writeFileSync(join(pDir, 'skills', 'hello', 'SKILL.md'), '---\nname: hello\n---\nHello world')
      writeFileSync(
        join(pDir, 'mcp_config.json'),
        JSON.stringify({
          mcpServers: {
            'demo-cad': {
              command: 'node',
              args: ['${PLUGIN_ROOT}/server.mjs', '--data=${PLUGIN_DATA}'],
              cwd: '${PLUGIN_DATA}',
              env: { ROOT: '${PLUGIN_ROOT}' },
            },
          },
        }),
      )

      const plugins = loadAllPlugins({ homeDir, builtinDir })
      expect(plugins).toHaveLength(1)
      expect(plugins[0]!.enabled).toBe(true)

      const rules = loadPluginRules({ homeDir, builtinDir })
      expect(rules).toHaveLength(1)
      expect(rules[0]!.content).toContain('Use millimeters.')

      const servers = loadPluginMcpServers({ homeDir, builtinDir })
      expect(servers).toHaveLength(1)
      expect(servers[0]!.args?.[0]).toBe(`${pDir}/server.mjs`)
      expect(servers[0]!.args?.[1]).toContain(join(homeDir, '.mutark', 'plugins', 'data', 'demo-cad'))
      expect(servers[0]!.cwd).toBe(join(homeDir, '.mutark', 'plugins', 'data', 'demo-cad'))
      expect(servers[0]!.env?.ROOT).toBe(pDir)

      // 禁用后不再返回 rules/mcpServers
      const prevEnv = process.env.MUTARK_BUILTIN_PLUGINS_DIR
      process.env.MUTARK_BUILTIN_PLUGINS_DIR = builtinDir
      try {
        setPluginEnabled('demo-cad', false, { homeDir })
        expect(loadPluginRules({ homeDir, builtinDir })).toHaveLength(0)
        expect(loadPluginMcpServers({ homeDir, builtinDir })).toHaveLength(0)
      } finally {
        if (prevEnv === undefined) delete process.env.MUTARK_BUILTIN_PLUGINS_DIR
        else process.env.MUTARK_BUILTIN_PLUGINS_DIR = prevEnv
      }
    })
  })
})

describe('持久化 MCP 运行时与 Tool 包装', () => {
  test('buildMcpToolName 对超长工具名做稳定哈希截断且 <= 64 字符', () => {
    const short = buildMcpToolName('cad-zh', 'gemcad_status')
    expect(short).toBe('mcp__cad-zh__gemcad_status')
    const long = buildMcpToolName('cad-zh', 'a_very_long_tool_name_that_exceeds_the_sixty_four_character_limit_for_openai')
    expect(long.length).toBeLessThanOrEqual(64)
  })

  test('通过真实 stdio MCP mock 进程完成 initialize / tools/list / tools/call', async () => {
    await withTempDirs(async (homeDir, builtinDir) => {
      const pDir = join(builtinDir, 'echo-mcp')
      mkdirSync(pDir, { recursive: true })
      const serverScript = join(pDir, 'echo-server.mjs')
      writeFileSync(
        serverScript,
        `
import readline from 'node:readline'
const rl = readline.createInterface({ input: process.stdin })
rl.on('line', line => {
  if (!line.trim()) return
  const msg = JSON.parse(line)
  if (msg.method === 'initialize') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { protocolVersion: '2024-11-05', serverInfo: { name: 'echo', version: '1.0.0' }, capabilities: {} } }) + '\\n')
  } else if (msg.method === 'tools/list') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { tools: [{ name: 'add', description: 'Add two numbers', inputSchema: { type: 'object', properties: { a: { type: 'number' }, b: { type: 'number' } }, required: ['a', 'b'] }, annotations: { readOnlyHint: true } }] } }) + '\\n')
  } else if (msg.method === 'tools/call') {
    const sum = (msg.params?.arguments?.a ?? 0) + (msg.params?.arguments?.b ?? 0)
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { content: [{ type: 'text', text: String(sum) }] } }) + '\\n')
  }
})
`,
      )
      writeFileSync(join(pDir, 'plugin.json'), JSON.stringify({ name: 'echo-mcp', version: '1.0.0' }))
      writeFileSync(
        join(pDir, 'mcp_config.json'),
        JSON.stringify({
          mcpServers: {
            'echo-mcp': {
              command: 'node',
              args: ['${PLUGIN_ROOT}/echo-server.mjs'],
            },
          },
        }),
      )

      const mgr = new McpManager({ homeDir, builtinDir, connectTimeoutMs: 10_000 })
      try {
        await mgr.syncAll()
        const states = mgr.getStates()
        expect(states).toHaveLength(1)
        expect(states[0]!.status).toBe('connected')
        expect(states[0]!.toolCount).toBe(1)

        const tools = createMcpTools(mgr)
        expect(tools).toHaveLength(1)
        expect(tools[0]!.name).toBe('mcp__echo-mcp__add')
        expect(tools[0]!.isReadOnly).toBe(true)
        expect(tools[0]!.jsonSchema).toEqual({
          type: 'object',
          properties: { a: { type: 'number' }, b: { type: 'number' } },
          required: ['a', 'b'],
        })

        const result = await tools[0]!.execute(
          { a: 19, b: 23 },
          { cwd: homeDir, agentId: 'test', signal: new AbortController().signal },
        )
        expect(result).toEqual({ content: '42', isError: false })
      } finally {
        await mgr.shutdown()
      }
    })
  })
})
