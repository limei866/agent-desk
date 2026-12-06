/**
 * Agent Desk bridge (Host entry).
 *
 * Owns the loopback HTTP surface and the discovery file; the implementation
 * lives in `bridge.js` and is loaded through a generation query so a running
 * Desktop can pick up bridge fixes without restarting the whole app.
 *
 * The bridge never changes how Desktop runs: it calls the same Host services
 * the Web/Desktop client calls, so sessions, tools, permissions, and approvals
 * stay native.
 */

import { randomBytes, timingSafeEqual } from 'node:crypto'
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'

export const name = 'agent-desk-bridge'
export const inject = ['webServer', 'sessionController']

const PROTOCOL = 1
const PLUGIN_VERSION = '0.1.0'
const PREFIX = '/agent-desk'
const MAX_BODY = 2 * 1024 * 1024

/** Default discovery file shared with the Agent Desk Python app. */
function defaultStatePath() {
  const base = process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local')
  return join(base, 'AgentDesk', 'bridge.json')
}

/** Read a token from an existing discovery file so a scripted restart can keep clients connected. */
function readToken(statePath) {
  try {
    const value = JSON.parse(readFileSync(statePath, 'utf8'))
    if (typeof value?.token === 'string' && value.token.length >= 16) return value.token
  } catch {}
  return null
}

/** Compare two secrets without leaking length through an early return. */
function tokenMatches(expected, supplied) {
  if (typeof supplied !== 'string' || supplied.length !== expected.length) return false
  return timingSafeEqual(Buffer.from(expected), Buffer.from(supplied))
}

/** One JSON response with a stable envelope. */
function sendJson(res, status, value) {
  const body = JSON.stringify(value)
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'Content-Length': Buffer.byteLength(body),
  })
  res.end(body)
}

/** Failure envelope with an HTTP status the Python side can branch on. */
function sendError(res, status, code, message) {
  sendJson(res, status, { ok: false, error: { code, message: String(message ?? '') } })
}

/** Read a bounded JSON body. */
async function readJson(req) {
  let size = 0
  const chunks = []
  for await (const chunk of req) {
    size += chunk.length
    if (size > MAX_BODY) throw Object.assign(new Error('request body is too large'), { code: 'body-too-large' })
    chunks.push(chunk)
  }
  if (size === 0) return {}
  const text = Buffer.concat(chunks).toString('utf8')
  try {
    const value = JSON.parse(text)
    return value && typeof value === 'object' ? value : {}
  } catch {
    throw Object.assign(new Error('request body is not JSON'), { code: 'bad-json' })
  }
}

