/**
 * Agent Desk bridge core.
 *
 * Everything here runs inside the live Harness process. It deliberately uses
 * the same Host services as the Web/Desktop client:
 *
 *   ctx.sessionController  list / create / prompt / cancel / events / projections
 *   ctx.agents             live Agent handles (idle, status, session)
 *   ctx.permissionPresets  native preset catalog, current value, switching
 *   ctx.user-approval      the approval/request waterfall
 *
 * The only process-local state is the SSE fan-out, a short tool-call cache, and
 * pending Agent Desk decisions. Durable session history always remains the
 * source of truth.
 */

import { randomUUID } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

export const PROTOCOL = 1
export const VERSION = '0.1.0'

const MAX_TEXT = 200_000
const MAX_SESSIONS = 400
const APPROVAL_TIMEOUT_MS = 10 * 60 * 1000
const AUDIT_COALESCE_MS = 80
const HEARTBEAT_MS = 15_000

/** DSH package version, when the installation layout exposes it. */
function dshVersion(logger) {
  const candidates = [
    process.env.DSH_INSTALL_DIR ? join(process.env.DSH_INSTALL_DIR, 'package.json') : null,
    process.resourcesPath
      ? join(process.resourcesPath, 'app.asar', 'dsh', 'node_modules', '@deepseek-ai', 'dsh', 'package.json')
      : null,
  ].filter(Boolean)
  for (const file of candidates) {
    try {
      const value = JSON.parse(readFileSync(file, 'utf8')).version
      if (typeof value === 'string') return value
    } catch {}
  }
  return null
}

/** A lossless JSON copy, or a short string when a value cannot be serialized. */
function jsonSafe(value) {
  try {
    return JSON.parse(JSON.stringify(value))
  } catch {
    return String(value)
  }
}

/** Truncate a string for one wire frame. */
function clip(value, limit) {
  const text = typeof value === 'string' ? value : ''
  return text.length <= limit ? text : `${text.slice(0, limit)}\n… (${text.length - limit} chars truncated)`
}

/** Extract human-readable text from LLM content blocks. */
function contentText(content) {
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  const parts = []
  for (const part of content) {
    if (!part || typeof part !== 'object') continue
    if ((part.type === 'text' || part.type == null) && typeof part.text === 'string') parts.push(part.text)
    else if (part.type === 'image') parts.push('[image]')
  }
  return parts.join('\n').trim()
}

/** Parse a raw tool-arguments JSON string without failing the event. */
function parseArguments(raw) {
  if (typeof raw !== 'string' || raw === '') return null
  try {
    const value = JSON.parse(raw)
    return value && typeof value === 'object' ? value : null
  } catch {
    return null
  }
}

/** Pick the command-like field out of one tool call's arguments. */
function commandOf(name, args) {
  if (!args || typeof args !== 'object') return null
  for (const key of ['command', 'cmd', 'script', 'shellCommand']) {
    if (typeof args[key] === 'string' && args[key].trim()) return args[key]
  }
  if (name === 'apply_patch' && typeof args.patch === 'string') return 'apply_patch'
  return null
}

/** Extract a failure message from an event payload without assuming one shape. */
function errorText(value) {
  if (!value) return null
  if (typeof value === 'string') return value
  if (typeof value === 'object') {
    if (typeof value.message === 'string') return value.message
    if (typeof value.reason?.message === 'string') return value.reason.message
    if (typeof value.error?.message === 'string') return value.error.message
    if (typeof value.code === 'string') return value.code
  }
  return String(value)
}

