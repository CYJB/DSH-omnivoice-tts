/**
 * OmniVoice TTS — host half.
 *
 * Responsibilities:
 *   1. Keep a local OmniVoice bridge process (tts_bridge.py) alive on demand.
 *   2. Watch committed assistant messages and speak the *final answer* text,
 *      never the reasoning/thinking blocks.
 *   3. Serve a tiny same-origin HTTP API for the browser half, so the client
 *      needs no CORS, no extra port and no session-event access.
 *
 * The browser half (client.js) only draws the speaker toggle and plays what
 * this half queues.
 */
import { readFileSync, writeFileSync, existsSync } from 'node:fs'
import { spawn } from 'node:child_process'
import http from 'node:http'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const CONFIG_PATH = path.join(HERE, 'config.json')
const BRIDGE_PATH = path.join(HERE, 'tts_bridge.py')

const DEFAULTS = {
  pythonExe: '',
  projectDir: '',
  bridgeHost: '127.0.0.1',
  bridgePort: 8712,
  autoStartBridge: true,
  bridgeStartTimeoutMs: 120000,
  enabledByDefault: true,
  maxChars: 600,
  minChars: 2,
  // Speech segmentation: two short pieces get audio flowing in ~2 s, then the
  // remainder follows while those play.
  // The rest size is capped so the model never has to chunk again on its own:
  // OmniVoice splits internally above ~30 s of estimated audio (≈140 Chinese
  // characters) and does it at commas. 120 chars keeps every segment under that
  // threshold, so all seams sit on sentence ends we chose ourselves.
  segmentFirstChars: 60,
  segmentSecondChars: 120,
  segmentChars: 120,
  segmentMinChars: 40,
  // Mirrors the bridge key: fenced code is never spoken, and must not be split
  // across segments (a broken fence would be read out loud).
  skipCodeBlocks: true,
  // Ask the bridge to convert traditional Chinese and apply the 多音字 table
  // over the whole answer before segmentation (see index.js normalizeText).
  normalizeText: true,

  // Truncation tail (the bridge honours the same two keys).
  clipSuffix: '……后续内容省略。',
  clipSuffixMode: 'always',
  speakOnlyFinalAnswer: true,
  stateFile: 'state.json',
  debugLog: '',
}

const ROUTE_PREFIX = '/omnivoice-tts'

function loadConfig(overrides) {
  let fileConfig = {}
  try {
    fileConfig = JSON.parse(readFileSync(CONFIG_PATH, 'utf8'))
  } catch (error) {
    // A missing/broken config must not take the whole GUI down.
    fileConfig = {}
  }
  const merged = { ...DEFAULTS, ...stripComments(fileConfig), ...stripComments(overrides || {}) }
  merged.bridgeHost = merged.bridgeHost || '127.0.0.1'
  merged.bridgePort = Number(merged.bridgePort) || 8712
  merged.stateFile = path.isAbsolute(merged.stateFile)
    ? merged.stateFile
    : path.join(HERE, merged.stateFile)
  return merged
}

function stripComments(object) {
  const out = {}
  for (const [key, value] of Object.entries(object)) {
    if (!key.startsWith('_')) out[key] = value
  }
  return out
}

/** Minimal HTTP client: avoids depending on a particular fetch implementation. */
function request(url, { method = 'GET', body = null, timeout = 120000 } = {}) {
  return new Promise((resolve, reject) => {
    let target
    try {
      target = new URL(url)
    } catch (error) {
      reject(error)
      return
    }
    const req = http.request(
      {
        hostname: target.hostname,
        port: target.port,
        path: target.pathname + target.search,
        method,
        headers: body
          ? { 'content-type': 'application/json; charset=utf-8', 'content-length': Buffer.byteLength(body) }
          : {},
      },
      (res) => {
        const chunks = []
        res.on('data', (chunk) => chunks.push(chunk))
        res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) }))
      },
    )
    req.on('error', reject)
    req.setTimeout(timeout, () => req.destroy(new Error('request timeout')))
    if (body) req.write(body)
    req.end()
  })
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

/**
 * Pull the speakable text out of a committed assistant message.
 *
 * OmniVoice should read the conclusion, not the model's reasoning, so only
 * `text` content blocks are joined. A message that also carries tool calls is
 * an intermediate step ("let me check …"), not the answer, and is skipped.
 */
