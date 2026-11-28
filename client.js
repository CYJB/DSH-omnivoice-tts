/**
 * OmniVoice TTS — browser half.
 *
 * Draws a speaker toggle in the composer dock and plays whatever the host half
 * has queued. All state lives behind the host's same-origin
 * /omnivoice-tts/* routes, so this module needs no session access.
 */
window.__ModuleLoader__.load({
  id: 'omnivoice-tts',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    const API = '/omnivoice-tts'
    const POLL_MS = 1500

    const isZh = () => String(navigator.language || '').toLowerCase().startsWith('zh')
    const TEXT = {
      on: isZh() ? '离开自动朗读（点击关闭）' : 'Reading answers aloud (click to turn off)',
      off: isZh() ? '静音（点击开启朗读）' : 'Muted (click to read answers aloud)',
      busy: isZh() ? '合成中…' : 'Synthesizing…',
      down: isZh() ? '语音服务未连接' : 'TTS bridge not connected',
      playing: isZh() ? '正在朗读…' : 'Speaking…',
    }

    function SpeakerIcon({ enabled, active }) {
      const stroke = 'currentColor'
      return h(
        'svg',
        {
          viewBox: '0 0 24 24',
          width: 16,
          height: 16,
          fill: 'none',
          stroke,
          strokeWidth: 1.7,
          strokeLinecap: 'round',
          strokeLinejoin: 'round',
          'aria-hidden': true,
          style: { display: 'block', opacity: active ? 1 : 0.85 },
        },
        // speaker body
        h('path', { d: 'M4 9.5v5h3.2L12 18V6L7.2 9.5H4z' }),
        enabled
          ? h('path', { d: 'M15.5 9a4 4 0 0 1 0 6' })
          : h('path', { d: 'M15.5 9.5l4 5m0-5l-4 5' }),
        active ? h('path', { d: 'M18 7.5a7 7 0 0 1 0 9' }) : null,
      )
    }

    function SpeakerToggle() {
      const [enabled, setEnabled] = React.useState(false)
      const [reachable, setReachable] = React.useState(true)
      const [playing, setPlaying] = React.useState(false)
      const [pending, setPending] = React.useState(0)

      const audioRef = React.useRef(null)
      const blobUrlRef = React.useRef(null)
      const sinceRef = React.useRef(0)
      const queueRef = React.useRef([])
      const enabledRef = React.useRef(false)
      const playingRef = React.useRef(false)
      const playingSourceRef = React.useRef('')
      const playingGroupRef = React.useRef(0)
      const emptyPollsRef = React.useRef(0)

      enabledRef.current = enabled

      // One <audio> element per mount; disposed on unmount.
      React.useEffect(() => {
        const el = new Audio()
        el.preload = 'auto'
        el.addEventListener('playing', () => {
          playingRef.current = true
          setPlaying(true)
        })
        const done = () => {
          playingRef.current = false
          setPlaying(false)
          pump()
        }
        el.addEventListener('ended', done)
        el.addEventListener('error', done)
        audioRef.current = el
        return () => {
          el.pause()
          el.removeAttribute('src')
          audioRef.current = null
          if (blobUrlRef.current) {
            URL.revokeObjectURL(blobUrlRef.current)
            blobUrlRef.current = null
          }
        }
      }, [])

      const pump = React.useCallback(() => {
        const el = audioRef.current
        if (!el || playingRef.current) return
        const next = queueRef.current.shift()
        setPending(queueRef.current.length)
        if (!next || !next.url) return
        if (!enabledRef.current) return

        // Buffer the whole clip into a blob before playing. Streaming a WAV
        // straight from a keep-alive HTTP response can be cut short by the
        // browser's media stack; a blob URL always plays to the end.
        fetch(next.url, { cache: 'no-store' })
          .then((r) => (r.ok ? r.blob() : Promise.reject(new Error(`HTTP ${r.status}`))))
          .then((blob) => {
            const current = audioRef.current
            if (!current) return
            if (blobUrlRef.current) URL.revokeObjectURL(blobUrlRef.current)
            blobUrlRef.current = URL.createObjectURL(blob)
            playingRef.current = true
            playingSourceRef.current = next.source || ''
            playingGroupRef.current = next.group || 0
            setPlaying(true)
            current.src = blobUrlRef.current
            current.play().catch(() => {
              // Autoplay policy: browsers may block until a user gesture.
              playingRef.current = false
              setPlaying(false)
            })
          })
          .catch(() => {
            playingRef.current = false
            setPlaying(false)
            pump()
          })
      }, [])

      // Stop whatever is playing and drop everything queued from that channel.
      const preempt = React.useCallback(() => {
        const el = audioRef.current
        queueRef.current = []
        setPending(0)
        if (!el) return
        el.pause()
        playingRef.current = false
        playingSourceRef.current = ''
        playingGroupRef.current = 0
        setPlaying(false)
      }, [])

      // Initial state
      React.useEffect(() => {
        let cancelled = false
        fetch(`${API}/state`)
          .then((r) => r.json())
          .then((s) => {
            if (cancelled) return
            setEnabled(Boolean(s.enabled))
            setReachable(Boolean(s.bridgeReachable))
            sinceRef.current = Number(s.lastId || 0)
          })
          .catch(() => setReachable(false))
        return () => {
          cancelled = true
        }
      }, [])

      // Poll for newly synthesized answers
      React.useEffect(() => {
        const timer = setInterval(async () => {
          if (!enabledRef.current) return
          try {
            const res = await fetch(`${API}/next?since=${sinceRef.current}`, { cache: 'no-store' })
            if (!res.ok) return
            const item = await res.json()
            setReachable(true)
            if (!item || !item.id) {
              // Self-heal: if the host plugin was remounted, its ids restart and
              // our `since` would sit above every new id — playback would stop
              // silently. Re-read the host's cursor every ~10 empty polls.
              emptyPollsRef.current += 1
              if (emptyPollsRef.current % 10 === 0) {
                const st = await fetch(`${API}/state`, { cache: 'no-store' })
                if (st.ok) {
                  const s = await st.json()
                  const hostLast = Number(s.lastId || 0)
                  if (hostLast < sinceRef.current) sinceRef.current = hostLast
                }
              }
              return
            }
            emptyPollsRef.current = 0
            sinceRef.current = item.id
            // `source` tells one channel from another (main session vs a
            // subagent or another session); `group` ties the 2-3 segments of
            // one answer together so they play in order instead of preempting
            // each other.
            const incoming = { url: item.url, source: item.source || '', group: item.group || 0 }
            const currentSource = playingSourceRef.current
            const differentChannel =
              playingRef.current && incoming.source && currentSource && incoming.source !== currentSource
            const sameGroup = Boolean(incoming.group) && incoming.group === playingGroupRef.current

            if (differentChannel) {
              // Another channel must not cut into the one already speaking;
              // it waits its turn instead.
              queueRef.current.push(incoming)
              setPending(queueRef.current.length)
            } else if (sameGroup) {
              // Next segment of the same answer: queue it, never interrupt.
              queueRef.current.push(incoming)
              setPending(queueRef.current.length)
              pump()
            } else {
              // A newer answer: the newest line wins immediately.
              if (playingRef.current) preempt()
              queueRef.current.push(incoming)
              setPending(queueRef.current.length)
              pump()
            }
          } catch {
            setReachable(false)
          }
        }, POLL_MS)
        return () => clearInterval(timer)
      }, [pump, preempt])

      const toggle = React.useCallback(async () => {
        const next = !enabledRef.current
        setEnabled(next)
        enabledRef.current = next
        if (!next) {
          queueRef.current = []
          setPending(0)
          const el = audioRef.current
          if (el) {
            el.pause()
            playingRef.current = false
            setPlaying(false)
          }
        }
        // A click is a user gesture, so this is the right moment to allow sound.
        try {
          await fetch(`${API}/toggle`, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ enabled: next }),
          })
        } catch {
          setReachable(false)
        }
      }, [])

      const title = !reachable
        ? TEXT.down
        : playing
          ? TEXT.playing
          : pending > 0
            ? TEXT.busy
            : enabled
              ? TEXT.on
              : TEXT.off

      return h(
        'button',
        {
          type: 'button',
          onClick: toggle,
          title,
          'aria-label': title,
          'aria-pressed': enabled,
          'data-omnivoice-tts': enabled ? 'on' : 'off',
          style: {
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 4,
            width: 30,
            height: 30,
            padding: 0,
            border: '1px solid currentColor',
            borderRadius: 8,
            background: 'transparent',
            color: 'inherit',
            cursor: 'pointer',
            opacity: enabled ? 0.95 : 0.5,
            transition: 'opacity .15s ease',
            outline: playing ? '2px solid currentColor' : 'none',
            outlineOffset: 1,
          },
        },
        h(SpeakerIcon, { enabled, active: playing || pending > 0 }),
      )
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.slots.inject('conversation.composer.dock', () =>
          ctx.slots.register(
            {
              name: 'conversation.composer.dock',
              id: 'omnivoice-tts',
              order: 5,
            },
            SpeakerToggle,
          ),
        )
      },
    }
  },
})