/** Map one durable Session event to the Agent Desk wire names. */
function mapSessionEvent(sessionId, event, toolCalls) {
  const data = event.data || {}
  const base = { sessionId, seq: event.seq, time: event.time }
  switch (event.type) {
    case 'user/message': {
      const source = data.source || {}
      if (source.kind !== 'user' && source.kind !== 'retry') return null
      const requestId = typeof source.rpcId === 'string' ? source.rpcId : null
      return {
        ...base,
        type: 'message_received',
        requestId,
        origin: requestId ? 'bridge' : 'desktop',
        text: clip(contentText(data.content), MAX_TEXT),
        messageId: data.id ?? null,
      }
    }
    case 'turn/start':
      return { ...base, type: 'turn_started', turn: data.turn }
    case 'assistant/message':
      return {
        ...base,
        type: 'assistant_text',
        turn: data.turn,
        step: data.step,
        interrupted: data.interrupted === true,
        text: clip(contentText(data.message?.content), MAX_TEXT),
        usage: jsonSafe(data.usage ?? null),
      }
    case 'tool/call': {
      const callId = data.callId
      const tool = { name: data.name, arguments: data.arguments, at: Date.now() }
      if (callId) {
        const cache = toolCalls.get(sessionId) || new Map()
        cache.set(String(callId), tool)
        if (cache.size > 80) cache.delete(cache.keys().next().value)
        toolCalls.set(sessionId, cache)
      }
      const args = parseArguments(data.arguments)
      return {
        ...base,
        type: 'tool_started',
        callId: callId ? String(callId) : null,
        name: data.name,
        command: commandOf(data.name, args),
        arguments: args ?? data.arguments,
      }
    }
    case 'tool/result': {
      const message = data.message || {}
      const callId = message.toolCallId ?? message.callId ?? data.callId
      const meta = data.meta === undefined ? null : jsonSafe(data.meta)
      const exit = meta && typeof meta === 'object' && Number.isInteger(meta.exitCode)
        ? meta.exitCode
        : (Number.isInteger(message.exitCode) ? message.exitCode : null)
      return {
        ...base,
        type: 'tool_completed',
        callId: callId ? String(callId) : null,
        output: clip(contentText(message.content), 120_000),
        isError: message.isError === true || Boolean(data.error),
        error: errorText(data.error),
        exit,
        meta,
      }
    }
    case 'turn/end': {
      const kind = data.reason?.kind ?? 'error'
      const type = kind === 'completed' ? 'turn_completed'
        : kind === 'aborted' ? 'turn_cancelled'
          : kind === 'interrupted' ? 'turn_cancelled'
            : 'turn_failed'
      return {
        ...base,
        type,
        turn: data.turn,
        reason: kind,
        error: kind === 'completed' ? null : errorText(data.reason?.error ?? data.reason),
      }
    }
    case 'permission/preset':
      return { ...base, type: 'permission_changed', preset: data.preset }
    case 'sandbox/mode':
      return { ...base, type: 'permission_changed', sandbox: data.mode }
    case 'approval/policy':
      return { ...base, type: 'permission_changed', approval: data.policy }
    case 'model/selection':
      return { ...base, type: 'model_changed', selection: jsonSafe(data) }
    case 'session/title':
      return { ...base, type: 'session_updated', title: data.title }
    case 'workspace/changes':
      return { ...base, type: 'file_changed', changes: jsonSafe(data) }
    default:
      return null
  }
}

/** Map one process-local assistant stream frame. */
function mapStreamFrame(sessionId, frame) {
  if (!frame || typeof frame !== 'object') return null
  const base = { sessionId, seq: null, time: Date.now(), attemptId: frame.attemptId ?? null }
  if (frame.type === 'start') {
    return { ...base, type: 'stream_started', turn: frame.turn, step: frame.step, revision: frame.revision }
  }
  if (frame.type === 'chunk') {
    const chunk = frame.chunk || {}
    if (chunk.type === 'text-delta' && typeof chunk.text === 'string') {
      return { ...base, type: 'text_delta', index: frame.index, text: chunk.text, time: frame.time ?? base.time }
    }
    if (chunk.type === 'reasoning-delta' && typeof chunk.text === 'string') {
      // Reasoning is presentation-only and extremely chatty; Agent Desk shows
      // the final assistant text, so keep this off the wire.
      return null
    }
    return null
  }
  if (frame.type === 'end') {
    return { ...base, type: 'stream_ended', index: frame.index, outcome: jsonSafe(frame.outcome ?? null), time: frame.time ?? base.time }
  }
  return null
}

/**
 * Build one bridge generation.
 * @param {object} options - ctx, config, shared discovery state, writeDiscovery, logger.
 * @returns the route-facing bridge API.
 */