function extractSpeakable(message, onlyFinal) {
  const blocks = Array.isArray(message?.content) ? message.content : []
  const texts = []
  let hasToolCall = false
  let hasReasoning = false
  for (const block of blocks) {
    if (!block || typeof block !== 'object') continue
    if (block.type === 'tool-call' || block.type === 'tool_call') hasToolCall = true
    else if (block.type === 'reasoning' || block.type === 'thinking') hasReasoning = true
    else if (block.type === 'text' && typeof block.text === 'string') texts.push(block.text)
  }
  if (onlyFinal && hasToolCall) return { text: '', skipped: 'tool-call step' }
  const text = texts.join('\n').trim()
  return { text, hasReasoning }
}

// ---------------------------------------------------------------- splitting
// Sentence ends (a newline counts: markdown headings and list items live there).
const SEG_BREAKS = ['。', '！', '？', '\n', '.', '!', '?']
// Clause ends. Fallback only: when a run-on sentence is longer than the target,
// cutting at a comma beats cutting in the middle of a word.
const CLAUSE_BREAKS = ['，', '、', '；', '：', ',', ';', ':']
const CLOSERS = '」』”’）)]】》'
const CLOSER_RE = /[」』”’）)\]】》]+$/
const CLOSER_SET = new Set(Array.from(CLOSERS))
const CJK_RE = /[\u3400-\u4DBF\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF]/
const SENT_END_SET = new Set(['。', '！', '？', '!', '?', '…', '；', ';', '.'])
const CLAUSE_END_SET = new Set(['，', ',', '、', '：', ':'])
// A line ending in a dash is an interruption, not a finished sentence: leave it
// bare so the next line is joined back instead of getting a false full stop.
const CONTINUATION_ENDS = new Set(['—', '―', '–'])
// A bare (unpunctuated) line this short is a heading / list item, not a hard
// wrap. Longer bare lines are treated as wrapped text and joined back instead.
const BARE_LINE_MAX = 30

/** Last break of `breaks` inside `window`, 0 when there is none. */
function lastBreak(window, breaks) {
  let best = 0
  for (const brk of breaks) {
    const at = window.lastIndexOf(brk)
    if (at < 0) continue
    const end = at + 1
    const next = window[end] || ''
    if (brk === '.' && next && !/\s/.test(next)) continue // 1.5 / a.txt
    if ((brk === ',' || brk === ':' || brk === ';') && /\d/.test(next)) continue // 1,000
    if (end > best) best = end
  }
  return best
}

/**
 * Cut at the last sentence break inside the window, unless it is too early.
 * Returns the kept text plus whether the cut landed on a clean boundary — the
 * caller needs that to decide if the "rest omitted" tail is required.
 *
 * Only used for the maxChars truncation, where an early cut would collapse the
 * answer to its first sentence (the historical 654 → 25 char bug).
 */
function cutAtBoundary(text, limit, ratio) {
  if (text.length <= limit) return { text, atBoundary: true }
  const window = text.slice(0, limit)
  const best = lastBreak(window, SEG_BREAKS)
  if (best && best >= limit * ratio) return { text: window.slice(0, best), atBoundary: true }
  return { text: window, atBoundary: false }
}

/**
 * Cut one segment: sentence end (if it keeps half the budget) > clause break >
 * early sentence end > hard cut. Hard cutting in the middle of a word is the
 * last resort, which is what made run-on answers sound chopped.
 */
function cutForSegment(text, limit) {
  if (text.length <= limit) return text
  const window = text.slice(0, limit)
  const sent = lastBreak(window, SEG_BREAKS)
  let cut
  if (sent && sent >= limit * 0.5) {
    cut = sent
  } else {
    const clause = lastBreak(window, CLAUSE_BREAKS)
    if (clause && clause >= limit * 0.25) {
      cut = clause
    } else if (sent) {
      cut = sent
    } else {
      // No punctuation at all in the window: fall back to the last space so
      // English is not chopped mid-word; CJK has no spaces and hard-cuts.
      const space = window.lastIndexOf(' ')
      cut = space >= limit * 0.5 ? space + 1 : limit
    }
  }
  // Carry trailing closing marks along, so the next segment never starts with ”.
  while (cut < text.length && CLOSER_SET.has(text[cut])) cut += 1
  return text.slice(0, cut)
}

/**
 * Split fenced code out of the text. A fence must stay in one piece: split
 * across two requests the opening ``` disappears and the code gets read aloud.
 */
