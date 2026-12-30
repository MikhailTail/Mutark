interface Env {
  ASSETS: {
    fetch: (input: Request | URL | string, init?: RequestInit) => Promise<Response>
  }
}

const DOCS_PREFIX = '/mutark/docs'

function hasStaticExtension(pathname: string): boolean {
  const lastSegment = pathname.split('/').pop() || ''
  const dotIdx = lastSegment.lastIndexOf('.')
  if (dotIdx <= 0) return false
  const ext = lastSegment.slice(dotIdx + 1).toLowerCase()
  return ext !== 'html'
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url)

    // PRG: convert any POST (e.g. from upstream challenge callbacks) to clean 303 GET
    // so browser refresh never shows "Confirm Form Resubmission"
    if (request.method === 'POST') {
      const target = url.pathname === DOCS_PREFIX ? `${url.origin}${DOCS_PREFIX}/${url.search}` : request.url
      return Response.redirect(target, 303)
    }

    // Canonical trailing slash for docs root
    if (url.pathname === DOCS_PREFIX) {
      return Response.redirect(`${url.origin}${DOCS_PREFIX}/${url.search}`, 301)
    }

    if (!url.pathname.startsWith(`${DOCS_PREFIX}/`)) {
      return new Response('Not Found', { status: 404 })
    }

    // Try exact static asset first (for direct worker invocations)
    const assetRes = await env.ASSETS.fetch(request)
    if (assetRes.status !== 404) {
      return assetRes
    }

    // Missing JS/CSS/image/font assets should return real 404 instead of HTML
    if (hasStaticExtension(url.pathname)) {
      return new Response('Asset Not Found', { status: 404 })
    }

    // SPA deep-link fallback to /mutark/docs/index.html
    const indexUrl = new URL(`${DOCS_PREFIX}/index.html`, url.origin)
    const indexRes = await env.ASSETS.fetch(new Request(indexUrl.toString(), { method: 'GET' }))
    const headers = new Headers(indexRes.headers)
    headers.set('content-type', 'text/html; charset=utf-8')
    headers.set('cache-control', 'public, max-age=60')
    return new Response(indexRes.body, {
      status: indexRes.status,
      headers,
    })
  },
}