export function create({ ctx, config = {}, shared, writeDiscovery, logger }) {
  const disposers = []
  const subscribers = new Map()
  const connections = new Set()
  const pending = new Map()
  const auditPending = new Map()
  const resolvedAudits = new Set()
  const toolCalls = new Map()
  const diagnostics = { approvalRequests: 0, approvalWatched: 0, approvalUnwatched: 0, lastApprovalSession: null }
  let disposed = false

  const watched = shared.watched instanceof Set ? shared.watched : new Set()
  shared.watched = watched
  const log = (...args) => { if (config.debug) logger?.info?.(`agent-desk-bridge: ${args.join(' ')}`) }

  /** Resolve a Cordis service without making it a hard dependency. */
  const service = (name) => {
    try { return ctx.get?.(name) ?? ctx[name] ?? null } catch { return null }
  }
  const sessionController = () => service('sessionController')

  /** Broadcast one mapped event to the Session's SSE subscribers. */
  function publish(sessionId, event) {
    if (!event || disposed) return
    const set = subscribers.get(String(sessionId))
    if (!set || set.size === 0) return
    for (const send of [...set]) {
      try { send(event) } catch (error) { log(`subscriber failed: ${String(error)}`) }
    }
  }

  /** Subscribe one SSE connection; returns its cleanup. */
  function subscribe(sessionId, send) {
    const key = String(sessionId)
    let set = subscribers.get(key)
    if (!set) { set = new Set(); subscribers.set(key, set) }
    set.add(send)
    return () => {
      const current = subscribers.get(key)
      if (!current) return
      current.delete(send)
      if (current.size === 0) subscribers.delete(key)
    }
  }

  /** Read a bounded slice of durable Session events, oldest last. */
  async function readEvents(sessionId, { afterSeq = 0, limit = 200 } = {}) {
    const query = service('sessionQuery')
    if (query?.observeSession) {
      let observation = null
      try {
        observation = await query.observeSession(sessionId)
        const events = observation.events || []
        const selected = events.filter(event => Number(event.seq) > afterSeq).slice(-limit)
        return { events: selected, cursor: events.length ? events[events.length - 1].seq : afterSeq }
      } finally {
        try { observation?.[Symbol.dispose]?.() } catch {}
      }
    }
    const sc = sessionController()
    const page = await sc.events({
      address: { kind: 'session', sessionId },
      maxMessages: Math.min(Math.max(limit, 1), 500),
    }, AbortSignal.timeout(20_000))
    const events = (page.records || [])
      .map(record => record.event)
      .filter(event => event && Number(event.seq) > afterSeq)
      .slice(-limit)
    return { events, cursor: page.cursor ?? afterSeq }
  }

  /** Fold the last permission knobs out of durable events. */
  function foldPermissionKnobs(events) {
    const knobs = { preset: null, sandbox: null, approval: null }
    for (const event of events) {
      if (event.type === 'permission/preset') knobs.preset = event.data?.preset ?? knobs.preset
      else if (event.type === 'sandbox/mode') knobs.sandbox = event.data?.mode ?? knobs.sandbox
      else if (event.type === 'approval/policy') knobs.approval = event.data?.policy ?? knobs.approval
    }
    return knobs
  }

  /** The native preset catalog, tolerant of a deployment without presets. */
  function catalog() {
    const presets = service('permissionPresets')
    if (!presets) return { options: [], defaultOptions: [], defaultPreset: null }
    try {
      const value = presets.catalog()
      const options = (value.options || []).map((option) => {
        try {
          const spec = presets.resolve(option.value)
          return { ...option, sandbox: spec.sandbox, approval: spec.approval }
        } catch {
          return option
        }
      })
      return {
        options,
        defaultOptions: value.defaultOptions || [],
        defaultPreset: value.defaultPreset ?? null,
      }
    } catch (error) {
      log(`catalog failed: ${String(error)}`)
      return { options: [], defaultOptions: [], defaultPreset: null }
    }
  }

  /** Read the current permission picture without activating anything. */
  async function permissionState(sessionId) {
    const sc = sessionController()
    const projection = await sc.projections({ sessionId }, AbortSignal.timeout(15_000))
    const values = projection?.values || {}
    const preset = values.permissions?.currentValue ?? null
    let knobs = { preset, sandbox: null, approval: null }
    try {
      const events = (await readEvents(sessionId, { limit: 400 })).events
      const folded = foldPermissionKnobs(events)
      knobs = {
        preset: folded.preset ?? preset,
        sandbox: folded.sandbox,
        approval: folded.approval,
      }
    } catch (error) {
      log(`permission knob fold failed: ${String(error)}`)
    }
    const option = catalog().options.find(item => item.value === knobs.preset)
    return {
      preset: knobs.preset,
      sandbox: knobs.sandbox ?? option?.sandbox ?? null,
      approval: knobs.approval ?? option?.approval ?? null,
      model: values.modelSelection?.next ?? values.modelSelection?.lastUsed ?? null,
      agentPreset: values.agentPreset ?? null,
      title: values.title ?? null,
    }
  }

  /** Resolve one Session identity to a live Agent, resuming it when cold. */
  async function resolveAgent(sessionId) {
    const found = await sessionController().resolveAgent(sessionId)
    if (found?.error) throw found.error
    if (!found?.agent) throw Object.assign(new Error(`session "${sessionId}" is not available`), { code: 'session/not-found' })
    return found.agent
  }

  /** Turn one Remote failure into an HTTP-friendly error. */
  function remoteError(error, fallbackCode = 'internal') {
    const code = typeof error?.code === 'string' ? error.code : fallbackCode
    const status = code === 'session/not-found' ? 404
      : code === 'session/agent-busy' || code === 'session/writer-held' ? 409
        : code === 'gateway/bad-request' || code === 'gateway/input-invalid' ? 400
          : 500
    return Object.assign(new Error(error?.message || String(error)), { code, status, details: error?.details })
  }

  // ---- Approval waterfall ----------------------------------------------------

  /** Coalescing key shared by the audit event and the live request. */
  const approvalKey = (value) => {
    if (value?.callId) return `call:${value.callId}`
    return `tool:${value?.toolName || ''}:${value?.reason || ''}`
  }

  /** The live tool-call fact for one request, when the call already streamed. */
  function toolFact(sessionId, callId) {
    if (!callId) return null
    return toolCalls.get(String(sessionId))?.get(String(callId)) ?? null
  }

  /** Send an audit-only approval when no live request is attached (desktop-only sessions). */
  function flushAudit(key) {
    const entry = auditPending.get(key)
    if (!entry) return
    auditPending.delete(key)
    clearTimeout(entry.timer)
    publish(entry.sessionId, {
      type: 'approval_requested',
      sessionId: entry.sessionId,
      seq: entry.seq,
      time: entry.time,
      approvalId: String(entry.auditId),
      auditId: String(entry.auditId),
      decidable: false,
      toolName: entry.toolName,
      callId: entry.callId ? String(entry.callId) : null,
      reason: entry.reason ?? null,
    })
  }

  /** Record the durable audit pair; the live request usually follows within a millisecond. */
  function onApprovalAsked(sessionId, event) {
    const data = event.data || {}
    const key = approvalKey(data)
    const entry = {
      key,
      sessionId,
      auditId: data.id,
      toolName: data.toolName,
      callId: data.callId ? String(data.callId) : null,
      reason: data.reason ?? null,
      seq: event.seq,
      time: event.time,
      timer: null,
    }
    entry.timer = setTimeout(() => flushAudit(key), AUDIT_COALESCE_MS)
    if (typeof entry.timer?.unref === 'function') entry.timer.unref()
    auditPending.set(key, entry)
  }

  /** Remember a decided audit id so the live record and the log do not double-report. */
  function markAudit(id) {
    if (!id) return
    resolvedAudits.add(String(id))
    if (resolvedAudits.size > 200) resolvedAudits.delete(resolvedAudits.values().next().value)
  }

  /** Apply the durable decision to any still-pending live record. */
  function onApprovalDecided(sessionId, event) {
    const data = event.data || {}
    const auditId = String(data.id)
    let record = null
    for (const candidate of pending.values()) {
      if (String(candidate.auditId) === auditId) { record = candidate; break }
    }
    if (record) {
      record.settle(data.outcome, 'audit')
      // The live answerer publishes the single resolved frame for this request.
      return
    }
    if (resolvedAudits.has(auditId)) return
    publish(sessionId, {
      type: 'approval_resolved',
      sessionId,
      seq: event.seq,
      time: event.time,
      approvalId: auditId,
      auditId,
      callId: null,
      outcome: data.outcome,
      source: 'native',
    })
  }

  /** The Host approval answerer: let Desktop answer too, and let Agent Desk answer when it is watching. */
  async function onApprovalRequest(req, next) {
    diagnostics.approvalRequests += 1
    const sessionId = req?.agent?.session?.id
    diagnostics.lastApprovalSession = sessionId ? String(sessionId) : null
    const viewers = sessionId ? (subscribers.get(String(sessionId))?.size ?? 0) : 0
    if (!sessionId || !watched.has(String(sessionId)) || viewers === 0) {
      diagnostics.approvalUnwatched += 1
      return next()
    }
    diagnostics.approvalWatched += 1
    const key = approvalKey(req)
    const audit = auditPending.get(key)
    if (audit) {
      clearTimeout(audit.timer)
      auditPending.delete(key)
    }
    const id = randomUUID()
    const fact = toolFact(sessionId, req.callId)
    let settle = null
    const outcomePromise = new Promise((resolve) => { settle = resolve })
    const record = {
      id,
      auditId: audit?.auditId ? String(audit.auditId) : null,
      sessionId,
      toolName: req.toolName,
      callId: req.callId ? String(req.callId) : null,
      reason: req.reason ?? null,
      displayReason: jsonSafe(req.displayReason ?? null),
      command: fact ? commandOf(fact.name, parseArguments(fact.arguments)) : null,
      toolArguments: fact ? jsonSafe(parseArguments(fact.arguments) ?? fact.arguments ?? null) : null,
      createdAt: Date.now(),
      winner: null,
      settled: false,
      settle(outcome, source) {
        if (record.settled) return
        record.settled = true
        record.winner = source
        settle(outcome)
      },
    }
    pending.set(id, record)
    publish(sessionId, {
      type: 'approval_requested',
      sessionId,
      approvalId: id,
      auditId: record.auditId,
      decidable: true,
      toolName: record.toolName,
      callId: record.callId,
      reason: record.reason,
      displayReason: record.displayReason,
      command: record.command,
      toolArguments: record.toolArguments,
      createdAt: record.createdAt,
    })

    const downstream = Promise.resolve().then(() => next())
    downstream.then((outcome) => {
      // 'unavailable' means nobody in the Desktop chain could answer right now;
      // keep waiting for Agent Desk instead of failing the tool closed.
      if (outcome && outcome !== 'unavailable') record.settle(outcome, 'desktop')
    }, () => {})
    if (req.signal) {
      if (req.signal.aborted) record.settle('cancelled', 'cancelled')
      else req.signal.addEventListener('abort', () => record.settle('cancelled', 'cancelled'), { once: true })
    }
    const timer = setTimeout(() => record.settle('cancelled', 'timeout'), APPROVAL_TIMEOUT_MS)
    if (typeof timer?.unref === 'function') timer.unref()
    const outcome = await outcomePromise
    clearTimeout(timer)
    pending.delete(id)
    markAudit(record.auditId)
    publish(sessionId, {
      type: 'approval_resolved',
      sessionId,
      approvalId: id,
      auditId: record.auditId,
      callId: record.callId,
      outcome,
      source: record.winner ?? 'native',
    })
    return outcome
  }

  // ---- Global listeners ------------------------------------------------------

  disposers.push(ctx.on('session/event', (session, event) => {
    if (disposed || !session?.id) return
    const sessionId = String(session.id)
    if (!watched.has(sessionId)) return
    if (event.type === 'approval/asked') { onApprovalAsked(sessionId, event); return }
    if (event.type === 'approval/decided') { onApprovalDecided(sessionId, event); return }
    const mapped = mapSessionEvent(sessionId, event, toolCalls)
    if (mapped) publish(sessionId, mapped)
  }, { global: true }))

  disposers.push(ctx.on('agent/assistant-stream', (payload) => {
    if (disposed) return
    const agent = payload?.agent
    const sessionId = agent?.session?.id
    if (!sessionId || !watched.has(String(sessionId))) return
    const mapped = mapStreamFrame(String(sessionId), payload.frame)
    if (mapped) publish(String(sessionId), mapped)
  }, { global: true }))

  // Prepended so the bridge can register the Agent Desk decision before a
  // Desktop client's forwarded waterfall starts waiting for its user.
  disposers.push(ctx.on('approval/request', onApprovalRequest, { global: true, prepend: true }))

  // ---- Public API ------------------------------------------------------------

  const api = {
    health() {
      const sc = sessionController()
      return {
        ok: true,
        protocol: PROTOCOL,
        plugin: { name: 'agent-desk-bridge', version: VERSION },
        dsh: { version: dshVersion(logger), pid: process.pid, profile: process.env.DSH_PROFILE ?? null },
        url: shared.url,
        startedAt: shared.startedAt,
        capabilities: [
          'sessions.list', 'sessions.create', 'prompt', 'events.sse', 'history',
          'cancel', 'permissions.read', 'permissions.write', 'models.read',
          'models.write', 'approvals.answer', 'watch',
        ],
        sessionController: Boolean(sc),
        permissions: Boolean(service('permissionPresets')),
        approvals: Boolean(service('approval')),
        watched: watched.size,
        pendingApprovals: pending.size,
        diagnostics: { ...diagnostics, watched: [...watched].slice(0, 20) },
      }
    },

    async listSessions() {
      const sc = sessionController()
      const result = await sc.list({}, AbortSignal.timeout(30_000))
      const archived = new Set(service('workspaceRegistry')?.archivedSessionIds ?? [])
      const items = (result.items || [])
        .filter(item => item.origin !== 'subagent')
        .map(item => {
          const values = item.projections?.values || {}
          return {
            id: String(item.sessionId),
            title: typeof values.title === 'string' ? values.title : null,
            cwd: item.cwd ?? null,
            running: item.running === true,
            blank: item.blank === true,
            agentAvailable: item.agentAvailable === true,
            updatedAt: item.updatedAt ?? null,
            archived: archived.has(item.sessionId),
            parentSessionId: item.parentSessionId ?? null,
            formatStatus: item.formatStatus ?? null,
            preset: values.permissions?.currentValue ?? null,
            model: values.modelSelection?.next ?? values.modelSelection?.lastUsed ?? null,
            agentPreset: values.agentPreset ?? null,
          }
        })
        .sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0))
        .slice(0, MAX_SESSIONS)
      return { ok: true, sessions: items, catalog: catalog() }
    },

    async createSession(body) {
      const cwd = typeof body.cwd === 'string' ? body.cwd.trim() : ''
      if (!cwd) throw Object.assign(new Error('cwd is required'), { code: 'gateway/bad-request', status: 400 })
      const sc = sessionController()
      try {
        const value = await sc.create({
          cwd,
          ...(typeof body.agentPreset === 'string' && body.agentPreset ? { agentPreset: body.agentPreset } : {}),
        })
        watched.add(String(value.sessionId))
        return {
          ok: true,
          sessionId: String(value.sessionId),
          agentPreset: value.agentPreset ?? null,
          catalog: catalog(),
        }
      } catch (error) {
        throw remoteError(error)
      }
    },

    async prompt(body) {
      const sessionId = typeof body.sessionId === 'string' ? body.sessionId : ''
      const text = typeof body.text === 'string' ? body.text : ''
      if (!sessionId) throw Object.assign(new Error('sessionId is required'), { code: 'gateway/bad-request', status: 400 })
      if (!text.trim()) throw Object.assign(new Error('text is required'), { code: 'gateway/bad-request', status: 400 })
      if (text.length > MAX_TEXT) throw Object.assign(new Error('text is too long'), { code: 'gateway/bad-request', status: 400 })
      const requestId = typeof body.requestId === 'string' && body.requestId ? body.requestId : randomUUID()
      const mode = body.mode === 'steer' ? 'steer' : 'queue'
      watched.add(sessionId)
      try {
        const value = await sessionController().prompt({
          requestId,
          sessionId,
          mode,
          content: [{ type: 'text', text }],
        }, AbortSignal.timeout(30_000))
        return { ok: true, accepted: value.accepted === true, sessionId, requestId }
      } catch (error) {
        throw remoteError(error)
      }
    },

    async cancel(body) {
      const sessionId = typeof body.sessionId === 'string' ? body.sessionId : ''
      if (!sessionId) throw Object.assign(new Error('sessionId is required'), { code: 'gateway/bad-request', status: 400 })
      try {
        return { ok: true, ...(await sessionController().cancel({ sessionId })) }
      } catch (error) {
        throw remoteError(error)
      }
    },

    async history(params) {
      const sessionId = params.get('sessionId') || ''
      if (!sessionId) throw Object.assign(new Error('sessionId is required'), { code: 'gateway/bad-request', status: 400 })
      const afterSeq = Number(params.get('afterSeq') ?? 0)
      const limit = Math.min(Math.max(Number(params.get('limit') ?? 200) || 200, 1), 500)
      const result = await readEvents(sessionId, { afterSeq: Number.isFinite(afterSeq) ? afterSeq : 0, limit })
      const events = []
      for (const event of result.events) {
        if (event.type === 'approval/asked') { onApprovalAsked(sessionId, event); continue }
        if (event.type === 'approval/decided') { onApprovalDecided(sessionId, event); continue }
        const mapped = mapSessionEvent(sessionId, event, toolCalls)
        if (mapped) events.push(mapped)
      }
      return { ok: true, sessionId, cursor: result.cursor, events }
    },

    openEvents(req, res, params) {
      const sessionId = params.get('sessionId') || ''
      if (!sessionId) {
        res.writeHead(400, { 'Content-Type': 'application/json; charset=utf-8' })
        res.end(JSON.stringify({ ok: false, error: { code: 'gateway/bad-request', message: 'sessionId is required' } }))
        return
      }
      watched.add(sessionId)
      res.writeHead(200, {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache, no-transform',
        Connection: 'keep-alive',
        'X-Accel-Buffering': 'no',
      })
      res.write('retry: 2000\n\n')
      let closed = false
      const send = (event) => {
        if (closed) return
        try { res.write(`data: ${JSON.stringify(event)}\n\n`) } catch { closed = true }
      }
      const since = params.get('since')
      let backlog = since ? [] : null
      const unsubscribe = subscribe(sessionId, event => {
        if (backlog) backlog.push(event)
        else send(event)
      })
      const heartbeat = setInterval(() => {
        if (closed) return
        try { res.write(': ping\n\n') } catch { closed = true }
      }, HEARTBEAT_MS)
      if (typeof heartbeat?.unref === 'function') heartbeat.unref()

      send({
        type: 'hello',
        sessionId,
        protocol: PROTOCOL,
        plugin: { name: 'agent-desk-bridge', version: VERSION },
        url: shared.url,
        pendingApprovals: [...pending.values()]
          .filter(record => record.sessionId === sessionId)
          .map(record => ({
            approvalId: record.id, auditId: record.auditId, toolName: record.toolName,
            callId: record.callId, reason: record.reason, command: record.command,
          })),
      })
      if (since) {
        const afterSeq = Number(since)
        api.history(new URLSearchParams({ sessionId, afterSeq: String(Number.isFinite(afterSeq) ? afterSeq : 0), limit: '300' }))
          .then((value) => { for (const event of value.events) send(event) })
          .catch((error) => send({ type: 'bridge_error', sessionId, message: String(error?.message ?? error) }))
          .finally(() => {
            for (const event of backlog) send(event)
            backlog = null
          })
      }
      const close = () => {
        if (closed) return
        closed = true
        clearInterval(heartbeat)
        unsubscribe()
        connections.delete(close)
      }
      connections.add(close)
      req.on('close', close)
      req.on('error', close)
      res.on('close', close)
    },

    async getPermissions(params) {
      const sessionId = params.get('sessionId') || ''
      if (!sessionId) throw Object.assign(new Error('sessionId is required'), { code: 'gateway/bad-request', status: 400 })
      const current = await permissionState(sessionId)
      const archived = new Set(service('workspaceRegistry')?.archivedSessionIds ?? [])
      return { ok: true, sessionId, archived: archived.has(sessionId), catalog: catalog(), current }
    },

    async setPermissions(body) {
      const sessionId = typeof body.sessionId === 'string' ? body.sessionId : ''
      const preset = typeof body.preset === 'string' ? body.preset : ''
      if (!sessionId || !preset) throw Object.assign(new Error('sessionId and preset are required'), { code: 'gateway/bad-request', status: 400 })
      const presets = service('permissionPresets')
      if (!presets) throw Object.assign(new Error('this deployment does not expose permission presets'), { code: 'permissions/unavailable', status: 501 })
      const available = catalog().options.map(item => item.value)
      if (!available.includes(preset)) {
        throw Object.assign(new Error(`unknown preset "${preset}" (available: ${available.join(', ')})`), { code: 'gateway/bad-request', status: 400 })
      }
      const agent = await resolveAgent(sessionId)
      try {
        presets.set(agent.session, preset)
      } catch (error) {
        throw remoteError(error, 'permissions/failed')
      }
      const applied = presets.current(agent.session)
      let expected = null
      let appliedSpec = null
      try { expected = presets.resolve(preset) } catch {}
      try { appliedSpec = presets.resolve(applied) } catch {}
      const knobs = appliedSpec
        ? { sandbox: appliedSpec.sandbox, approval: appliedSpec.approval }
        : foldPermissionKnobs((await readEvents(sessionId, { limit: 400 })).events)
      const verified = expected === null
        ? applied === preset
        : applied === preset
          || (appliedSpec !== null && appliedSpec.sandbox === expected.sandbox && appliedSpec.approval === expected.approval)
      return {
        ok: true,
        sessionId,
        requested: preset,
        applied,
        effective: {
          preset: applied,
          sandbox: knobs.sandbox,
          approval: knobs.approval,
        },
        verified,
      }
    },

    async models() {
      const value = await sessionController().modelCatalog()
      return { ok: true, ...jsonSafe(value) }
    },

    async selectModel(body) {
      const sessionId = typeof body.sessionId === 'string' ? body.sessionId : ''
      const provider = typeof body.provider === 'string' ? body.provider : ''
      const model = typeof body.model === 'string' ? body.model : ''
      if (!sessionId || !provider || !model) {
        throw Object.assign(new Error('sessionId, provider and model are required'), { code: 'gateway/bad-request', status: 400 })
      }
      try {
        const value = await sessionController().selectModel({
          sessionId,
          provider,
          model,
          ...(typeof body.reasoningEffort === 'string' && body.reasoningEffort ? { reasoningEffort: body.reasoningEffort } : {}),
        })
        return { ok: true, sessionId, selected: jsonSafe(value.selected) }
      } catch (error) {
        throw remoteError(error, 'model/failed')
      }
    },

    pendingApprovals(sessionId) {
      const records = [...pending.values()]
        .filter(record => !sessionId || record.sessionId === String(sessionId))
        .map(record => ({
          approvalId: record.id,
          auditId: record.auditId,
          sessionId: record.sessionId,
          toolName: record.toolName,
          callId: record.callId,
          reason: record.reason,
          displayReason: record.displayReason,
          command: record.command,
          toolArguments: record.toolArguments,
          createdAt: record.createdAt,
        }))
      return { ok: true, approvals: records }
    },

    resolveApproval(body) {
      const approvalId = typeof body.approvalId === 'string' ? body.approvalId : ''
      const decision = typeof body.decision === 'string' ? body.decision : ''
      const record = pending.get(approvalId)
      if (!record) return { ok: false, resolved: false, error: { code: 'approval/not-found', message: 'this approval is no longer pending' } }
      const outcome = decision === 'allow' || decision === 'allow_once' || decision === 'allowed-once' ? 'allowed-once'
        : decision === 'reject' || decision === 'rejected' || decision === 'deny' ? 'rejected'
          : 'cancelled'
      record.settle(outcome, 'agent-desk')
      return { ok: true, resolved: true, approvalId, outcome }
    },

    watch(body) {
      const sessionId = typeof body.sessionId === 'string' ? body.sessionId : ''
      if (!sessionId) throw Object.assign(new Error('sessionId is required'), { code: 'gateway/bad-request', status: 400 })
      if (body.watch === false) watched.delete(sessionId)
      else watched.add(sessionId)
      return { ok: true, sessionId, watching: watched.has(sessionId), watched: [...watched] }
    },

    async dispose() {
      if (disposed) return
      disposed = true
      for (const dispose of disposers.splice(0)) {
        try { dispose() } catch {}
      }
      for (const entry of auditPending.values()) clearTimeout(entry.timer)
      auditPending.clear()
      for (const record of pending.values()) record.settle('cancelled', 'bridge-disposed')
      pending.clear()
      for (const close of [...connections]) {
        try { close() } catch {}
      }
      connections.clear()
      subscribers.clear()
    },
  }

  return api
}
