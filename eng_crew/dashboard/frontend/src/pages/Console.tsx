import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { getProjects } from '../api/client'
import type { Project } from '../api/client'

// ── Types — the Console API (eng_crew/dashboard/routers/console.py) ──────────

interface ConsoleSettings {
  enabled: boolean
  model: string
  effort: string
  session_cap_usd: number
  permission_timeout_seconds: number
}

interface SessionInfo {
  id: string
  project_path: string
  project_name: string
  created_at: string
  state: 'idle' | 'running'
  turns: number
  total_cost_usd: number
  session_cap_usd: number
  cap_reached: boolean
}

interface Preview {
  command?: string
  description?: string
  path?: string
  diff?: string
  new_file?: boolean
  url?: string
  query?: string
  pattern?: string
  /** eng-crew's own tools: what the call does, a note on its cost, its arguments. */
  action?: string
  note?: string
  fields?: { label: string; value: string }[]
}

/** One transcript entry. `kind` decides which of the other fields are set. */
interface ConsoleEvent {
  seq: number
  kind: 'user' | 'system' | 'text' | 'tool_call' | 'tool_result' | 'permission'
    | 'permission_decision' | 'turn_end' | 'notice' | 'state'
  at: string
  text?: string
  model?: string
  tool_use_id?: string
  name?: string
  input?: Record<string, unknown>
  content?: string
  is_error?: boolean
  request_id?: string
  tool?: string
  preview?: Preview
  always_label?: string | null
  always_note?: string | null
  timeout_seconds?: number
  decision?: 'allow' | 'deny'
  scope?: 'once' | 'session'
  folder?: string
  by?: string
  reason?: string
  cost_usd?: number
  total_cost_usd?: number
  outcome?: string
  message?: string
  level?: string
  state?: 'idle' | 'running'
}

interface LogEntry {
  at: string
  session_id: string
  project: string
  tool: string
  summary: string
  decision: 'allow' | 'deny'
  scope: 'once' | 'session'
  folder?: string
  by: string
  reason: string
}

// ── Formatting — people read labels, not enum values ───────────────────────────

const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 2 })
const money = (n: number | undefined) => {
  const v = n ?? 0
  return v > 0 && v < 0.01 ? '<$0.01' : usd.format(v)
}
const clock = (iso: string) => {
  const d = new Date(iso)
  return isNaN(d.getTime()) ? '' : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}
const dateTime = (iso: string) => {
  const d = new Date(iso)
  return isNaN(d.getTime()) ? '' : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}
const modelLabel = (id: string) => {
  const m = /^claude-(opus|sonnet|haiku|fable)-(\d+)-(\d+)/i.exec(id || '')
  return m ? `Claude ${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2]}.${m[3]}` : (id || 'Claude')
}
const EFFORT_LABEL: Record<string, string> = { low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Maximum' }
const BY_LABEL: Record<string, string> = {
  user: 'You',
  timeout: 'No answer in time',
  session_rule: 'Session rule',
  interrupt: 'Interrupted',
  ended: 'Turn ended',
  cancelled: 'Withdrawn by Claude',
  policy: 'eng-crew policy',
}
const OUTCOME_LABEL: Record<string, string> = {
  done: 'Turn finished',
  interrupted: 'Turn interrupted',
  cap: 'Stopped at the spend cap',
  turn_limit: 'Stopped at the turn limit',
  error: 'Turn ended with an error',
}

function toolHeadline(tool: string, p: Preview): string {
  const t = tool.toLowerCase()
  if (t === 'bash' || t === 'powershell' || p.command !== undefined) return 'Claude wants to run a command'
  if (t === 'write') return p.new_file ? 'Claude wants to create a file' : 'Claude wants to overwrite a file'
  if (t === 'edit' || t === 'multiedit' || t === 'notebookedit') return 'Claude wants to edit a file'
  if (t === 'webfetch') return 'Claude wants to fetch a web page'
  if (t === 'websearch') return 'Claude wants to search the web'
  if (p.action) return `Claude wants to: ${p.action}`
  if (t.startsWith('mcp__')) return 'Claude wants to use an MCP tool'
  return `Claude wants to use ${tool}`
}

function toolTarget(name: string, input?: Record<string, unknown>): string {
  if (!input) return ''
  const v = input.command ?? input.file_path ?? input.notebook_path ?? input.url ?? input.query ?? input.pattern ?? input.description ?? ''
  return String(v)
}

const LAST_SESSION_KEY = 'eng-crew.console.session'

async function call<T>(url: string, init?: RequestInit): Promise<{ ok: boolean; status: number; data: T }> {
  const res = await fetch(url, init)
  let data: unknown = {}
  try { data = await res.json() } catch { /* empty body */ }
  return { ok: res.ok, status: res.status, data: data as T }
}
const post = (url: string, body?: unknown) =>
  call<Record<string, unknown>>(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })

// ── Shared bits ─────────────────────────────────────────────────────────────────

const btn = 'inline-flex items-center justify-center gap-1.5 rounded-lg px-3.5 py-2 text-sm font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-400 focus-visible:ring-offset-2 focus-visible:ring-offset-[#0f1117] disabled:opacity-40 disabled:cursor-not-allowed'
const btnPrimary = `${btn} bg-violet-600 text-white hover:bg-violet-500 active:bg-violet-700`
const btnQuiet = `${btn} bg-white/5 text-gray-200 hover:bg-white/10 active:bg-white/15 border border-white/10`
const btnDanger = `${btn} bg-red-500/15 text-red-200 hover:bg-red-500/25 active:bg-red-500/30 border border-red-500/30`
const field = 'w-full bg-[#0f1117] border border-white/10 rounded-lg px-3 py-2.5 text-sm text-gray-100 placeholder:text-gray-500 focus:outline-none focus-visible:border-violet-500 focus-visible:ring-1 focus-visible:ring-violet-500 disabled:opacity-50'

function DiffView({ diff }: { diff: string }) {
  const lines = diff.replace(/\n$/, '').split('\n')
  return (
    <pre className='overflow-x-auto rounded-lg bg-[#0b0d13] border border-white/5 text-xs leading-relaxed font-mono py-2 max-h-80'>
      {lines.map((line, i) => {
        const cls = line.startsWith('+++') || line.startsWith('---')
          ? 'text-gray-500'
          : line.startsWith('+') ? 'bg-emerald-500/10 text-emerald-300'
          : line.startsWith('-') ? 'bg-red-500/10 text-red-300'
          : line.startsWith('@@') ? 'text-sky-300/80'
          : 'text-gray-400'
        return <div key={i} className={`px-3 whitespace-pre ${cls}`}>{line || ' '}</div>
      })}
    </pre>
  )
}

function Countdown({ at, seconds }: { at: string; seconds: number }) {
  const deadline = useMemo(() => new Date(at).getTime() + seconds * 1000, [at, seconds])
  const [now, setNow] = useState(Date.now())
  useEffect(() => {
    const iv = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(iv)
  }, [])
  const left = Math.max(0, Math.round((deadline - now) / 1000))
  const mm = Math.floor(left / 60)
  const ss = String(left % 60).padStart(2, '0')
  return <span>Denied automatically in {mm}:{ss} if you do not answer.</span>
}

// ── Permission card ─────────────────────────────────────────────────────────────

