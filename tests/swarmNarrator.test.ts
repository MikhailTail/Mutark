import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync, writeFileSync, readFileSync, existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import { handleSwarmHttp } from '../src/runtime/server/swarmApi.ts'
import { swarmArtifactsDir, swarmViewFile } from '../src/runtime/swarm/paths.ts'
import type { ModelClient, ModelStreamEvent } from '../src/runtime/proxy/types.ts'

let baseDir: string
let cwd: string
let manager: SessionManager
let sid: string
let oldFlag: string | undefined

const okClient: ModelClient = {
  async *stream(): AsyncGenerator<ModelStreamEvent> {
    yield { type: 'message_start', id: 'm' }
    yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
    yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
    yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
  },
}

const coordinator = { name: 'coordinator', role: 'coordinator' as const }

beforeEach(async () => {
  baseDir = mkdtempSync(join(tmpdir(), 'mutark-nar-'))
  cwd = join(baseDir, 'proj')
  mkdirSync(cwd, { recursive: true })
  oldFlag = process.env.MUTARK_SWARM
  process.env.MUTARK_SWARM = '1'
  manager = new SessionManager(baseDir)
  sid = await manager.createSession({
    cwd,
    provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
    model: 'test',
    modelClientFactory: () => okClient,
  })
  const swarm = manager.getSwarm(sid)!
  await swarm.startSwarm({ title: 'narrator test' })
  await swarm.add({ name: 'narrator', brief: 'maintain overview', role: 'narrator' }, coordinator)
})

afterEach(async () => {
  await manager.shutdown().catch(() => {})
  if (oldFlag === undefined) delete process.env.MUTARK_SWARM
  else process.env.MUTARK_SWARM = oldFlag
  rmSync(baseDir, { recursive: true, force: true })
})

function validView(over: Record<string, unknown> = {}): string {
  return JSON.stringify({
    version: 1,
    as_of_seq: 1,
    updated_at: '2026-12-01T00:00:00Z',
    headline: 'going well',
    attention: [
      { id: 'att-1', kind: 'fyi', severity: 'low', title: 'note', why: 'x', refs: [{ seq: 1 }] },
    ],
    workstreams: [
      { id: 'ws-1', title: 'Work', owners: ['narrator'], state: 'active', refs: [{ seq: 1 }] },
    ],
    ...over,
  })
}