/** Activate the bridge routes. */
export function apply(ctx, config = {}) {
  const statePath = typeof config.statePath === 'string' && config.statePath ? config.statePath : defaultStatePath()
  const token = readToken(statePath) || randomBytes(24).toString('hex')
  const shared = {
    token,
    statePath,
    url: null,
    pid: process.pid,
    startedAt: new Date().toISOString(),
    watched: new Set(),
  }
  let core = null
  let coreError = null
  let generation = 0
  let ready = null

  /** Publish the discovery file; url is filled by the first request when the port is still unknown. */
  function writeDiscovery(url) {
    if (url) shared.url = url
    try {
      mkdirSync(dirname(statePath), { recursive: true })
      writeFileSync(statePath, JSON.stringify({
        protocol: PROTOCOL,
        plugin: 'agent-desk-bridge',
        version: PLUGIN_VERSION,
        pid: shared.pid,
        startedAt: shared.startedAt,
        url: shared.url,
        token: shared.token,
      }, null, 2), { encoding: 'utf8', mode: 0o600 })
    } catch (error) {
      ctx.logger?.warn?.(`agent-desk-bridge: cannot write ${statePath}: ${String(error)}`)
    }
  }

  /** Load or reload the implementation from disk. */
  async function load() {
    try {
      const module = await import(new URL(`./bridge.js?generation=${++generation}`, import.meta.url))
      const next = module.create({ ctx, config, shared, writeDiscovery, logger: ctx.logger })
      const previous = core
      core = next
      coreError = null
      if (previous) {
        try { await previous.dispose?.() } catch (error) {
          ctx.logger?.warn?.(`agent-desk-bridge: previous generation did not close cleanly: ${String(error)}`)
        }
      }
      return core
    } catch (error) {
      coreError = error
      ctx.logger?.error?.(`agent-desk-bridge: cannot load bridge.js: ${String(error)}`)
      throw error
    }
  }

  /**
   * Authenticate and delegate one request to the current generation.
   * @param req - incoming request.
   * @param res - response being written.
   * @param action - (core, url) => Promise<void> | void
   */
  async function guard(req, res, action) {
    try {
      const supplied = req.headers['x-agent-desk-token']
        || (typeof req.headers.authorization === 'string' && req.headers.authorization.startsWith('Bearer ')
          ? req.headers.authorization.slice(7).trim()
          : undefined)
      if (!tokenMatches(shared.token, supplied)) {
        res.setHeader('WWW-Authenticate', 'Bearer')
        sendError(res, 401, 'unauthorized', 'missing or invalid Agent Desk bridge token')
        return
      }
      const url = new URL(req.url || '/', `http://${req.headers.host || '127.0.0.1'}`)
      if (!shared.url) writeDiscovery(url.origin)
      if (!core) await (ready ?? load())
      if (!core) throw coreError ?? new Error('bridge implementation is not loaded')
      await action(core, url)
    } catch (error) {
      if (res.headersSent) {
        try { res.end() } catch {}
        return
      }
      const bad = error?.code === 'bad-json' || error?.code === 'body-too-large'
        || error?.code === 'gateway/bad-request'
      const status = Number.isInteger(error?.status) ? error.status : bad ? 400 : 500
      sendError(res, status, error?.code ?? (bad ? 'bad-request' : 'internal'), error?.message ?? error)
    }
  }

  /** Route table: exact paths, method switch inside each handler. */
  const routes = {
    '/agent-desk/health': (req, res) => guard(req, res, (bridge) => sendJson(res, 200, bridge.health())),
    '/agent-desk/sessions': (req, res) => guard(req, res, async (bridge) => {
      if (req.method === 'GET') return sendJson(res, 200, await bridge.listSessions())
      if (req.method === 'POST') {
        const body = await readJson(req)
        return sendJson(res, 200, await bridge.createSession(body))
      }
      sendError(res, 405, 'method-not-allowed', 'GET or POST required')
    }),
    '/agent-desk/prompt': (req, res) => guard(req, res, async (bridge) => {
      if (req.method !== 'POST') return sendError(res, 405, 'method-not-allowed', 'POST required')
      sendJson(res, 200, await bridge.prompt(await readJson(req)))
    }),
    '/agent-desk/cancel': (req, res) => guard(req, res, async (bridge) => {
      if (req.method !== 'POST') return sendError(res, 405, 'method-not-allowed', 'POST required')
      sendJson(res, 200, await bridge.cancel(await readJson(req)))
    }),
    '/agent-desk/history': (req, res) => guard(req, res, async (bridge) => {
      if (req.method !== 'GET') return sendError(res, 405, 'method-not-allowed', 'GET required')
      const url = new URL(req.url || '/', `http://${req.headers.host || '127.0.0.1'}`)
      sendJson(res, 200, await bridge.history(url.searchParams))
    }),
    '/agent-desk/events': (req, res) => guard(req, res, (bridge, url) => bridge.openEvents(req, res, url.searchParams)),
    '/agent-desk/permissions': (req, res) => guard(req, res, async (bridge) => {
      const url = new URL(req.url || '/', `http://${req.headers.host || '127.0.0.1'}`)
      if (req.method === 'GET') return sendJson(res, 200, await bridge.getPermissions(url.searchParams))
      if (req.method === 'POST') return sendJson(res, 200, await bridge.setPermissions(await readJson(req)))
      sendError(res, 405, 'method-not-allowed', 'GET or POST required')
    }),
    '/agent-desk/models': (req, res) => guard(req, res, async (bridge) => {
      if (req.method !== 'GET') return sendError(res, 405, 'method-not-allowed', 'GET required')
      sendJson(res, 200, await bridge.models())
    }),
    '/agent-desk/model': (req, res) => guard(req, res, async (bridge) => {
      if (req.method !== 'POST') return sendError(res, 405, 'method-not-allowed', 'POST required')
      sendJson(res, 200, await bridge.selectModel(await readJson(req)))
    }),
    '/agent-desk/approvals': (req, res) => guard(req, res, async (bridge) => {
      if (req.method !== 'GET') return sendError(res, 405, 'method-not-allowed', 'GET required')
      const url = new URL(req.url || '/', `http://${req.headers.host || '127.0.0.1'}`)
      sendJson(res, 200, bridge.pendingApprovals(url.searchParams.get('sessionId') || undefined))
    }),
    '/agent-desk/approval': (req, res) => guard(req, res, async (bridge) => {
      if (req.method !== 'POST') return sendError(res, 405, 'method-not-allowed', 'POST required')
      sendJson(res, 200, bridge.resolveApproval(await readJson(req)))
    }),
    '/agent-desk/watch': (req, res) => guard(req, res, async (bridge) => {
      if (req.method !== 'POST') return sendError(res, 405, 'method-not-allowed', 'POST required')
      sendJson(res, 200, bridge.watch(await readJson(req)))
    }),
    '/agent-desk/reload': (req, res) => guard(req, res, async () => {
      if (req.method !== 'POST') return sendError(res, 405, 'method-not-allowed', 'POST required')
      if (config.allowReload === false) return sendError(res, 403, 'reload-disabled', 'reload is disabled by configuration')
      await load()
      sendJson(res, 200, { ok: true, generation, plugin: PLUGIN_VERSION })
    }),
  }

  for (const [path, handler] of Object.entries(routes)) {
    ctx.effect(() => ctx.webServer.register({ kind: 'exact', path, handler }), `agent-desk-bridge: ${path}`)
  }

  writeDiscovery(null)
  ready = load().catch(() => null)

  // The listener is normally already bound when a Host plugin activates, but a
  // composition may mount this row before the web server finishes listening.
  let originAttempts = 0
  const publishOrigin = () => {
    try {
      const origin = ctx.webServer.getOrigin?.()
      if (typeof origin === 'string' && origin) { writeDiscovery(origin); return }
    } catch {}
    if (++originAttempts < 30) {
      const timer = setTimeout(publishOrigin, 1000)
      if (typeof timer?.unref === 'function') timer.unref()
    }
  }
  publishOrigin()
}
