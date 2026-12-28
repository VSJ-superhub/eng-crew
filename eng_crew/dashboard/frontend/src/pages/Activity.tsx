import { useEffect, useState } from 'react'
import { getStatus, getEntrolyStatus, Run } from '../api/client'
import RunsTable from '../components/RunsTable'
import { count, money } from '../format'

interface CostRow {
  provider: string
  model: string
  total_cost_usd: number
  total_input_tokens: number
  total_output_tokens: number
  call_count: number
}

interface EntrolyStatus {
  enabled: boolean
  available: boolean
  quality: string
  token_budget: number
}

/** What eng-crew did and what it cost: the runs, the spend and Entroly. */
export default function Activity() {
  const [active, setActive] = useState<Run[]>([])
  const [recent, setRecent] = useState<Run[]>([])
  const [costs, setCosts] = useState<CostRow[]>([])
  const [entroly, setEntroly] = useState<EntrolyStatus | null>(null)
  const [loaded, setLoaded] = useState(false)
  const [error, setError] = useState('')
  const [connected, setConnected] = useState(false)

  const processData = (d: any) => {
    setActive(d.active_runs || [])
    setRecent(d.recent_runs || [])
    setLoaded(true)
    const raw = d.cost_by_model as unknown
    if (Array.isArray(raw)) {
      setCosts(raw as CostRow[])
    } else if (raw && typeof raw === 'object') {
      setCosts(Object.entries(raw as Record<string, number>).map(([model, total_cost_usd]) => ({
        provider: '', model, total_cost_usd,
        total_input_tokens: 0, total_output_tokens: 0, call_count: 0,
      })))
    }
  }

  const load = () => getStatus()
    .then(d => { processData(d); setError('') })
    .catch(e => setError(String(e)))

  useEffect(() => {
    let iv: ReturnType<typeof setInterval> | null = null
    let es: EventSource | null = null

    const startSSE = () => {
      if (es) es.close()
      if (iv) { clearInterval(iv); iv = null }

      es = new EventSource('/api/status/stream')
      es.onopen = () => {
        setConnected(true)
        setError('')
      }
      es.onmessage = (e) => {
        try {
          const d = JSON.parse(e.data)
          if (!d.error) processData(d)
        } catch (err) {
          console.error('SSE parse error', err)
        }
      }
      es.onerror = () => {
        setConnected(false)
        if (es) es.close()
        if (!iv) iv = setInterval(load, 10000)
      }
    }

    load()
    getEntrolyStatus().then(setEntroly).catch(() => {})
    startSSE()

    return () => {
      if (es) es.close()
      if (iv) clearInterval(iv)
    }
  }, [])

  const totalCost = costs.reduce((a, r) => a + Number(r.total_cost_usd), 0)

  return (
    <div className='max-w-5xl mx-auto space-y-6'>
      <div>
        <div className='flex items-center gap-2'>
          <h1 className='text-2xl font-bold text-[#e2e8f0]'>Activity</h1>
          <div className={`w-2 h-2 rounded-full mt-1 ${connected ? 'bg-green-500 shadow-[0_0_8px_rgba(34,197,94,0.6)]' : 'bg-red-500'}`} title={connected ? 'Connected (Live updates)' : 'Disconnected (Polling fallback)'} />
        </div>
        <p className='text-sm text-[#94a3b8] mt-0.5'>Every run, and what it cost.</p>
      </div>

      {error && (
        <div role='alert' className='flex flex-wrap items-center justify-between gap-3 bg-red-900/30 border border-red-700/50 text-red-300 rounded p-3 text-sm'>
          <span>The activity did not load. Make sure that the dashboard server runs.</span>
          <button type='button' onClick={load}
            className='rounded px-3 py-1 bg-white/10 text-white transition-colors hover:bg-white/20 active:bg-white/5 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
            Try again
          </button>
        </div>
      )}

      {entroly && (
        <div className='bg-[#161927] border border-[#2d3748] rounded-lg p-4'>
          <h2 className='text-sm font-semibold text-[#94a3b8] uppercase tracking-wide mb-3'>Entroly Context Optimizer</h2>
          <div className='flex flex-wrap gap-3 items-center'>
            <div className='bg-[#0f1117] border border-[#2d3748] rounded px-3 py-2'>
              <div className='text-xs text-[#94a3b8]'>Status</div>
              <div className={`text-sm font-medium ${entroly.enabled && entroly.available ? 'text-green-400' : entroly.enabled ? 'text-yellow-400' : 'text-[#94a3b8]'}`}>
                {entroly.enabled && entroly.available ? 'Active' : entroly.enabled ? 'CLI missing' : 'Disabled'}
              </div>
            </div>
            {entroly.enabled && (
              <>
                <div className='bg-[#0f1117] border border-[#2d3748] rounded px-3 py-2'>
                  <div className='text-xs text-[#94a3b8]'>Quality</div>
                  <div className='text-sm font-mono text-[#a78bfa]'>{entroly.quality}</div>
                </div>
                <div className='bg-[#0f1117] border border-[#2d3748] rounded px-3 py-2'>
                  <div className='text-xs text-[#94a3b8]'>Token Budget</div>
                  <div className='text-sm font-mono text-[#a78bfa]'>{count(entroly.token_budget)}</div>
                </div>
                <div className='text-xs text-[#94a3b8] self-center'>
                  {entroly.available
                    ? 'Project indexed per run · context compressed to the budget · offered to agents over MCP'
                    : 'The entroly CLI is not installed — install it (pip install entroly[native]) or set ENTROLY_BIN'}
                </div>
              </>
            )}
            {!entroly.enabled && (
              <div className='text-xs text-[#94a3b8] self-center'>Optional. Set ENTROLY_ENABLED=1 (and install entroly) to compress the context agents are given</div>
            )}
          </div>
        </div>
      )}

      {!loaded && !error && (
        <div aria-busy='true' aria-label='Loading activity' className='space-y-3 animate-pulse'>
          <div className='h-20 rounded-lg bg-[#161927]' />
          <div className='h-9 rounded bg-[#161927]' />
          <div className='h-48 rounded-lg bg-[#161927]' />
        </div>
      )}

      {costs.length > 0 && (
        <div className='bg-[#161927] border border-[#2d3748] rounded-lg p-4'>
          <h2 className='text-sm font-semibold text-[#94a3b8] uppercase tracking-wide mb-3'>Cost by model</h2>
          <div className='flex flex-wrap gap-3'>
            {[...costs].sort((a, b) => Number(b.total_cost_usd) - Number(a.total_cost_usd)).map((row) => (
              <div key={row.provider + '/' + row.model} className='bg-[#0f1117] border border-[#2d3748] rounded px-3 py-2'>
                <div className='text-xs text-[#94a3b8] truncate max-w-[200px]'>{row.provider}/{row.model}</div>
                <div className='text-sm font-mono tabular-nums text-[#a78bfa]'>{money(row.total_cost_usd)}</div>
              </div>
            ))}
            <div className='bg-[#0f1117] border border-[#a78bfa]/30 rounded px-3 py-2'>
              <div className='text-xs text-[#94a3b8]'>Total</div>
              <div className='text-sm font-mono tabular-nums text-[#a78bfa] font-bold'>{money(totalCost)}</div>
            </div>
          </div>
        </div>
      )}

      {loaded && (
        <RunsTable active={active} recent={recent} />
      )}
    </div>
  )
}
