import { useCallback, useEffect, useState } from 'react'
import { getCalibrationReports } from '../api/client'
import type { CalibrationCandidate, CalibrationReport } from '../api/client'

// Read-only by design: calibration is run from the CLI after a person approves
// its estimate, and the stack is picked by a person from what this shows.
// Nothing on this page starts a replay or changes the stack.

const EFFORT_LABELS: Record<string, string> = {
  low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max',
}

const money = (n: number) =>
  new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD' }).format(n || 0)

const pct = (rate: number) => `${Math.round((rate || 0) * 100)}%`

function when(iso: string) {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return 'Unknown date'
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

/** The best candidate: highest gate pass rate, then most approvals, then cheapest. */
function bestOf(rows: CalibrationCandidate[]) {
  const ran = rows.filter(r => r.replays > 0)
  if (ran.length < 2) return null
  return [...ran].sort((a, b) =>
    b.pass_rate - a.pass_rate
    || b.verdicts.approve - a.verdicts.approve
    || a.total_cost_usd - b.total_cost_usd)[0]
}

function PassBar({ rate }: { rate: number }) {
  const tone = rate >= 0.8 ? 'bg-emerald-500/70' : rate >= 0.5 ? 'bg-amber-500/70' : 'bg-red-500/70'
  return (
    <div className='h-1.5 w-20 bg-white/5 rounded overflow-hidden' aria-hidden='true'>
      <div className={`h-full ${tone}`} style={{ width: `${Math.round(rate * 100)}%` }} />
    </div>
  )
}

function Verdicts({ v }: { v: CalibrationCandidate['verdicts'] }) {
  return (
    <div className='flex flex-wrap gap-1.5'>
      <span className='px-2 py-0.5 rounded-full text-[11px] bg-emerald-500/10 text-emerald-300'>
        {v.approve} approved
      </span>
      <span className='px-2 py-0.5 rounded-full text-[11px] bg-amber-500/10 text-amber-300'>
        {v.changes_requested} changes requested
      </span>
      {v.none > 0 && (
        <span className='px-2 py-0.5 rounded-full text-[11px] bg-white/5 text-gray-400'>
          {v.none} no verdict
        </span>
      )}
    </div>
  )
}

function ReportCard({ report, latest }: { report: CalibrationReport, latest: boolean }) {
  const best = bestOf(report.candidates)
  return (
    <section
      aria-label={`Calibration report from ${when(report.created_at)}`}
      className='bg-[#161927] rounded-xl p-5 sm:p-6 border border-white/5 shadow-lg shadow-black/20'>
      <header className='flex flex-wrap items-start justify-between gap-3 mb-4'>
        <div>
          <div className='flex items-center gap-2'>
            <h2 className='text-base font-bold text-white'>{when(report.created_at)}</h2>
            {latest && (
              <span className='text-[10px] font-semibold uppercase tracking-wider px-2 py-0.5 rounded-full bg-violet-500/15 text-violet-300'>
                Latest
              </span>
            )}
          </div>
          <p className='text-xs text-gray-500 mt-1'>
            {report.golden.length} golden ticket{report.golden.length === 1 ? '' : 's'}
            {' · '}{report.candidates.length} setup{report.candidates.length === 1 ? '' : 's'}
            {report.stack && <> · stack at the time: <span className='capitalize text-gray-400'>{report.stack}</span></>}
          </p>
        </div>
        <div className='text-right'>
          <p className='text-xl font-bold text-white'>{money(report.spent_usd)}</p>
          <p className='text-[11px] text-gray-500'>
            spent of {money(report.cap_usd)} cap · estimated {money(report.estimate_usd)}
          </p>
        </div>
      </header>

      {report.stopped && (
        <p role='status' className='mb-4 rounded-lg border border-amber-500/20 bg-amber-500/5 px-3 py-2 text-xs text-amber-200'>
          {report.stopped}
        </p>
      )}

      {/* Desktop: a table. Phone: one card per setup, so nothing scrolls sideways. */}
      <div className='hidden md:block'>
        <table className='w-full text-sm'>
          <caption className='sr-only'>One row per candidate setup</caption>
          <thead>
            <tr className='text-left text-[10px] uppercase tracking-wider text-gray-500 border-b border-white/5'>
              <th scope='col' className='py-2 pr-3 font-bold'>Model</th>
              <th scope='col' className='py-2 pr-3 font-bold'>Effort</th>
              <th scope='col' className='py-2 pr-3 font-bold'>Gate pass rate</th>
              <th scope='col' className='py-2 pr-3 font-bold'>Reviewer verdicts</th>
              <th scope='col' className='py-2 pr-3 font-bold text-right'>Total cost</th>
              <th scope='col' className='py-2 font-bold text-right'>Mean turns</th>
            </tr>
          </thead>
          <tbody>
            {report.candidates.map(c => (
              <tr key={`${c.model}@${c.effort}`} className='border-b border-white/5 last:border-0 align-middle'>
                <td className='py-3 pr-3'>
                  <span className='font-mono text-xs text-gray-200'>{c.model}</span>
                  {best === c && (
                    <span className='ml-2 text-[10px] font-semibold px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300'>
                      Best result
                    </span>
                  )}
                </td>
                <td className='py-3 pr-3 text-gray-300'>{EFFORT_LABELS[c.effort] ?? c.effort}</td>
                <td className='py-3 pr-3'>
                  <div className='flex items-center gap-2'>
                    <PassBar rate={c.pass_rate} />
                    <span className='font-semibold text-white'>{pct(c.pass_rate)}</span>
                    <span className='text-[11px] text-gray-500'>{c.gate_passed} of {c.replays}</span>
                  </div>
                  {c.errors > 0 && (
                    <p className='text-[11px] text-red-300 mt-1'>{c.errors} could not run</p>
                  )}
                </td>
                <td className='py-3 pr-3'><Verdicts v={c.verdicts} /></td>
                <td className='py-3 pr-3 text-right font-mono text-violet-300'>{money(c.total_cost_usd)}</td>
                <td className='py-3 text-right font-mono text-gray-300'>{(c.mean_turns || 0).toFixed(1)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <ul className='md:hidden space-y-3'>
        {report.candidates.map(c => (
          <li key={`${c.model}@${c.effort}`} className='rounded-lg bg-white/[0.03] p-3'>
            <div className='flex items-start justify-between gap-2'>
              <div className='min-w-0'>
                <p className='font-mono text-xs text-gray-200 break-all'>{c.model}</p>
                <p className='text-[11px] text-gray-500'>{EFFORT_LABELS[c.effort] ?? c.effort} effort</p>
              </div>
              {best === c && (
                <span className='shrink-0 text-[10px] font-semibold px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300'>
                  Best result
                </span>
              )}
            </div>
            <dl className='grid grid-cols-3 gap-2 mt-3 text-xs'>
              <div>
                <dt className='text-[10px] uppercase tracking-wider text-gray-500'>Gate pass</dt>
                <dd className='font-semibold text-white'>{pct(c.pass_rate)} <span className='font-normal text-gray-500'>({c.gate_passed}/{c.replays})</span></dd>
              </div>
              <div>
                <dt className='text-[10px] uppercase tracking-wider text-gray-500'>Cost</dt>
                <dd className='font-mono text-violet-300'>{money(c.total_cost_usd)}</dd>
              </div>
              <div>
                <dt className='text-[10px] uppercase tracking-wider text-gray-500'>Mean turns</dt>
                <dd className='font-mono text-gray-300'>{(c.mean_turns || 0).toFixed(1)}</dd>
              </div>
            </dl>
            <div className='mt-2'><Verdicts v={c.verdicts} /></div>
            {c.errors > 0 && <p className='text-[11px] text-red-300 mt-1'>{c.errors} could not run</p>}
          </li>
        ))}
      </ul>
    </section>
  )
}

function Skeleton() {
  return (
    <div className='bg-[#161927] rounded-xl p-6 border border-white/5 animate-pulse' aria-busy='true' aria-label='Loading reports'>
      <div className='h-4 w-48 bg-white/10 rounded mb-2' />
      <div className='h-3 w-64 bg-white/5 rounded mb-6' />
      {[0, 1, 2].map(i => <div key={i} className='h-8 bg-white/5 rounded mb-2' />)}
    </div>
  )
}

export default function Calibration() {
  const [reports, setReports] = useState<CalibrationReport[] | null>(null)
  const [error, setError] = useState('')

  const load = useCallback(() => {
    setError('')
    getCalibrationReports()
      .then(d => setReports(d.reports))
      .catch(e => setError(e instanceof Error ? e.message : String(e)))
  }, [])

  useEffect(() => { load() }, [load])

  return (
    <div className='p-2 sm:p-6 space-y-6 max-w-5xl mx-auto'>
      <div>
        <h1 className='text-2xl font-bold text-white'>Calibration</h1>
        <p className='text-sm text-gray-400 mt-1 max-w-2xl'>
          How each model and effort setup did when it rebuilt the golden set of shipped tickets.
          Use it to pick the stack — this page never changes it.
        </p>
      </div>

      {error && (
        <div role='alert' className='flex flex-wrap items-center justify-between gap-3 rounded-xl border border-red-500/20 bg-red-500/5 px-4 py-3 text-sm text-red-200'>
          <span>Could not load the calibration reports: {error}</span>
          <button onClick={load}
            className='rounded-lg bg-white/10 hover:bg-white/15 active:bg-white/20 px-3 py-1.5 text-xs font-medium text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet-400'>
            Try again
          </button>
        </div>
      )}

      {!error && reports === null && <Skeleton />}

      {reports !== null && reports.length === 0 && (
        <div className='bg-[#161927] rounded-xl p-8 border border-white/5 text-center'>
          <h2 className='text-base font-bold text-white'>No calibration report yet</h2>
          <p className='text-sm text-gray-400 mt-2'>
            Run a calibration from the command line. It shows the estimated cost and asks before it spends anything.
          </p>
          <code className='inline-block mt-4 rounded-lg bg-black/30 px-3 py-2 text-xs text-violet-200 font-mono'>
            eng-crew calibrate run
          </code>
        </div>
      )}

      {reports?.map((r, i) => <ReportCard key={r.id} report={r} latest={i === 0} />)}
    </div>
  )
}