function splitBlocks(text, dropCode) {
  const blocks = []
  let cur = []
  let inCode = false
  const flush = (isCode) => {
    const body = cur.join('\n').trim()
    cur = []
    if (!body) return
    if (isCode && dropCode) return
    blocks.push({ code: isCode, text: body })
  }
  for (const line of String(text || '').split(/\r?\n/)) {
    if (/^\s*```/.test(line)) {
      if (inCode) {
        cur.push(line)
        flush(true)
        inCode = false
      } else {
        flush(false)
        cur.push(line)
        inCode = true
      }
    } else {
      cur.push(line)
    }
  }
  flush(inCode)
  return blocks
}

/**
 * Turn raw text into "sentence paragraphs".
 *
 * - A short unpunctuated line (heading, list item, dialogue) gets a full stop:
 *   a newline alone produces no pause at all, so "第一章 开始" followed by the
 *   body was read as one continuous phrase.
 * - A line that does not end in punctuation and is clearly longer than the
 *   wrapping width is a hard-wrapped line: it is joined back instead of being
 *   punctuated, so a paragraph is not chopped into several sentences.
 */
function normalizeLines(text) {
  const lines = String(text || '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
  if (!lines.length) return []
  const longest = lines.reduce((max, line) => Math.max(max, line.replace(CLOSER_RE, '').length), 0)
  const threshold = Math.max(8, Math.min(BARE_LINE_MAX, Math.floor(longest * 0.6)))
  const endsTerminal = (value) => {
    const bare = String(value).replace(CLOSER_RE, '')
    if (!bare) return false
    const last = bare.slice(-1)
    return SENT_END_SET.has(last) || CLAUSE_END_SET.has(last)
  }
  const out = []
  for (const raw of lines) {
    let line = raw
    const bare = line.replace(CLOSER_RE, '')
    const last = bare.slice(-1)
    if (
      last &&
      !SENT_END_SET.has(last) &&
      !CLAUSE_END_SET.has(last) &&
      !CONTINUATION_ENDS.has(last) &&
      bare.length <= threshold
    ) {
      const term = CJK_RE.test(line) ? '。' : '.'
      const at = line.search(CLOSER_RE)
      line = at >= 0 ? line.slice(0, at) + term + line.slice(at) : line + term
    }
    if (out.length && !endsTerminal(out[out.length - 1])) {
      const prev = out[out.length - 1]
      const a = prev.slice(-1)
      const b = line.slice(0, 1)
      const sep =
        CJK_RE.test(a) || CJK_RE.test(b) || CONTINUATION_ENDS.has(a) || CONTINUATION_ENDS.has(b) ? '' : ' '
      out[out.length - 1] = prev + sep + line
    } else {
      out.push(line)
    }
  }
  return out
}

const KANA_RE = /[\u3040-\u309F\u30A0-\u30FF]/
const HAN_RE = /[\u4E00-\u9FFF\u3400-\u4DBF]/

/** Spoken tail for a truncated read; accepts a string or a per-language map. */
function clipSuffixFor(cfg, text) {
  const raw = cfg.clipSuffix
  if (!raw) return ''
  if (typeof raw === 'string') return raw
  if (typeof raw === 'object') {
    const lang = KANA_RE.test(text) ? 'ja' : HAN_RE.test(text) ? 'zh' : 'en'
    return raw[lang] || raw.default || ''
  }
  return ''
}

/**
 * Split one answer into segments so playback can start almost immediately.
 *
 * Targets are deliberately uneven: a very short first piece (~60 chars ≈ 12 s
 * of speech, ~2 s to make) gets sound flowing, then 120-char pieces follow —
 * kept under the model's own chunk threshold so it never re-splits our text.
 */
export function splitForSpeech(text, cfg = {}) {
  const body = String(text || '').trim()
  if (!body) return []
  const maxChars = Number(cfg.maxChars || 600)
  const firstChars = Math.max(20, Number(cfg.segmentFirstChars || 60))
  const secondChars = Math.max(20, Number(cfg.segmentSecondChars || 120))
  const restChars = Math.max(20, Number(cfg.segmentChars || 120))
  const minChars = Math.max(1, Number(cfg.segmentMinChars || 40))
  const dropCode = cfg.skipCodeBlocks !== false

  const lines = []
  for (const block of splitBlocks(body, dropCode)) {
    if (block.code) lines.push(block.text)
    else lines.push(...normalizeLines(block.text))
  }
  const normalized = lines.join('\n')
  if (!normalized.trim()) return []

  const cut = cutAtBoundary(normalized, maxChars, 0.6)
  const capped = cut.text
  const truncated = capped.length < normalized.length
  const segments =
    capped.length <= firstChars + minChars ? [capped] : splitIntoSegments(capped, firstChars, secondChars, restChars)

  // Whatever got dropped must be announced, or the listener cannot tell a short
  // answer from a cut-off one. clipSuffixMode=always marks every truncation;
  // hard marks only abrupt cuts.
  if (truncated) {
    const always = String(cfg.clipSuffixMode || 'always').toLowerCase() !== 'hard'
    if (cut.atBoundary ? always : true) {
      const suffix = clipSuffixFor(cfg, capped)
      if (suffix && segments.length > 0) segments[segments.length - 1] += suffix
    }
  }
  return segments
}

function splitIntoSegments(capped, firstChars, secondChars, restChars) {
  const segments = []
  let pos = 0
  while (pos < capped.length) {
    const target =
      segments.length === 0 ? firstChars : segments.length === 1 ? secondChars : restChars
    const remaining = capped.length - pos
    if (remaining <= target) {
      segments.push(capped.slice(pos).trim())
      break
    }
    const raw = cutForSegment(capped.slice(pos), target)
    const piece = raw.trim()
    if (piece) segments.push(piece)
    pos += Math.max(raw.length, 1)
  }
  return segments
}

export function apply(ctx, config) {
  const cfg = loadConfig(config)
  const base = `http://${cfg.bridgeHost}:${cfg.bridgePort}`
  const log = (...args) => {
    try {
      ctx.logger?.info?.('[omnivoice-tts]', ...args)
    } catch {
      /* logger shape varies across loads */
    }
  }

  // ---------------------------------------------------------------- state
  let enabled = cfg.enabledByDefault !== false
  try {
    const saved = JSON.parse(readFileSync(cfg.stateFile, 'utf8'))
    if (typeof saved.enabled === 'boolean') enabled = saved.enabled
  } catch {
    /* first run: keep the default */
  }
  const saveState = () => {
    try {
      writeFileSync(cfg.stateFile, JSON.stringify({ enabled }, null, 2), 'utf8')
    } catch (error) {
      log('cannot persist state:', error.message)
    }
  }

  let child = null
  // Monotonic, remount-proof ids: a plugin reload must not rewind the counter,
  // otherwise an open page keeps polling with a `since` above every new id and
  // silently stops playing.
  let lastIssued = 0
  const nextId = () => (lastIssued = Math.max(Date.now(), lastIssued + 1))
  let lastQueuedText = ''
  const utterances = new Map() // id -> { buffer, text, lang, duration, at }
  const seen = new Set() // message ids already handled
  const pendingTurns = new Map() // turn key -> { text, timer }

  // ---------------------------------------------------------------- bridge
  async function health(timeout = 1500) {
    try {
      const res = await request(base + '/health', { timeout })
      return res.status === 200
    } catch {
      return false
    }
  }

  async function startBridge() {
    if (!cfg.autoStartBridge) return false
    if (!cfg.pythonExe || !existsSync(cfg.pythonExe)) {
      log('pythonExe not found, bridge not started:', cfg.pythonExe)
      return false
    }
    log('starting bridge:', cfg.pythonExe, BRIDGE_PATH)
    child = spawn(cfg.pythonExe, [BRIDGE_PATH, '--config', CONFIG_PATH], {
      cwd: HERE,
      stdio: 'ignore',
      windowsHide: true,
    })
    child.on('exit', (code) => {
      log('bridge exited with code', code)
      child = null
    })
    const deadline = Date.now() + Number(cfg.bridgeStartTimeoutMs || 120000)
    while (Date.now() < deadline) {
      if (await health(1000)) return true
      await sleep(400)
    }
    return false
  }

  async function ensureBridge() {
    if (await health()) return true
    return startBridge()
  }

  async function synth(text) {
    if (!(await ensureBridge())) throw new Error('TTS bridge is not reachable')
    const res = await request(base + '/synth', {
      method: 'POST',
      body: JSON.stringify({ text }),
      timeout: 300000,
    })
    if (res.status !== 200) {
      let detail = res.body.toString('utf8').slice(0, 400)
      throw new Error(`bridge returned ${res.status}: ${detail}`)
    }
    return {
      audio: res.body,
      lang: res.headers['x-tts-language'] || '',
      duration: Number(res.headers['x-tts-duration'] || 0),
    }
  }

  /**
   * Normalise the whole answer before it is split (traditional -> simplified +
   * the 多音字 table), because a word cut in half by a segment boundary would
   * never match the table. The work itself lives in the bridge (text_norm.py),
   * so the tables have exactly one implementation; this call is cheap (no GPU).
   * Best effort: an old bridge without /normalize just leaves the text alone.
   */
  async function normalizeText(text) {
    if (cfg.normalizeText === false) return text
    if (!(await ensureBridge())) return text
    try {
      const res = await request(base + '/normalize', {
        method: 'POST',
        body: JSON.stringify({ text }),
        timeout: 15000,
      })
      if (res.status !== 200) return text
      const payload = JSON.parse(res.body.toString('utf8'))
      if (typeof payload.text !== 'string' || !payload.text.trim()) return text
      if (payload.changed) {
        const words = Array.isArray(payload.pron) ? payload.pron.length : 0
        log(`normalised: ${payload.converted || 0} traditional chars, ${words} word(s)`)
      }
      return payload.text
    } catch (error) {
      log('normalize failed:', error.message)
      return text
    }
  }

  // ---------------------------------------------------------------- queue
  // Speech is generated in 2-3 segments instead of one piece: the first short
  // segment starts playing quickly, and the remaining ones are synthesized
  // while it plays. Segments are generated strictly in order so playback never
  // jumps ahead.
  let groupSeq = 0
  let activeGroup = 0

  async function speakText(text, meta = '', source = '') {
    const trimmed = String(text || '').trim()
    if (trimmed.length < Number(cfg.minChars || 2)) return null
    if (trimmed === lastQueuedText) return null // the same answer twice in a row
    lastQueuedText = trimmed

    const segments = splitForSpeech(await normalizeText(trimmed), cfg)
    const group = ++groupSeq
    activeGroup = group // a newer message supersedes anything still being made

    for (let index = 0; index < segments.length; index += 1) {
      if (group !== activeGroup) return null // superseded while synthesizing
      let result
      try {
        result = await synth(segments[index])
      } catch (error) {
        log('synth failed:', error.message)
        return null
      }
      if (group !== activeGroup) return null
      const id = nextId()
      utterances.set(id, {
        buffer: result.audio,
        text: segments[index],
        lang: result.lang,
        duration: result.duration,
        group,
        index,
        total: segments.length,
        source,
        at: Date.now(),
      })
      while (utterances.size > 12) utterances.delete(utterances.keys().next().value)
      log(
        `queued #${id} seg ${index + 1}/${segments.length} ${result.lang} ` +
          `${result.duration.toFixed(2)}s (${meta}${source ? `, ${source}` : ''})`,
      )
    }
    return group
  }

  // ------------------------------------------------- session event watch
  // One turn usually commits several assistant messages (narration steps plus
  // the answer). Reading each one aloud is noisy, so text is accumulated per
  // turn and spoken only after the turn has been quiet for a moment.
  const TURN_QUIET_MS = Number(cfg.turnQuietMs || 2500)

  const sessionKey = (session) => String(session?.id ?? session?.sessionId ?? 'unknown')

  function flushTurn(key) {
    const entry = pendingTurns.get(key)
    if (!entry) return
    pendingTurns.delete(key)
    const text = entry.text.trim()
    if (text) speakText(text, `turn ${key}`, entry.source || '')
  }

  function scheduleTurn(key, entry) {
    if (entry.timer) clearTimeout(entry.timer)
    entry.timer = setTimeout(() => flushTurn(key), TURN_QUIET_MS)
    pendingTurns.set(key, entry)
  }

  const onSessionEvent = (session, event) => {
    try {
      if (!enabled) return
      const type = event?.type
      if (type !== 'assistant/message') return

      const data = event.data || {}
      const message = data.message || event.message
      if (!message) return
      const messageId = message.id || `seq-${event.seq}`
      if (seen.has(messageId)) return

      // Only `text` blocks are spoken: reasoning/thinking blocks never are.
      // speakOnlyFinalAnswer=false also speaks the narration that accompanies
      // tool calls, so the listener can follow progress instead of waiting for
      // the final answer.
      const { text } = extractSpeakable(message, cfg.speakOnlyFinalAnswer !== false)
      if (!text) return
      seen.add(messageId)

      // turnQuietMs <= 0 disables coalescing: speak each message right away.
      if (!(TURN_QUIET_MS > 0)) {
        speakText(text, 'assistant message', sessionKey(session))
        return
      }

      const turnKey = `${sessionKey(session)}:${data.turn ?? '0'}`
      const entry = pendingTurns.get(turnKey) || { text: '', timer: null, source: sessionKey(session) }
      entry.text = entry.text ? `${entry.text}\n${text}` : text
      scheduleTurn(turnKey, entry)
    } catch (error) {
      log('session/event handler failed:', error.message)
    }
  }

  ctx.on('session/event', onSessionEvent)

  // ---------------------------------------------------------------- routes
  ctx.inject(['webServer'], (webCtx) => {
    const register = (routePath, handler, kind = 'exact') =>
      webCtx.effect(() =>
        webCtx.webServer.register({
          kind,
          path: routePath,
          handler,
        }),
      )

    const sendJson = (res, code, payload) => {
      const body = Buffer.from(JSON.stringify(payload), 'utf8')
      res.writeHead(code, {
        'content-type': 'application/json; charset=utf-8',
        'content-length': body.length,
        'cache-control': 'no-store',
      })
      res.end(body)
    }

    const readBody = (req) =>
      new Promise((resolve) => {
        const chunks = []
        req.on('data', (chunk) => chunks.push(chunk))
        req.on('end', () => {
          try {
            resolve(JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}'))
          } catch {
            resolve({})
          }
        })
      })

    register(`${ROUTE_PREFIX}/state`, async (req, res) => {
      const reachable = await health(800)
      sendJson(res, 200, {
        enabled,
        bridgeReachable: reachable,
        pending: utterances.size,
        lastId: lastIssued,
      })
    })

    register(`${ROUTE_PREFIX}/toggle`, async (req, res) => {
      const payload = await readBody(req)
      if (typeof payload.enabled === 'boolean') enabled = payload.enabled
      else enabled = !enabled
      saveState()
      if (enabled) ensureBridge().catch(() => {})
      sendJson(res, 200, { enabled })
    })

    // The client polls this with the last id it played.
    register(`${ROUTE_PREFIX}/next`, (req, res) => {
      const url = new URL(req.url, 'http://127.0.0.1')
      const since = Number(url.searchParams.get('since') || 0)
      const ids = [...utterances.keys()].filter((id) => id > since).sort((a, b) => a - b)
      if (ids.length === 0) {
        sendJson(res, 200, { id: 0 })
        return
      }
      const id = ids[0]
      const item = utterances.get(id)
      sendJson(res, 200, {
        id,
        url: `${ROUTE_PREFIX}/audio/${id}`,
        language: item.lang,
        duration: Number(item.duration.toFixed(2)),
        chars: item.text.length,
        // Which channel produced it; the browser preempts only within one.
        source: item.source || '',
        // Segments of one answer share a group and play in order; a newer
        // group supersedes the old one.
        group: item.group || 0,
        index: item.index || 0,
        total: item.total || 1,
      })
    })

    register(`${ROUTE_PREFIX}/audio`, (req, res) => {
      // Prefix route: `/omnivoice-tts/audio/<id>` (prefix matching appends '/')
      const match = /\/audio\/(\d+)/.exec(req.url || '')
      const item = match ? utterances.get(Number(match[1])) : null
      if (!item) {
        res.writeHead(404)
        res.end('not found')
        return
      }
      res.writeHead(200, {
        'content-type': 'audio/wav',
        'content-length': item.buffer.length,
        'cache-control': 'no-store',
      })
      res.end(item.buffer)
    }, 'prefix')

    // Manual trigger, handy for testing the pipeline from a shell.
    register(`${ROUTE_PREFIX}/speak`, async (req, res) => {
      const payload = await readBody(req)
      const group = await speakText(payload.text || '', 'manual', payload.source || '')
      sendJson(res, 200, { id: group || 0, group: group || 0 })
    })

    log('routes registered under', ROUTE_PREFIX)
  })

  // Warm the model in the background when speech is on at boot, so the first
  // answer is not delayed by a 7 s load.
  if (enabled) ensureBridge().catch(() => {})

  ctx.effect(() => () => {
    for (const entry of pendingTurns.values()) {
      if (entry.timer) clearTimeout(entry.timer)
    }
    pendingTurns.clear()
    if (child) {
      try {
        child.kill()
      } catch {
        /* already gone */
      }
      child = null
    }
  })
}

export const name = 'omnivoice-tts'
