/**
 * Load index.js with a stub host context and drive the real pipeline:
 * session event -> normalise (live bridge) -> split -> synth -> queue -> /next.
 *
 * This is what a DSH restart would exercise, without restarting the GUI.
 */
import { apply, splitForSpeech } from './index.js'

const logs = []
const routes = []
const listeners = new Map()

const ctx = {
  logger: { info: (...args) => { logs.push(args.join(' ')); console.log('[log]', ...args) } },
  on: (name, fn) => {
    if (!listeners.has(name)) listeners.set(name, [])
    listeners.get(name).push(fn)
  },
  inject: (deps, fn) =>
    fn({
      effect: (f) => { f(); return () => {} },
      webServer: {
        register: (route) => {
          routes.push(route)
          return () => {}
        },
      },
    }),
  effect: (fn) => { fn(); return () => {} },
}

apply(ctx, {})

const route = (pathPrefix) => routes.find((r) => r.path.startsWith(pathPrefix))

function fakeRes() {
  const res = {
    statusCode: 0,
    headers: null,
    body: null,
    writeHead(code, headers) { this.statusCode = code; this.headers = headers },
    end(body) { this.body = body ?? null },
  }
  return res
}

async function call(path, { method = 'GET', body = null } = {}) {
  const pathname = path.split('?')[0]
  const match = routes.find((r) =>
    r.kind === 'prefix'
      ? pathname === r.path || pathname.startsWith(r.path + '/')
      : pathname === r.path,
  )
  if (!match) throw new Error(`no route for ${path} (have ${routes.map((r) => r.path).join(', ')})`)
  const req = { url: path, method, on() {}, }
  if (body !== null) {
    // readBody listens via req.on('data'/'end')
    const chunk = Buffer.from(JSON.stringify(body), 'utf8')
    req.on = (event, fn) => {
      if (event === 'data') fn(chunk)
      if (event === 'end') fn()
    }
  }
  const res = fakeRes()
  await match.handler(req, res)
  if (res.statusCode === 0) throw new Error(`route ${path} never answered`)
  const text = res.body ? Buffer.from(res.body).toString('utf8') : ''
  let json = null
  try { json = JSON.parse(text) } catch { /* wav */ }
  return { status: res.statusCode, headers: res.headers, json, raw: res.body }
}

const failures = []
const check = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want)
  console.log(`${name.padEnd(52)} ${ok ? 'ok' : `FAIL got=${JSON.stringify(got)} want=${JSON.stringify(want)}`}`)
  if (!ok) failures.push(name)
}

// 1. the toggle/state routes still answer
const state = await call('/omnivoice-tts/state')
check('GET /state', state.status, 200)
check('GET /state enabled', state.json.enabled, true)

// 2. a traditional answer goes through the whole pipeline
const message = {
  id: 'msg-traditional-1',
  content: [
    { type: 'text', text: '他去年在銀行存了一大筆錢，這批貨物打折出售，他嚴重折本了，再也經不起折騰了。' },
  ],
}
for (const fn of listeners.get('session/event') || []) {
  await fn({ id: 'sess-test' }, { type: 'assistant/message', data: { message, turn: '1' }, seq: 1, message })
}
// speakText is async and not awaited by the handler; give it time to synthesise.
const deadline = Date.now() + 120000
let first = null
while (Date.now() < deadline) {
  const next = await call('/omnivoice-tts/next?since=0')
  if (next.json.id) { first = next.json; break }
  await new Promise((r) => setTimeout(r, 400))
}
check('queued an entry', Boolean(first), true)
if (first) {
  check('entry language', first.language, 'zh')
  const audio = await call(`/omnivoice-tts/audio/${first.id}`)
  check('audio is wav', audio.raw.slice(0, 4).toString('ascii'), 'RIFF')
  console.log(`   chars=${first.chars} duration=${first.duration}s source=${first.source} group=${first.group}`)
}
check('normalisation was logged', logs.some((line) => line.includes('normalised:')), true)

// 3. splitForSpeech still behaves (no normalisation needed for plain ASCII)
check('splitForSpeech short text', splitForSpeech('Hello there.', {}), ['Hello there.'])

console.log(failures.length ? `FAILURES: ${failures.join(', ')}` : 'ALL OK (0 failure(s))')
process.exit(failures.length ? 1 : 0)
