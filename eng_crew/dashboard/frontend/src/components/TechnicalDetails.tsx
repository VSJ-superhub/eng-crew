import { useCallback, useEffect, useId, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { getTicketTechnical, type FailedCheck, type TicketTechnical } from '../api/client';
import { dateTime, money } from '../format';

const RUN_STATUS: Record<string, { label: string; tone: string }> = {
  completed:              { label: 'Completed',             tone: 'text-green-300' },
  failed:                 { label: 'Failed',                tone: 'text-red-300' },
  running:                { label: 'Running',               tone: 'text-blue-300' },
  usage_limit:            { label: 'Paused at usage limit', tone: 'text-amber-300' },
  resumed:                { label: 'Resumed',               tone: 'text-gray-300' },
  unverified:             { label: 'Not verified',          tone: 'text-amber-300' },
  awaiting_clarification: { label: 'Waiting for an answer', tone: 'text-amber-300' },
}

const FOCUS = 'focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section>
      <h4 className='text-[10px] uppercase tracking-wider text-gray-500 font-bold mb-1'>{title}</h4>
      {children}
    </section>
  )
}

function Prose({ text, empty }: { text: string; empty: string }) {
  if (!text.trim()) return <p className='text-xs text-gray-500 italic'>{empty}</p>
  return (
    <div tabIndex={0}
      className={'max-h-48 overflow-auto rounded bg-black/20 px-2 py-1.5 text-xs text-gray-400 whitespace-pre-wrap break-words ' + FOCUS}>
      {text}
    </div>
  )
}

function FailedChecks({ checks }: { checks: FailedCheck[] }) {
  return (
    <>
      {checks.map(({ check, names, left_out, end }) => {
        const named = names.length > 0 || left_out > 0
        return (
          <div key={check} className='mt-1.5 border-t border-white/5 pt-1.5'>
            <h5 className='text-[11px] font-medium text-red-300 break-words'>
              {named ? 'Failed tests' : 'No failed test name could be read'} · <span className='font-mono'>{check}</span>
            </h5>
            {named ? (
              <>
                <ul className='mt-0.5 space-y-0.5 font-mono text-[11px] text-gray-300'>
                  {names.map((name, i) => <li key={i} className='break-all'>{name}</li>)}
                </ul>
                {left_out > 0 && (
                  <p className='mt-0.5 text-[11px] text-gray-500'>
                    {left_out} more failed {left_out === 1 ? 'test' : 'tests'} not shown
                  </p>
                )}
              </>
            ) : end ? (
              <>
                <p className='text-[11px] text-gray-500'>The end of its output:</p>
                <pre tabIndex={0} aria-label={`End of the output of ${check}`}
                  className={'mt-0.5 max-h-32 overflow-auto rounded bg-black/20 px-2 py-1.5 text-[11px] text-gray-400 whitespace-pre-wrap break-all ' + FOCUS}>
                  {end}
                </pre>
              </>
            ) : (
              <p className='text-[11px] text-gray-500'>The check gave no output.</p>
            )}
          </div>
        )
      })}
    </>
  )
}

/** Everything about a ticket that is for the engineer rather than the reader:
 *  the request, the prompt, the runs with their models, the cost and the
 *  history. Closed until asked for, unless `defaultOpen` — a build failed or
 *  the review asked for changes. A person's own click wins over the default. */