function PermissionCard({ event, decision, onDecide }: {
  event: ConsoleEvent
  decision?: ConsoleEvent
  onDecide: (requestId: string, decision: 'allow' | 'always' | 'deny', reason: string) => Promise<void>
}) {
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const tool = event.tool ?? 'tool'
  const p = event.preview ?? {}
  const pending = !decision
  const reasonId = `deny-reason-${event.request_id}`

  const answer = async (d: 'allow' | 'always' | 'deny') => {
    setBusy(true)
    try { await onDecide(event.request_id!, d, d === 'deny' ? reason : '') } finally { setBusy(false) }
  }

  return (
    <section
      aria-label={`Permission request: ${tool}`}
      className={
        'rounded-xl border p-4 space-y-3 shadow-lg shadow-black/20 ' +
        (pending ? 'bg-amber-500/[0.07] border-amber-400/40' : 'bg-[#161927] border-white/10')
      }
    >
      <header className='flex flex-wrap items-start justify-between gap-2'>
        <div>
          <p className='text-[11px] font-semibold uppercase tracking-wider text-amber-300/90'>Permission needed · {tool}</p>
          <h3 className='text-sm font-semibold text-white mt-0.5'>{toolHeadline(tool, p)}</h3>
        </div>
        <time className='text-xs text-gray-500' dateTime={event.at}>{clock(event.at)}</time>
      </header>

      {p.command !== undefined && (
        <div>
          {p.description && <p className='text-xs text-gray-400 mb-1.5'>{p.description}</p>}
          <pre className='overflow-x-auto rounded-lg bg-[#0b0d13] border border-white/5 px-3 py-2 text-xs font-mono text-gray-100 whitespace-pre-wrap break-all'>{p.command}</pre>
        </div>
      )}
      {p.path && (
        <p className='text-xs text-gray-300'>
          <span className='text-gray-500'>File </span>
          <code className='font-mono text-gray-100 break-all'>{p.path}</code>
          {p.new_file && <span className='ml-2 rounded bg-emerald-500/15 text-emerald-300 px-1.5 py-0.5 text-[10px] font-semibold'>New file</span>}
        </p>
      )}
      {p.diff ? <DiffView diff={p.diff} /> : null}
      {p.action && (
        <div className='space-y-2'>
          <p className='text-[11px] font-semibold uppercase tracking-wider text-violet-300/90'>eng-crew action</p>
          {p.fields && p.fields.length > 0 && (
            <dl className='grid gap-x-4 gap-y-1.5 sm:grid-cols-[9rem_1fr] rounded-lg bg-[#0b0d13] border border-white/5 px-3 py-2.5 text-xs'>
              {p.fields.map(f => (
                <div key={f.label} className='contents'>
                  <dt className='text-gray-500'>{f.label}</dt>
                  <dd className='text-gray-100 whitespace-pre-wrap break-words min-w-0'>{f.value}</dd>
                </div>
              ))}
            </dl>
          )}
          {p.note && <p className='text-xs text-gray-300 leading-relaxed'>{p.note}</p>}
        </div>
      )}
      {(p.url || p.query) && (
        <p className='text-xs text-gray-300 break-all'><span className='text-gray-500'>{p.url ? 'Address ' : 'Search '}</span><code className='font-mono text-gray-100'>{p.url || p.query}</code></p>
      )}
      <details className='group'>
        <summary className='cursor-pointer text-xs text-gray-400 hover:text-gray-200 focus:outline-none focus-visible:text-violet-300'>Full input</summary>
        <pre className='mt-2 overflow-x-auto rounded-lg bg-[#0b0d13] border border-white/5 px-3 py-2 text-xs font-mono text-gray-300 max-h-72'>{JSON.stringify(event.input ?? {}, null, 2)}</pre>
      </details>

      {pending ? (
        <div className='space-y-3 border-t border-white/10 pt-3'>
          <div>
            <label htmlFor={reasonId} className='block text-xs font-medium text-gray-300 mb-1'>Reason for a denial <span className='text-gray-500 font-normal'>(optional — Claude reads it)</span></label>
            <input id={reasonId} value={reason} onChange={e => setReason(e.target.value)} disabled={busy}
              placeholder='e.g. use the make target instead' className={field} />
          </div>
          <div className='flex flex-wrap gap-2'>
            <button onClick={() => answer('allow')} disabled={busy} className={btnPrimary}>Allow once</button>
            {event.always_label && (
              <button onClick={() => answer('always')} disabled={busy} className={btnQuiet}>{event.always_label}</button>
            )}
            <button onClick={() => answer('deny')} disabled={busy} className={btnDanger}>Deny</button>
          </div>
          {!event.always_label && (
            <p className='text-xs text-gray-400'>
              {event.always_note ?? '“Always allow” is not offered here: this command can run other code, or part of it could not be checked, so each call asks.'}
            </p>
          )}
          {event.timeout_seconds ? <p className='text-xs text-amber-200/80'><Countdown at={event.at} seconds={event.timeout_seconds} /></p> : null}
        </div>
      ) : (
        <p className={'text-xs font-medium ' + (decision!.decision === 'allow' ? 'text-emerald-300' : 'text-red-300')}>
          {decision!.decision === 'allow'
            ? (decision!.scope === 'session'
              ? (decision!.folder ? `Allowed in ${decision!.folder} for the rest of this session` : 'Allowed for the rest of this session')
              : 'Allowed once')
            : 'Denied'}
          <span className='text-gray-500 font-normal'> · {BY_LABEL[decision!.by ?? ''] ?? 'Unknown'} · {clock(decision!.at)}</span>
          {decision!.reason && decision!.by !== 'session_rule' && <span className='block text-gray-400 font-normal mt-1'>“{decision!.reason}”</span>}
        </p>
      )}
    </section>
  )
}

// ── Tool call, with its result folded in ──────────────────────────────────────

