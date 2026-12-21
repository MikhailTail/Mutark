import { describe, test, expect } from 'bun:test'
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { encryptSecret, decryptSecret } from '../src/runtime/persist/secret.ts'

describe('secret 加密', () => {
  test('加解密往返', () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-secret-'))
    const plain = 'sk-abc123-very-secret'
    const enc = encryptSecret(plain, dir)
    expect(enc).not.toBe(plain)
    expect(enc.startsWith('enc:v1:')).toBe(true)
    expect(decryptSecret(enc, dir)).toBe(plain)
  })

  test('空值原样返回', () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-secret-'))
    expect(encryptSecret('', dir)).toBe('')
    expect(decryptSecret('', dir)).toBe('')
  })

  test('非密文原样返回（兼容旧明文）', () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-secret-'))
    expect(decryptSecret('plain-old-key', dir)).toBe('plain-old-key')
  })

  test('损坏的密文抛错（不再把密文当明文回退）', () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-secret-'))
    expect(() => decryptSecret('enc:v1:not:valid:data', dir)).toThrow()
  })

  test('重复加密幂等（已加密不再二次加密）', () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-secret-'))
    const enc = encryptSecret('key', dir)
    expect(encryptSecret(enc, dir)).toBe(enc)
  })
})