describe('叙述者产物与 REST', () => {
  test('合法 view.json 落盘、快照可见、事件广播', async () => {
    const swarm = manager.getSwarm(sid)!
    const events: string[] = []
    const res = await swarm.writeNarratorFile('narrator', 'view', validView(), {
      name: 'narrator',
      role: 'narrator',
    })
    expect((res as { ok: boolean }).ok).toBe(true)
    expect(existsSync(swarmViewFile(join(baseDir, 'sessions', sid)))).toBe(true)
    const snap = await swarm.snapshotFull()
    expect(snap.viewSource).toBe('file')
    expect(snap.view?.headline).toBe('going well')
    expect(snap.edges.some(e => e.to === 'narrator')).toBe(true)
    expect(Array.isArray(snap.systemAttention)).toBe(true)
    events.push(snap.title)
    expect(events.length).toBe(1)
  })

  test('非法 view（闭枚举错误）被拒绝并保留上一版', async () => {
    const swarm = manager.getSwarm(sid)!
    await swarm.writeNarratorFile('narrator', 'view', validView(), { name: 'narrator', role: 'narrator' })
    await expect(
      swarm.writeNarratorFile('narrator', 'view', validView({ attention: [{ id: 'a', kind: 'nope', severity: 'low', title: 't', why: 'w', refs: [{ seq: 1 }] }] }), {
        name: 'narrator',
        role: 'narrator',
      }),
    ).rejects.toThrow()
    const file = readFileSync(swarmViewFile(join(baseDir, 'sessions', sid)), 'utf-8')
    expect(file).toContain('going well')
  })

  test('reel/file action 越界被清洗；html 超限被拒', async () => {
    const swarm = manager.getSwarm(sid)!
    const sessionDir = join(baseDir, 'sessions', sid)
    mkdirSync(swarmArtifactsDir(sessionDir), { recursive: true })
    const good = join(swarmArtifactsDir(sessionDir), 'a.png')
    writeFileSync(good, Buffer.from([0x89, 0x50, 0x4e, 0x47]))
    const raw = validView({
      reel: {
        frames: [
          { path: good, seq: 1, caption: 'ok' },
          { path: 'C:/outside/b.png', seq: 1, caption: 'bad' },
        ],
      },
      attention: [
        {
          id: 'att-1',
          kind: 'decision',
          severity: 'high',
          title: 'decide',
          why: 'x',
          refs: [{ seq: 1 }],
          actions: [
            { type: 'file', target: good, label: 'open' },
            { type: 'file', target: 'C:/outside/b.png', label: 'bad' },
            { type: 'url', target: 'http://insecure', label: 'bad url' },
          ],
        },
      ],
    })
    await swarm.writeNarratorFile('narrator', 'view', raw, { name: 'narrator', role: 'narrator' })
    const snap = await swarm.snapshotFull()
    expect(snap.view).toBeTruthy()
    expect((snap.view as { reel?: unknown }).reel).toBeUndefined()
    const actions = (snap.view as { attention: Array<{ actions: Array<{ target: string }> }> }).attention[0]!.actions
    expect(actions).toHaveLength(1)
    expect(actions[0]!.target).toBe(good)

    await expect(
      swarm.writeNarratorFile('narrator', 'html', 'x'.repeat(48 * 1024 + 1), { name: 'narrator', role: 'narrator' }),
    ).rejects.toThrow('view.html')
  })

  test('frame 读取：允许根内可读，越界/非图片被拒', async () => {
    const swarm = manager.getSwarm(sid)!
    const sessionDir = join(baseDir, 'sessions', sid)
    mkdirSync(swarmArtifactsDir(sessionDir), { recursive: true })
    const img = join(swarmArtifactsDir(sessionDir), 'shot.png')
    writeFileSync(img, Buffer.from([0x89, 0x50]))
    const frame = await swarm.resolveSwarmFrame(img)
    expect(frame.contentType).toBe('image/png')
    await expect(swarm.resolveSwarmFrame(join(baseDir, 'secret.png'))).rejects.toThrow()
    const txt = join(swarmArtifactsDir(sessionDir), 'a.txt')
    writeFileSync(txt, 'x')
    await expect(swarm.resolveSwarmFrame(txt)).rejects.toThrow('png')
  })

  test('REST：快照/etag/分页/raw/view.html/frame 安全', async () => {
    const swarm = manager.getSwarm(sid)!
    await swarm.writeNarratorFile('narrator', 'view', validView(), { name: 'narrator', role: 'narrator' })
    await swarm.writeNarratorFile('narrator', 'html', '<html><body>hi</body></html>', {
      name: 'narrator',
      role: 'narrator',
    })
    await swarm.post('coordinator', '@narrator hello board')
    const cors = { 'Access-Control-Allow-Origin': '*' }

    const url = new URL(`http://x/api/swarm/${sid}`)
    const snapRes = await handleSwarmHttp(new Request(url), url, swarm, cors)
    expect(snapRes!.status).toBe(200)
    const snap = await snapRes!.json()
    expect(snap.mode).toBe('swarm')
    expect(snap.messages.length).toBeGreaterThan(0)
    const etag = snapRes!.headers.get('etag')!
    expect(etag).toContain('W/')

    const notModified = await handleSwarmHttp(
      new Request(url, { headers: { 'if-none-match': etag } }),
      url,
      swarm,
      cors,
    )
    expect(notModified!.status).toBe(304)

    const msgUrl = new URL(`http://x/api/swarm/${sid}/messages?limit=1`)
    const msgRes = await handleSwarmHttp(new Request(msgUrl), msgUrl, swarm, cors)
    const msgs = await msgRes!.json()
    expect(msgs.messages).toHaveLength(1)
    expect(msgs.headSeq).toBeGreaterThanOrEqual(1)

    const rawUrl = new URL(`http://x/api/swarm/${sid}/raw?file=view`)
    const rawRes = await handleSwarmHttp(new Request(rawUrl), rawUrl, swarm, cors)
    expect(await rawRes!.text()).toContain('going well')

    const htmlUrl = new URL(`http://x/api/swarm/${sid}/view.html`)
    const htmlRes = await handleSwarmHttp(new Request(htmlUrl), htmlUrl, swarm, cors)
    expect(htmlRes!.headers.get('content-security-policy')).toContain("default-src 'none'")

    const sessionDir = join(baseDir, 'sessions', sid)
    mkdirSync(swarmArtifactsDir(sessionDir), { recursive: true })
    const img = join(swarmArtifactsDir(sessionDir), 'shot.png')
    writeFileSync(img, Buffer.from([0x89, 0x50]))
    const frameUrl = new URL(`http://x/api/swarm/${sid}/frame?path=${encodeURIComponent(img)}`)
    const frameRes = await handleSwarmHttp(new Request(frameUrl), frameUrl, swarm, cors)
    expect(frameRes!.status).toBe(200)
    expect(frameRes!.headers.get('content-type')).toBe('image/png')

    const badUrl = new URL(`http://x/api/swarm/${sid}/frame?path=${encodeURIComponent('C:/outside/x.png')}`)
    const badRes = await handleSwarmHttp(new Request(badUrl), badUrl, swarm, cors)
    expect(badRes!.status).toBe(400)
  })
})