export default function TechnicalDetails({ ticketId, defaultOpen, version, budgetUsd, budgetControl, history }: {
  ticketId: number
  defaultOpen: boolean
  /** Changes when the ticket does, so an open section reads it again. */
  version: string
  budgetUsd?: number
  budgetControl?: ReactNode
  history: ReactNode
}) {
  const [toggled, setToggled] = useState<boolean | null>(null)
  const open = toggled ?? defaultOpen
  const [data, setData] = useState<TicketTechnical | null>(null)
  const [failed, setFailed] = useState(false)
  const panelId = useId()

  const load = useCallback(() => {
    setFailed(false)
    getTicketTechnical(ticketId).then(setData).catch(() => setFailed(true))
  }, [ticketId])

  useEffect(() => {
    if (open) load()
  }, [open, load, version])

  const overBudget = !!data && budgetUsd !== undefined && data.spent_usd >= budgetUsd

  return (
    <div className='mt-2 border-t border-white/5 pt-2'>
      <button type='button' aria-expanded={open} aria-controls={panelId}
        onClick={() => setToggled(!open)}
        className={'flex w-full items-center gap-1.5 rounded py-0.5 text-left text-[11px] font-medium text-gray-500 transition-colors hover:text-gray-200 active:text-violet-300 ' + FOCUS}>
        <span aria-hidden='true' className={'inline-block transition-transform ' + (open ? 'rotate-90' : '')}>▸</span>
        Technical details
      </button>

      {open && (
        <div id={panelId} className='mt-2 space-y-3'>
          {failed && (
            <div role='alert' className='flex items-center gap-2 text-[11px] text-red-300'>
              <span>Could not load the details.</span>
              <button type='button' onClick={load}
                className={'rounded bg-white/5 px-2 py-1 text-gray-300 hover:bg-white/10 ' + FOCUS}>
                Try again
              </button>
            </div>
          )}

          {!data && !failed && (
            <div role='status' aria-label='Loading technical details' className='space-y-2 animate-pulse'>
              <div className='h-3 w-24 rounded bg-white/5' />
              <div className='h-12 rounded bg-white/5' />
              <div className='h-3 w-2/3 rounded bg-white/5' />
            </div>
          )}

          {data && (
            <>
              <Section title='Original request'>
                <Prose text={data.original_request} empty='No request was recorded.' />
              </Section>

              <Section title='Agent prompt'>
                <Prose text={data.agent_prompt} empty='There is nothing to hand the builder yet.' />
              </Section>

              <Section title='Runs'>
                {data.runs.length === 0 ? (
                  <p className='text-xs text-gray-500 italic'>No runs yet. Build the ticket to see them here.</p>
                ) : (
                  <ul className='space-y-1.5'>
                    {data.runs.map(run => {
                      const status = RUN_STATUS[run.status] ?? { label: 'Unknown', tone: 'text-gray-400' }
                      return (
                        <li key={run.id} className='rounded border border-white/5 bg-white/[0.02] px-2 py-1.5'>
                          <div className='flex flex-wrap items-baseline justify-between gap-x-2'>
                            <Link to={`/run/${run.id}`}
                              className={'rounded text-xs text-gray-300 underline hover:text-violet-300 ' + FOCUS}>
                              Run #{run.id}
                            </Link>
                            <span className={'text-[11px] font-medium ' + status.tone}>{status.label}</span>
                          </div>
                          <p className='text-[11px] text-gray-500'>
                            {dateTime(run.started_at, 'Not started')} · <span className='font-mono tabular-nums'>{money(run.cost_usd)}</span>
                          </p>
                          <p className='text-[11px] text-gray-500 break-words'>
                            {run.models.length > 0
                              ? <>Models: <span className='font-mono text-gray-400'>{run.models.join(', ')}</span></>
                              : 'No model calls recorded.'}
                          </p>
                          <FailedChecks checks={run.failed_checks ?? []} />
                        </li>
                      )
                    })}
                  </ul>
                )}
              </Section>
            </>
          )}

          <Section title='Cost'>
            {data && (
              <p className={'text-xs ' + (overBudget ? 'text-red-400' : 'text-gray-400')}>
                <span className='text-sm font-semibold font-mono'>{money(data.spent_usd)}</span> spent
                {budgetUsd !== undefined && ` of ${money(budgetUsd)}`}
                {overBudget && ' — work is stopped until someone raises the budget'}
              </p>
            )}
            {budgetControl}
          </Section>

          <Section title='History'>{history}</Section>
        </div>
      )}
    </div>
  )
}