function ToolCall({ call, result }: { call: ConsoleEvent; result?: ConsoleEvent }) {
  const target = toolTarget(call.name ?? '', call.input)
  const status = !result ? 'Running' : result.is_error ? 'Error' : 'Done'
  const tone = !result ? 'text-sky-300 bg-sky-500/10' : result.is_error ? 'text-red-300 bg-red-500/10' : 'text-emerald-300 bg-emerald-500/10'
  return (
    <details className='rounded-lg bg-[#161927] border border-white/5 shadow-sm shadow-black/20'>
      <summary className='flex items-center gap-2 px-3 py-2 cursor-pointer text-xs focus:outline-none focus-visible:ring-1 focus-visible:ring-violet-500 rounded-lg'>
        <span className='font-semibold text-gray-200 shrink-0'>{call.name}</span>
        <code className='font-mono text-gray-400 truncate min-w-0 flex-1'>{target}</code>
        <span className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold ${tone}`}>{status}</span>
      </summary>
      <div className='px-3 pb-3 space-y-2'>
        <pre className='overflow-x-auto rounded bg-[#0b0d13] px-3 py-2 text-xs font-mono text-gray-300 max-h-60'>{JSON.stringify(call.input ?? {}, null, 2)}</pre>
        {result && (
          <pre className={'overflow-x-auto rounded bg-[#0b0d13] px-3 py-2 text-xs font-mono max-h-80 whitespace-pre-wrap break-words ' + (result.is_error ? 'text-red-300' : 'text-gray-300')}>
            {result.content || '(no output)'}
          </pre>
        )}
      </div>
    </details>
  )
}

// ── Transcript ─────────────────────────────────────────────────────────────────

function Transcript({ events, onDecide }: {
  events: ConsoleEvent[]
  onDecide: (requestId: string, decision: 'allow' | 'always' | 'deny', reason: string) => Promise<void>
}) {
  const results = useMemo(() => {
    const m = new Map<string, ConsoleEvent>()
    events.forEach(e => { if (e.kind === 'tool_result' && e.tool_use_id) m.set(e.tool_use_id, e) })
    return m
  }, [events])
  const decisions = useMemo(() => {
    const m = new Map<string, ConsoleEvent>()
    events.forEach(e => { if (e.kind === 'permission_decision' && e.request_id) m.set(e.request_id, e) })
    return m
  }, [events])
  const callIds = useMemo(() => new Set(events.filter(e => e.kind === 'tool_call').map(e => e.tool_use_id)), [events])

  return (
    <ol className='space-y-3' aria-live='polite'>
      {events.map(e => {
        switch (e.kind) {
          case 'user':
            return (
              <li key={e.seq} className='flex justify-end'>
                <div className='max-w-[85%] rounded-2xl rounded-br-sm bg-violet-600 text-white px-4 py-2.5 text-sm whitespace-pre-wrap leading-relaxed shadow-md shadow-violet-900/30'>{e.text}</div>
              </li>
            )
          case 'text':
            return (
              <li key={e.seq} className='flex justify-start'>
                <div className='max-w-[85%] rounded-2xl rounded-bl-sm bg-[#161927] border border-white/5 text-gray-100 px-4 py-2.5 text-sm whitespace-pre-wrap leading-relaxed shadow-sm shadow-black/20'>{e.text}</div>
              </li>
            )
          case 'system':
            return <li key={e.seq} className='text-center text-xs text-gray-500'>Session under way · {modelLabel(e.model ?? '')}</li>
          case 'tool_call':
            return <li key={e.seq}><ToolCall call={e} result={results.get(e.tool_use_id ?? '')} /></li>
          case 'tool_result':
            return callIds.has(e.tool_use_id) ? null : (
              <li key={e.seq}><pre className='rounded-lg bg-[#161927] border border-white/5 px-3 py-2 text-xs font-mono text-gray-300 whitespace-pre-wrap max-h-60 overflow-auto'>{e.content}</pre></li>
            )
          case 'permission':
            return <li key={e.seq}><PermissionCard event={e} decision={decisions.get(e.request_id ?? '')} onDecide={onDecide} /></li>
          case 'permission_decision':
            return e.by === 'session_rule' ? (
              <li key={e.seq} className='text-xs text-emerald-300/80 pl-1'>✓ {e.tool} allowed by this session’s “always allow” rule{e.folder ? ' for the project folder' : ''}</li>
            ) : null
          case 'turn_end':
            return (
              <li key={e.seq} className='flex items-center gap-3 py-1' role='separator'>
                <span className='h-px flex-1 bg-white/10' />
                <span className={'text-xs ' + (e.outcome === 'done' ? 'text-gray-400' : 'text-amber-300')}>
                  {OUTCOME_LABEL[e.outcome ?? ''] ?? 'Turn over'} · cost <strong className='font-semibold text-gray-200'>{money(e.cost_usd)}</strong> · session <strong className='font-semibold text-gray-200'>{money(e.total_cost_usd)}</strong>
                  {e.message && e.outcome !== 'done' && e.outcome !== 'interrupted' ? <span className='block text-center text-gray-500 mt-0.5'>{e.message}</span> : null}
                </span>
                <span className='h-px flex-1 bg-white/10' />
              </li>
            )
          case 'notice':
            return (
              <li key={e.seq} className={'text-xs text-center ' + (e.level === 'error' ? 'text-red-300' : 'text-gray-400')}>{e.text}</li>
            )
          default:
            return null
        }
      })}
    </ol>
  )
}

// ── Permission log ─────────────────────────────────────────────────────────────

function PermissionLog() {
  const [entries, setEntries] = useState<LogEntry[] | null>(null)
  const [error, setError] = useState('')
  const load = useCallback(() => {
    setError('')
    call<{ entries: LogEntry[]; error?: string }>('/api/console/permission-log')
      .then(r => { if (!r.ok) throw new Error(r.data.error ?? `The log did not load (${r.status}).`); setEntries(r.data.entries) })
      .catch(e => setError(String(e.message ?? e)))
  }, [])
  useEffect(() => { load() }, [load])

  if (error) return (
    <div role='alert' className='rounded-xl bg-red-500/10 border border-red-500/30 px-4 py-3 text-sm text-red-200 flex items-center justify-between gap-3'>
      {error}<button onClick={load} className={btnQuiet}>Try again</button>
    </div>
  )
  if (!entries) return (
    <div className='space-y-2' aria-busy='true' aria-label='Loading the permission log'>
      {[0, 1, 2].map(i => <div key={i} className='h-14 rounded-lg bg-white/5 animate-pulse' />)}
    </div>
  )
  if (!entries.length) return (
    <div className='rounded-xl border border-dashed border-white/10 px-6 py-12 text-center'>
      <p className='text-sm font-medium text-gray-200'>No permission decisions yet</p>
      <p className='text-xs text-gray-500 mt-1'>Each time Claude asks to use a tool, your answer — or the timeout’s — is recorded here.</p>
    </div>
  )
  return (
    <div className='space-y-2'>
      <div className='flex justify-end'><button onClick={load} className={btnQuiet}>Refresh</button></div>
      <ul className='divide-y divide-white/5 rounded-xl bg-[#161927] border border-white/5 shadow-sm shadow-black/20'>
        {entries.map((e, i) => (
          <li key={i} className='px-4 py-3 grid gap-1 sm:grid-cols-[8rem_1fr_auto] sm:gap-4 sm:items-start'>
            <div className='text-xs text-gray-400'>
              <time dateTime={e.at}>{dateTime(e.at)}</time>
              <p className='text-gray-500 truncate'>{e.project}</p>
            </div>
            <div className='min-w-0'>
              <p className='text-sm font-medium text-gray-100'>{e.tool}</p>
              <p className='text-xs font-mono text-gray-400 break-all'>{e.summary}</p>
              {e.folder && <p className='text-xs text-gray-500 mt-0.5 break-all'>Project folder: <span className='font-mono text-gray-400'>{e.folder}</span></p>}
              {e.reason && <p className='text-xs text-gray-500 mt-0.5'>“{e.reason}”</p>}
            </div>
            <div className='flex sm:flex-col sm:items-end gap-2 sm:gap-1'>
              <span className={'rounded px-2 py-0.5 text-[11px] font-semibold ' + (e.decision === 'allow' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-red-500/15 text-red-300')}>
                {e.decision === 'allow' ? (e.scope === 'session' ? 'Allowed · session' : 'Allowed once') : 'Denied'}
              </span>
              <span className='text-xs text-gray-500'>{BY_LABEL[e.by] ?? 'Unknown'}</span>
            </div>
          </li>
        ))}
      </ul>
    </div>
  )
}

// ── Page ───────────────────────────────────────────────────────────────────────

export default function Console() {
  const [settings, setSettings] = useState<ConsoleSettings | null>(null)
  const [status, setStatus] = useState<'loading' | 'off' | 'on' | 'error'>('loading')
  const [offHint, setOffHint] = useState('')
  const [projects, setProjects] = useState<Project[]>([])
  const [projectId, setProjectId] = useState('')
  const [sessions, setSessions] = useState<SessionInfo[]>([])
  const [session, setSession] = useState<SessionInfo | null>(null)
  const [events, setEvents] = useState<ConsoleEvent[]>([])
  const [connected, setConnected] = useState(false)
  const [input, setInput] = useState('')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const [tab, setTab] = useState<'chat' | 'log'>('chat')
  const endRef = useRef<HTMLDivElement | null>(null)
  const lastSeq = useRef(0)

  const loadStatus = useCallback(() => {
    setStatus('loading')
    call<ConsoleSettings & { error?: string }>('/api/console/status')
      .then(r => {
        if (r.status === 404 && r.data.enabled === false) { setOffHint(r.data.error ?? ''); setStatus('off'); return }
        if (!r.ok) throw new Error(`status ${r.status}`)
        setSettings(r.data); setStatus('on')
      })
      .catch(() => setStatus('error'))
  }, [])
  useEffect(() => { loadStatus() }, [loadStatus])

  const loadSessions = useCallback(() =>
    call<{ sessions: SessionInfo[] }>('/api/console/sessions').then(r => { if (r.ok) setSessions(r.data.sessions) }), [])

  useEffect(() => {
    if (status !== 'on') return
    getProjects().then(setProjects).catch(() => setError('The project list did not load. Reload the page to try again.'))
    loadSessions()
    const saved = localStorage.getItem(LAST_SESSION_KEY)
    if (saved) openSession(saved)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status])

  const merge = useCallback((incoming: ConsoleEvent[]) => {
    if (!incoming.length) return
    setEvents(prev => {
      const seen = new Set(prev.map(e => e.seq))
      const fresh = incoming.filter(e => !seen.has(e.seq))
      if (!fresh.length) return prev
      const next = [...prev, ...fresh].sort((a, b) => a.seq - b.seq)
      lastSeq.current = next[next.length - 1].seq
      return next
    })
  }, [])

  // A full snapshot, then the live stream from where it ended. A reload goes
  // through here too, so the transcript and any waiting card come back.
  const openSession = useCallback(async (id: string) => {
    const r = await call<{ session: SessionInfo; events: ConsoleEvent[]; error?: string }>(`/api/console/sessions/${id}`)
    if (!r.ok) { localStorage.removeItem(LAST_SESSION_KEY); return }
    lastSeq.current = 0
    setEvents([])
    setSession(r.data.session)
    setProjectId('')
    merge(r.data.events)
    localStorage.setItem(LAST_SESSION_KEY, id)
  }, [merge])

  useEffect(() => {
    if (!session?.id) return
    const es = new EventSource(`/api/console/sessions/${session.id}/events?after=${lastSeq.current}`)
    es.onopen = () => setConnected(true)
    es.onerror = () => setConnected(false)    // EventSource reconnects by itself, from Last-Event-ID
    es.onmessage = m => {
      try {
        const e = JSON.parse(m.data) as ConsoleEvent
        merge([e])
        if (e.kind === 'state') setSession(s => s ? { ...s, state: e.state ?? s.state } : s)
        if (e.kind === 'turn_end') {
          setSession(s => s ? { ...s, total_cost_usd: e.total_cost_usd ?? s.total_cost_usd, turns: s.turns + 1, cap_reached: !!s.session_cap_usd && (e.total_cost_usd ?? 0) >= s.session_cap_usd } : s)
        }
      } catch { /* a keep-alive or a malformed line */ }
    }
    return () => { es.close(); setConnected(false) }
  }, [session?.id, merge])

  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth' }) }, [events.length])

  const sessionProject = session ? projects.find(p => p.project_path === session.project_path) : undefined
  const chosenProject = projects.find(p => p.id.toString() === projectId)
  const running = session?.state === 'running'
  const pendingCount = useMemo(() => {
    const decided = new Set(events.filter(e => e.kind === 'permission_decision').map(e => e.request_id))
    return events.filter(e => e.kind === 'permission' && !decided.has(e.request_id)).length
  }, [events])

  const newSession = async (pid: string): Promise<SessionInfo | null> => {
    const r = await post('/api/console/sessions', { project_id: Number(pid) })
    if (!r.ok) { setError(String(r.data.error ?? 'The session did not start.')); return null }
    const info = r.data as unknown as SessionInfo
    lastSeq.current = 0
    setEvents([])
    setSession(info)
    localStorage.setItem(LAST_SESSION_KEY, info.id)
    loadSessions()
    return info
  }

  const send = async () => {
    const text = input.trim()
    if (!text || sending || running) return
    setError('')
    setSending(true)
    try {
      let target = session
      if (!target || (projectId && chosenProject && chosenProject.project_path !== target.project_path)) {
        if (!projectId) { setError('Pick a project first. The session works in that project’s folder.'); return }
        target = await newSession(projectId)
        if (!target) return
        setProjectId('')
      }
      const r = await post(`/api/console/sessions/${target.id}/messages`, { text })
      if (!r.ok) { setError(String(r.data.error ?? 'The message was not sent.')); return }
      setInput('')
      const info = r.data.session as SessionInfo | undefined
      if (info) setSession(info)
    } catch (e) {
      setError(`The message was not sent: ${String(e)}`)
    } finally {
      setSending(false)
    }
  }

  const decide = async (requestId: string, decision: 'allow' | 'always' | 'deny', reason: string) => {
    if (!session) return
    const r = await post(`/api/console/sessions/${session.id}/permissions/${requestId}`, { decision, reason })
    if (!r.ok) setError(String(r.data.error ?? 'The answer was not recorded.'))
  }

  const interrupt = async () => {
    if (!session) return
    const r = await post(`/api/console/sessions/${session.id}/interrupt`)
    if (!r.ok) setError(String(r.data.error ?? 'The interrupt did not go through.'))
  }

  const startOver = () => {
    localStorage.removeItem(LAST_SESSION_KEY)
    setSession(null); setEvents([]); lastSeq.current = 0; setError(''); setInput('')
    if (sessionProject) setProjectId(sessionProject.id.toString())
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send() }
  }

  // ── States before the chat ──
  if (status === 'loading') return (
    <div className='max-w-4xl mx-auto space-y-4' aria-busy='true' aria-label='Loading the Console'>
      <div className='h-8 w-40 rounded bg-white/5 animate-pulse' />
      <div className='h-11 rounded-lg bg-white/5 animate-pulse' />
      <div className='h-64 rounded-xl bg-white/5 animate-pulse' />
    </div>
  )
  if (status === 'error') return (
    <div className='max-w-4xl mx-auto'>
      <h1 className='text-2xl font-semibold text-white mb-4'>Console</h1>
      <div role='alert' className='rounded-xl bg-red-500/10 border border-red-500/30 p-5 flex flex-wrap items-center justify-between gap-3'>
        <p className='text-sm text-red-200'>The dashboard did not answer. Check that it is still running, then try again.</p>
        <button onClick={loadStatus} className={btnQuiet}>Try again</button>
      </div>
    </div>
  )
  if (status === 'off') return (
    <div className='max-w-2xl mx-auto'>
      <h1 className='text-2xl font-semibold text-white'>Console</h1>
      <p className='text-sm text-gray-400 mt-1 mb-6'>Drive a live Claude Code session in one of your projects from this page.</p>
      <section className='rounded-xl bg-[#161927] border border-white/10 shadow-lg shadow-black/30 p-6 space-y-4'>
        <div className='flex items-center gap-3'>
          <span aria-hidden='true' className='flex h-10 w-10 items-center justify-center rounded-full bg-violet-500/15 text-violet-300 text-lg'>⏻</span>
          <div>
            <h2 className='text-base font-semibold text-white'>The Console is off</h2>
            <p className='text-xs text-gray-400'>It is off by default, because it runs Claude Code with your tools on this machine.</p>
          </div>
        </div>
        <ol className='list-decimal list-inside space-y-2 text-sm text-gray-300'>
          <li>Open eng-crew’s <code className='font-mono text-gray-100'>.env</code> file.</li>
          <li>Add this line: <code className='block mt-1.5 rounded-lg bg-[#0b0d13] border border-white/5 px-3 py-2 font-mono text-emerald-300'>ENG_CREW_CONSOLE_ENABLED=true</code></li>
          <li>Restart the dashboard, then reload this page.</li>
        </ol>
        <p className='text-xs text-gray-500'>Claude asks you here before each tool it uses. An unanswered request is denied after a timeout, and each session has a spend cap.</p>
        {offHint && <p className='sr-only'>{offHint}</p>}
      </section>
    </div>
  )

  // ── The Console ──
  const cap = session?.session_cap_usd ?? settings?.session_cap_usd ?? 0
  const spent = session?.total_cost_usd ?? 0
  const pct = cap ? Math.min(100, (spent / cap) * 100) : 0
  const capReached = !!session?.cap_reached

  return (
    <div className='max-w-4xl mx-auto flex flex-col min-h-full'>
      <header className='flex flex-wrap items-start justify-between gap-4 mb-4'>
        <div>
          <h1 className='text-2xl font-semibold text-white'>Console</h1>
          <p className='text-sm text-gray-400 mt-0.5'>A live Claude Code session in your project. Claude asks here before it uses a tool.</p>
        </div>
        <div className='flex items-center gap-2'>
          <div className='flex rounded-lg bg-white/5 p-0.5 border border-white/10' role='tablist' aria-label='Console views'>
            {(['chat', 'log'] as const).map(t => (
              <button key={t} role='tab' aria-selected={tab === t} onClick={() => setTab(t)}
                className={'rounded-md px-3 py-1.5 text-sm font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-400 ' + (tab === t ? 'bg-violet-600 text-white' : 'text-gray-300 hover:text-white hover:bg-white/5')}>
                {t === 'chat' ? 'Chat' : 'Permission log'}
              </button>
            ))}
          </div>
        </div>
      </header>

      {tab === 'log' ? <PermissionLog /> : (
        <>
          {/* Session bar */}
          <section aria-label='Session' className='rounded-xl bg-[#161927] border border-white/5 shadow-md shadow-black/20 p-4 mb-4 grid gap-4 sm:grid-cols-[1fr_auto] sm:items-center'>
            {session ? (
              <div className='min-w-0'>
                <p className='text-[11px] font-semibold uppercase tracking-wider text-gray-500'>Session</p>
                <p className='text-base font-semibold text-white truncate'>{session.project_name}</p>
                <p className='text-xs text-gray-400 flex flex-wrap items-center gap-x-2'>
                  <span className={'inline-flex items-center gap-1.5 ' + (running ? 'text-sky-300' : 'text-gray-400')}>
                    <span aria-hidden='true' className={'h-1.5 w-1.5 rounded-full ' + (running ? 'bg-sky-400 animate-pulse' : 'bg-gray-500')} />
                    {running ? 'Working' : 'Waiting for you'}
                  </span>
                  <span>· {session.turns === 1 ? '1 turn' : `${session.turns} turns`}</span>
                  {settings && <span>· {modelLabel(settings.model)}, {EFFORT_LABEL[settings.effort] ?? settings.effort} effort</span>}
                  {!connected && <span className='text-amber-300'>· Reconnecting…</span>}
                </p>
              </div>
            ) : (
              <div className='grid gap-3 sm:grid-cols-2'>
                <div>
                  <label htmlFor='console-project' className='block text-xs font-medium text-gray-300 mb-1'>Project</label>
                  <select id='console-project' value={projectId} onChange={e => setProjectId(e.target.value)} className={field}>
                    <option value=''>Select a project…</option>
                    {projects.map(p => <option key={p.id} value={p.id.toString()}>{p.name}</option>)}
                  </select>
                </div>
                <div>
                  <label htmlFor='console-resume' className='block text-xs font-medium text-gray-300 mb-1'>Or continue a session</label>
                  <select id='console-resume' value='' onChange={e => e.target.value && openSession(e.target.value)} className={field} disabled={!sessions.length}>
                    <option value=''>{sessions.length ? 'Earlier sessions…' : 'No earlier sessions'}</option>
                    {sessions.map(s => <option key={s.id} value={s.id}>{s.project_name} · {dateTime(s.created_at)} · {money(s.total_cost_usd)}</option>)}
                  </select>
                </div>
              </div>
            )}
            <div className='flex items-center gap-4 sm:justify-end'>
              <div className='min-w-[9rem]'>
                <p className='text-[11px] font-semibold uppercase tracking-wider text-gray-500'>Session spend</p>
                <p className='text-lg font-semibold text-white tabular-nums'>{money(spent)}{cap ? <span className='text-sm font-normal text-gray-500'> of {money(cap)}</span> : null}</p>
                {cap ? (
                  <div className='mt-1 h-1.5 rounded-full bg-white/10 overflow-hidden' role='progressbar' aria-label='Share of the spend cap used' aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(pct)}>
                    <div className={'h-full rounded-full ' + (pct >= 100 ? 'bg-red-400' : pct >= 80 ? 'bg-amber-400' : 'bg-violet-500')} style={{ width: `${pct}%` }} />
                  </div>
                ) : null}
              </div>
              {session && <button onClick={startOver} className={btnQuiet}>New session</button>}
            </div>
          </section>

          {error && (
            <div role='alert' className='rounded-lg bg-red-500/10 border border-red-500/30 px-4 py-2.5 text-sm text-red-200 mb-3 flex items-start justify-between gap-3'>
              <span>{error}</span>
              <button onClick={() => setError('')} aria-label='Dismiss the message' className='text-red-300 hover:text-white focus:outline-none focus-visible:ring-1 focus-visible:ring-red-300 rounded px-1'>×</button>
            </div>
          )}
          {pendingCount > 0 && (
            <p role='status' className='rounded-lg bg-amber-500/10 border border-amber-400/30 px-4 py-2 text-sm text-amber-200 mb-3'>
              Claude is waiting for your answer on {pendingCount === 1 ? 'a tool request' : `${pendingCount} tool requests`} below.
            </p>
          )}

          {/* Conversation */}
          <div className='flex-1 pb-4'>
            {events.length === 0 ? (
              <div className='rounded-xl border border-dashed border-white/10 px-6 py-14 text-center'>
                <p className='text-sm font-medium text-gray-200'>
                  {session ? `Nothing said yet in ${session.project_name}` : chosenProject ? `Ready to work in ${chosenProject.name}` : 'Start with a project'}
                </p>
                <p className='text-xs text-gray-500 mt-1 max-w-md mx-auto'>
                  {session || chosenProject
                    ? 'Ask for anything you would ask Claude Code in a terminal. Its work streams in here, and it asks before each tool your project’s rules do not already allow.'
                    : projects.length ? 'Pick one of your registered projects above, or continue an earlier session.' : 'No projects are registered yet. Add one on the Projects page first.'}
                </p>
              </div>
            ) : (
              <Transcript events={events} onDecide={decide} />
            )}
            {running && pendingCount === 0 && (
              <p className='mt-3 flex items-center gap-2 text-xs text-gray-400'>
                <span aria-hidden='true' className='w-3 h-3 border-2 border-violet-400 border-t-transparent rounded-full animate-spin inline-block' />
                Claude is working…
              </p>
            )}
            <div ref={endRef} />
          </div>

          {/* Composer */}
          <div className='sticky bottom-0 bg-[#0f1117] pt-2 pb-1'>
            {capReached && (
              <p className='text-xs text-amber-200 mb-2'>This session reached its {money(cap)} spend cap, so it takes no new messages. Start a new session to continue.</p>
            )}
            <div className='flex items-end gap-2'>
              <label htmlFor='console-input' className='sr-only'>Message to Claude</label>
              <textarea
                id='console-input'
                value={input}
                onChange={e => setInput(e.target.value)}
                onKeyDown={onKeyDown}
                rows={2}
                placeholder={!session && !projectId ? 'Pick a project first' : running ? 'Claude is working — interrupt it to change course' : 'Tell Claude what to do… (Enter sends, Shift+Enter adds a line)'}
                disabled={(!session && !projectId) || capReached || sending}
                className={field + ' resize-none'}
              />
              {running ? (
                <button onClick={interrupt} className={btnDanger}>Interrupt</button>
              ) : (
                <button onClick={send} disabled={!input.trim() || sending || capReached || (!session && !projectId)} className={btnPrimary}>
                  {sending ? 'Sending…' : 'Send'}
                </button>
              )}
            </div>
          </div>
        </>
      )}
    </div>
  )
}
