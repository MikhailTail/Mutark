import { describe, test, expect } from 'bun:test'
import { extractAppOrigin, isTrustedAppUrl, MUTARK_APP_ORIGIN } from '../electron/origin'

describe('Electron mutark://app 自定义协议 Origin 校验', () => {
  test('extractAppOrigin 正确解析 mutark://app/... 而不返回 Node WHATWG URL 的 "null"', () => {
    expect(extractAppOrigin('mutark://app/index.html')).toBe(MUTARK_APP_ORIGIN)
    expect(extractAppOrigin('mutark://app/')).toBe(MUTARK_APP_ORIGIN)
    expect(extractAppOrigin('mutark://APP/assets/index.js')).toBe(MUTARK_APP_ORIGIN)
    expect(extractAppOrigin('http://127.0.0.1:5173/index.html')).toBe('http://127.0.0.1:5173')
  })

  test('isTrustedAppUrl 放行受信任应用源并拒绝非法 host、file://、about:blank 与外部站点', () => {
    expect(isTrustedAppUrl('mutark://app/index.html', MUTARK_APP_ORIGIN)).toBe(true)
    expect(isTrustedAppUrl('mutark://evil/index.html', MUTARK_APP_ORIGIN)).toBe(false)
    expect(isTrustedAppUrl('file:///C:/Users/a/index.html', MUTARK_APP_ORIGIN)).toBe(false)
    expect(isTrustedAppUrl('about:blank', MUTARK_APP_ORIGIN)).toBe(false)
    expect(isTrustedAppUrl('https://evil.example.com/', MUTARK_APP_ORIGIN)).toBe(false)
    expect(isTrustedAppUrl('http://localhost:5173/chat', 'http://localhost:5173')).toBe(true)
    expect(isTrustedAppUrl('http://localhost:5173/chat', MUTARK_APP_ORIGIN)).toBe(false)
  })
})
