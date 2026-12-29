import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import {
  ApiError, approveTicket, openPullRequest, createProjectPlan, getProjectPlan, getRoadmap, getTicketQueue, getTicketEvents,
  diagnoseTicket, moveTicket, planFromClaudeMd, resolveConflicts, reviewTicket, runQueue, runTicket, setTicketArea,
  setTicketBudget, updateProject,
  ROADMAP_STATES,
} from '../api/client';
import ChangeStatus from '../components/ChangeStatus';
import GitHubImport from '../components/GitHubImport';
import { blockerName } from '../components/blockers';
import SharedSwitch from '../components/SharedSwitch';
import TechnicalDetails from '../components/TechnicalDetails';
import WaitingOnYou from '../components/WaitingOnYou';
import type {
  Project, Roadmap, RoadmapCard, RoadmapState, Ticket, TicketEvent, TicketStatus, Wip,
} from '../api/client';
import { count, counted, dateTime, moneyInput, prose } from '../format';

const STATUS_BADGE: Record<string, string> = {
  backlog:     'bg-gray-500/20 text-gray-400',
  ready:       'bg-violet-500/20 text-violet-300',
  in_progress: 'bg-blue-500/20 text-blue-300',
  in_review:   'bg-amber-500/20 text-amber-300',
  in_qa:       'bg-cyan-500/20 text-cyan-300',
  done:        'bg-green-500/20 text-green-300',
  rejected:    'bg-red-500/20 text-red-300',
  shipped:     'bg-emerald-500/20 text-emerald-300',
}

/** What the triage model calls each kind of failure, and how it is tinted. */
const DIAGNOSIS: Record<string, { label: string; tone: string }> = {
  real_bug:         { label: 'Real bug',         tone: 'bg-red-500/15 text-red-300' },
  flaky_test:       { label: 'Flaky test',       tone: 'bg-amber-500/15 text-amber-300' },
  environment:      { label: 'Environment',      tone: 'bg-sky-500/15 text-sky-300' },
  unclear_criteria: { label: 'Unclear criteria', tone: 'bg-violet-500/15 text-violet-300' },
  budget_exhausted: { label: 'Budget exhausted', tone: 'bg-red-500/15 text-red-300' },
  merge_conflict:   { label: 'Merge conflict',   tone: 'bg-indigo-500/15 text-indigo-300' },
  unknown:          { label: 'Unknown',          tone: 'bg-gray-500/20 text-gray-400' },
}

/** The lifecycle, in order, for the column layout. */
const LANES: TicketStatus[] = ['backlog', 'ready', 'in_progress', 'in_review', 'in_qa', 'done']

const LANE_LABEL: Record<string, string> = {
  backlog: 'Backlog', ready: 'Ready', in_progress: 'In progress',
  in_review: 'In review', in_qa: 'In QA', done: 'Done',
  rejected: 'Rejected', shipped: 'Shipped',
}

/** The API reports a refusal — an illegal transition, a missing acceptance
 *  criterion, the WIP limit — as {"error": "..."}; show that, not the raw body. */
function errorText(e: unknown): string {
  if (e instanceof ApiError) {
    try { return prose(JSON.parse(e.body || '{}').error ?? e.body) } catch { return prose(e.body) }
  }
  return String(e)
}

function wipProblem(value: string): string {
  if (!value.trim()) return ''
  return /^[1-9]\d*$/.test(value.trim()) ? '' : 'enter a whole number, 1 or more'
}

function WipBar({ wip, project, busy, onLimit }: {
  wip: Wip
  project: Project
  busy: boolean
  onLimit: (limit: number) => void
}) {
  const pct = Math.min(100, (wip.in_flight / Math.max(1, wip.limit)) * 100)
  const over = wip.slots <= 0
  return (
    <div className='bg-[#161927] rounded-xl p-4 border border-white/5'>
      <div className='flex items-baseline justify-between mb-2'>
        <p className='text-[10px] uppercase tracking-wider font-semibold text-gray-500'>
          Work in progress
        </p>
        <p className={'text-sm font-mono ' + (over ? 'text-amber-400' : 'text-gray-300')}>
          {count(wip.in_flight)} / {count(wip.limit)}
        </p>
      </div>
      <div className='h-1.5 w-full bg-white/5 rounded-full overflow-hidden'>
        <div className={'h-full transition-all duration-500 ' + (over ? 'bg-amber-500' : 'bg-violet-500')}
             style={{ width: `${pct}%` }} />
      </div>
      <p className='text-[11px] text-gray-600 mt-2'>
        {over
          ? 'At the limit — finish something before starting more.'
          : `${counted(wip.slots, 'slot')} free. There are no sprints: pull from the queue when a slot opens.`}
      </p>
      <div className='flex flex-wrap items-center gap-x-2'>
        <InlineEdit label='Change limit' initial={String(project.wip_limit ?? '')} busy={busy}
          placeholder='empty for default' validate={wipProblem}
          onSave={value => onLimit(Number(value || 0))} />
        <span className='mt-1.5 text-[11px] text-gray-400'>
          {project.wip_limit ? 'This project has its own limit.' : 'Uses the default limit.'}
        </span>
      </div>
    </div>
  )
}

function TicketHistory({ ticketId, status }: { ticketId: number; status: string }) {
  const [events, setEvents] = useState<TicketEvent[] | null>(null)

  useEffect(() => {
    getTicketEvents(ticketId).then(d => setEvents(d.events)).catch(() => setEvents([]))
  }, [ticketId, status])

  if (events === null) return <p className='text-[11px] text-gray-600'>Loading history…</p>
  if (events.length === 0) return <p className='text-[11px] text-gray-700 italic'>No history.</p>

  return (
    <ol className='space-y-1'>
      {events.map(e => (
        <li key={e.id} className='text-[11px] text-gray-500 flex flex-wrap gap-x-2'>
          <span className='font-mono tabular-nums text-gray-600'>
            {dateTime(e.created_at)}
          </span>
          <span className='text-gray-300'>
            {e.from_status
              ? `${LANE_LABEL[e.from_status] ?? e.from_status} → ${LANE_LABEL[e.to_status] ?? e.to_status}`
              : `Created (${LANE_LABEL[e.to_status] ?? e.to_status})`}
          </span>
          <span className='text-violet-400'>{e.actor}</span>
          {!!e.manual && e.from_status !== e.to_status && (
            <span className='px-1 rounded bg-white/5 text-gray-400'>manual change</span>
          )}
          {e.note && <span className='text-gray-600 min-w-0 break-words'>— {prose(e.note)}</span>}
        </li>
      ))}
    </ol>
  )
}

/** A button that opens an input in place. Not window.prompt: a browser that
 *  has been told to block a page's dialogs cancels every prompt without a
 *  word, and the button then silently does nothing. */
function InlineEdit({ label, initial, placeholder, busy, validate, onSave, className }: {
  label: string
  initial: string
  placeholder?: string
  busy: boolean
  validate?: (value: string) => string
  onSave: (value: string) => void
  className?: string
}) {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState(initial)
  const problem = validate ? validate(value) : ''

  if (!editing) {
    return (
      <button disabled={busy} onClick={() => { setValue(initial); setEditing(true) }}
        className={className ?? 'mt-1.5 text-[11px] px-2 py-1 rounded bg-white/5 text-gray-300 hover:bg-white/10 disabled:opacity-40'}>
        {label}
      </button>
    )
  }

  const save = () => {
    if (problem) return
    setEditing(false)
    onSave(value.trim())
  }

  return (
    <div className='mt-1.5 flex flex-wrap items-center gap-1.5'>
      <input autoFocus value={value} placeholder={placeholder}
        onChange={e => setValue(e.target.value)}
        onKeyDown={e => {
          if (e.key === 'Enter') save()
          if (e.key === 'Escape') setEditing(false)
        }}
        className='text-[11px] px-2 py-1 rounded bg-black/30 border border-white/10 text-gray-200 w-32 focus:outline-none focus:border-violet-500' />
      <button disabled={busy || !!problem} onClick={save}
        className='text-[11px] px-2 py-1 rounded bg-violet-600 hover:bg-violet-500 text-white disabled:opacity-40'>
        Save
      </button>
      <button onClick={() => setEditing(false)}
        className='text-[11px] px-2 py-1 rounded bg-white/5 text-gray-400 hover:bg-white/10'>
        Cancel
      </button>
      {problem && <span className='text-[10px] text-amber-400'>{problem}</span>}
    </div>
  )
}

function budgetProblem(value: string): string {
  const amount = Number(value)
  if (!value.trim() || !Number.isFinite(amount)) return 'enter an amount in USD'
  if (amount < 0) return 'a budget cannot be negative'
  return ''
}

function TicketCard({ ticket, busy, focus = false, error = '', onMove, onRun, onBudget, onArea, onReview, onResolve, onDiagnose, onApprove, onPullRequest, onChanged }: {
  ticket: Ticket
  busy: boolean
  focus?: boolean
  error?: string
  onMove: (id: number, status: TicketStatus) => void
  onRun: (id: number) => void
  onBudget: (id: number, amount: number) => void
  onArea: (id: number, area: string) => void
  onReview: (id: number) => void
  onResolve: (id: number) => void
  onDiagnose: (id: number) => void
  onApprove: (id: number) => void
  onPullRequest: (id: number) => void
  onChanged: () => void
}) {
  const [open, setOpen] = useState(focus)
  const cardRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (focus) cardRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }, [focus])
  const criteria = (ticket.acceptance_criteria ?? '').trim()
  // One check per line, without the list marker it was written with.
  const checks = criteria.split('\n')
    .map(line => line.replace(/^\s*(?:[-*•]|\d+[.)])\s+/, '').replace(/^\[[ xX]?\]\s*/, '').trim())
    .filter(Boolean)
  const limit = ticket.budget_usd
  const overBudget = ticket.budget_exhausted === true
  // Every refusal for prerequisite conflicts says this (eng_crew.basing.REFUSED).
  const conflicted = error.includes('cannot be built on its prerequisites')
  const resolution = ticket.resolution ?? ''
  const resolved = resolution.startsWith('resolve: resolved')
  const prereqs = ticket.prerequisites ?? []
  const unmet = ticket.unmet_prerequisites ?? []
  const blocked = ticket.blocked === true
  const diagnosis = ticket.diagnosis ?? null
  const kind = diagnosis ? (DIAGNOSIS[diagnosis.category] ?? DIAGNOSIS.unknown) : null

  return (
    <div ref={cardRef}
      className={'bg-[#161927] rounded-lg border p-3 ' + (focus ? 'border-violet-500/40' : 'border-white/5')}>
      <div className='flex items-start gap-2'>
        <button type='button' onClick={() => setOpen(!open)} aria-expanded={open}
          className='flex-1 min-w-0 text-left group rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
          <p className='text-sm font-semibold text-white group-hover:text-violet-300 group-active:text-violet-400 transition-colors line-clamp-2 break-words'>
            <span className='font-mono text-xs font-normal text-[#94a3b8]'>#{ticket.id}</span>{' '}
            {ticket.display_name || ticket.title}
          </p>
          {ticket.summary ? (
            <p className='mt-0.5 text-xs text-gray-400 break-words'>{ticket.summary}</p>
          ) : (
            <p className='mt-0.5 text-xs text-gray-600 italic'>No summary yet.</p>
          )}
          <div className='flex flex-wrap items-center gap-2 mt-1.5'>
            <span className={'text-[10px] px-1.5 py-0.5 rounded font-bold uppercase ' + (STATUS_BADGE[ticket.status] ?? '')}>
              {LANE_LABEL[ticket.status] ?? ticket.status}
            </span>
            <span className='text-[10px] text-gray-600 font-mono'>p{ticket.priority}</span>
            <span className='text-[10px] text-gray-500'>{ticket.area || 'Unassigned'}</span>
            {!criteria && (
              <span className='text-[10px] text-amber-500' title='A ticket cannot be made ready without acceptance criteria.'>
                no acceptance criteria
              </span>
            )}
            {ticket.github?.hold && (
              <span className='text-[10px] text-amber-400'
                title={'Autopilot does not start this ticket: ' + ticket.github.hold + '.'}>
                held from autopilot
              </span>
            )}
            {(prereqs.length > 0 || blocked) && (
              <span className={'text-[10px] ' + (blocked ? 'text-amber-400' : 'text-gray-600')}
                title={blocked
                  ? 'This ticket waits on work that is not finished. A build is refused until it is.'
                  : 'Everything this ticket waited on is finished.'}>
                {blocked
                  ? 'blocked by ' + unmet.map(blockerName).join(', ')
                  : 'after ' + prereqs.map(blockerName).join(', ')}
              </span>
            )}
            {overBudget && (
              <span className='text-[10px] text-red-400'
                title='This ticket has spent its budget. No further build, repair or review starts until someone raises it under Technical details.'>
                over budget
              </span>
            )}
          </div>
        </button>
        {ticket.status === 'ready' && (
          <button onClick={() => onRun(ticket.id)} disabled={busy || blocked}
            title={blocked
              ? 'Blocked by ' + unmet.map(p => blockerName(p) + ' (' + p.status + ')').join(', ')
              : 'Build this ticket'}
            className='text-[11px] px-2.5 py-1 rounded bg-violet-600 hover:bg-violet-500 text-white disabled:opacity-40'>
            {busy ? '…' : 'Build'}
          </button>
        )}
      </div>

      {ticket.status === 'in_review' && ticket.waiting_on && (
        <WaitingOnYou className='mt-2' reason={ticket.waiting_on} busy={busy}
          blocked={ticket.approval_blocked} onBuild={() => onRun(ticket.id)}
          onApprove={() => onApprove(ticket.id)} />
      )}

      {error && (
        <p className='mt-2 text-[11px] text-red-300 bg-red-500/10 border border-red-500/30 rounded px-2 py-1'>
          {error}
        </p>
      )}

      {(conflicted || ticket.resolving || resolution) && (
        <div className='mt-2 space-y-1.5'>
          {ticket.resolving ? (
            <p className='text-[11px] text-gray-400'>
              An agent is resolving the conflicts on a branch of its own — Build once it is done.
            </p>
          ) : resolution && !conflicted && (
            <p className={'text-[11px] ' + (resolved ? 'text-emerald-400' : 'text-amber-400')}>
              {prose(resolution.replace(/^resolve:\s*/, ''))}
            </p>
          )}
          {!ticket.resolving && (conflicted || (resolution && !resolved)) && (
            <button disabled={busy || overBudget}
              onClick={() => onResolve(ticket.id)}
              title={overBudget
                ? 'This ticket has spent its budget. Raise it first.'
                : 'An agent merges the prerequisites onto HEAD on its own branch and fixes the conflicts. Charged to this ticket; your checkout is not touched.'}
              className='text-[11px] px-2 py-1 rounded bg-indigo-500/20 text-indigo-200 hover:bg-indigo-500/30 disabled:opacity-40'>
              Resolve conflicts
            </button>
          )}
        </div>
      )}

      {(ticket.triageable || ticket.diagnosing) && (
        <div className='mt-2 space-y-1.5'>
          {ticket.diagnosing ? (
            <p className='text-[11px] text-gray-400'>Diagnosing — reading the run’s log and history…</p>
          ) : diagnosis && kind ? (
            <div className='rounded border border-white/5 bg-white/[0.02] px-2 py-1.5 space-y-1'>
              <div className='flex items-center gap-2'>
                <span className={'text-[10px] px-1.5 py-0.5 rounded font-semibold ' + kind.tone}>
                  {kind.label}
                </span>
                <span className='text-[10px] text-gray-600'>triage</span>
              </div>
              <p className='text-xs text-gray-400'>{prose(diagnosis.summary)}</p>
              <p className='text-xs text-gray-300'>
                <span className='text-gray-500'>Next step: </span>{prose(diagnosis.next_step)}
              </p>
            </div>
          ) : null}
          {!ticket.diagnosing && (
            <button disabled={busy} onClick={() => onDiagnose(ticket.id)}
              title='A local model reads the run’s log, the review and the history and says what kind of failure this is. Costs nothing, moves nothing.'
              className='text-[11px] px-2 py-1 rounded bg-white/5 text-gray-300 hover:bg-white/10 disabled:opacity-40'>
              {diagnosis ? 'Diagnose again' : 'Diagnose failure'}
            </button>
          )}
        </div>
      )}

      {ticket.github && (
        <p className='mt-2 text-[11px] text-gray-400 break-words'>
          GitHub issue{' '}
          <a href={ticket.github.url} target='_blank' rel='noreferrer'
            className='text-violet-300 underline underline-offset-2 hover:text-violet-200 active:text-violet-400 rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
            {ticket.github.issue}
          </a>
          {ticket.github.hold && (
            <span className='text-amber-400'> · Autopilot waits: {ticket.github.hold}.</span>
          )}
        </p>
      )}

      {ticket.pull_request && (
        <p className='mt-2 text-[11px] text-gray-400'>
          <a href={ticket.pull_request.url} target='_blank' rel='noreferrer'
            className='text-violet-300 underline underline-offset-2 hover:text-violet-200 active:text-violet-400 rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
            Pull request #{ticket.pull_request.number}
          </a>
          {ticket.status === 'done' && ' · waits for a different person to merge it'}
        </p>
      )}

      {ticket.pr_opening ? (
        <p role='status' className='mt-2 text-[11px] text-gray-400 animate-pulse'>Opening the pull request…</p>
      ) : ticket.can_open_pr && (
        <div className='mt-2 space-y-1.5'>
          {ticket.pull_request_failure && (
            <p className='text-[11px] text-amber-400 break-words'>
              No pull request: {prose(ticket.pull_request_failure)}
            </p>
          )}
          <button type='button' disabled={busy} onClick={() => onPullRequest(ticket.id)}
            title='Push this ticket’s branch and open a pull request against the default branch. Nothing is merged.'
            className='text-[11px] px-2 py-1 rounded bg-violet-600 text-white hover:bg-violet-500 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300 active:brightness-90 disabled:opacity-40'>
            {busy ? 'Opening…' : 'Open pull request'}
          </button>
        </div>
      )}

      {ticket.needs_approval && (
        <WaitingOnYou className='mt-2' busy={busy} label='Approve'
          reason='Read the summary and the checks. Approve the ticket if it is ready to build.'
          hint='Move this ticket to Ready, credited to you. Autopilot builds it if it is on; else start the build yourself.'
          onApprove={() => onMove(ticket.id, 'ready')} />
      )}

      {open && (
        <div className='mt-3 pt-3 border-t border-white/5 space-y-3'>
          <div>
            <p className='text-[10px] uppercase tracking-wider text-gray-500 font-bold mb-1'>Done when</p>
            {checks.length > 0 ? (
              <ul className='space-y-1'>
                {checks.map((check, i) => (
                  <li key={i} className='flex gap-2 text-xs text-gray-300'>
                    <span aria-hidden='true' className='mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-violet-400/70' />
                    <span className='min-w-0 break-words'>{check}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className='text-xs text-amber-500'>No checks yet — add some on the Tickets page before this can be made ready.</p>
            )}
          </div>

          {unmet.some(u => u.issue) && (
            <div>
              <p className='text-[10px] uppercase text-gray-500 font-bold mb-1'>Blocked on GitHub</p>
              {unmet.filter(u => u.issue).map(u => (
                <p key={u.issue} className='text-xs text-amber-400 break-words'>
                  <a href={u.url} target='_blank' rel='noreferrer'
                    className='underline underline-offset-2 rounded hover:text-amber-300 active:text-amber-500 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
                    {u.issue}
                  </a>{' '}
                  {u.title} — {u.status}
                </p>
              ))}
            </div>
          )}

          {prereqs.length > 0 && (
            <div>
              <p className='text-[10px] uppercase text-gray-500 font-bold mb-1'>Depends on</p>
              {prereqs.map(p => (
                <p key={p.id} className={'text-xs ' +
                  (unmet.some(u => !u.issue && u.id === p.id) ? 'text-amber-400' : 'text-gray-400')}>
                  #{p.id} {p.title} — {LANE_LABEL[p.status] ?? p.status}
                </p>
              ))}
            </div>
          )}

          <div>
            <p className='text-[10px] uppercase text-gray-500 font-bold mb-1'>Area</p>
            <p className='text-xs text-gray-400'>{ticket.area || 'Unassigned'}</p>
            <InlineEdit label='Change area' initial={ticket.area ?? ''} busy={busy}
              placeholder='empty to clear'
              onSave={area => onArea(ticket.id, area)} />
          </div>

          {ticket.awaiting_review && (
            <div>
              <p className='text-[10px] uppercase text-gray-500 font-bold mb-1'>Review</p>
              {ticket.review_stopped ? (
                <p className='text-xs text-amber-400'>
                  No verdict — {prose(ticket.review_stopped)}
                </p>
              ) : (
                <p className='text-xs text-gray-400'>
                  Review running — the verdict will appear here.
                </p>
              )}
              {ticket.review_stopped && <button disabled={busy || overBudget}
                onClick={() => onReview(ticket.id)}
                title={overBudget
                  ? 'This ticket has spent its budget. Raise it first; the review then runs on its own.'
                  : 'Check the run against this ticket’s acceptance criteria.'}
                className='mt-1.5 text-[11px] px-2 py-1 rounded bg-white/5 text-gray-300 hover:bg-white/10 disabled:opacity-40'>
                Run review
              </button>}
            </div>
          )}

          <ChangeStatus ticketId={ticket.id} status={ticket.status} onChanged={onChanged} />

        </div>
      )}

      <TechnicalDetails ticketId={ticket.id}
        defaultOpen={ticket.details_open === true}
        version={`${ticket.status}:${ticket.run_id}:${ticket.spent_usd}`}
        budgetUsd={limit}
        budgetControl={limit !== undefined && (
          <InlineEdit label='Change budget' initial={moneyInput(limit)} busy={busy}
            validate={budgetProblem}
            onSave={amount => onBudget(ticket.id, Number(amount))} />
        )}
        history={<TicketHistory ticketId={ticket.id} status={ticket.status} />} />
    </div>
  )
}

/** The roadmap's five states. Named in eng_crew/tickets.py; the server decides
 *  which one a ticket is in, so this is only how each one looks. */
const ROADMAP_LABEL: Record<RoadmapState, string> = {
  done: 'done', ready_to_start: 'ready to start', in_flight: 'in flight', blocked: 'blocked',
  rejected: 'rejected',
}

const ROADMAP_BADGE: Record<RoadmapState, string> = {
  done:           'bg-green-500/20 text-green-300',
  ready_to_start: 'bg-violet-500/20 text-violet-300',
  in_flight:      'bg-blue-500/20 text-blue-300',
  blocked:        'bg-amber-500/20 text-amber-300',
  rejected:       'bg-red-500/20 text-red-300',
}

function RoadmapCardView({ card, busy, onArea }: {
  card: RoadmapCard
  busy: boolean
  onArea: (id: number, area: string) => void
}) {
  return (
    <div className='bg-[#161927] rounded-lg border border-white/5 p-3 space-y-1.5'>
      <div className='flex items-start gap-2'>
        <span className='text-[10px] font-mono text-gray-600 shrink-0 pt-0.5'>#{card.id}</span>
        <p className='text-sm text-white flex-1 min-w-0'>{card.title}</p>
      </div>
      <div className='flex flex-wrap items-center gap-2'>
        <span className={'text-[10px] px-1.5 py-0.5 rounded font-bold uppercase ' + ROADMAP_BADGE[card.state]}>
          {ROADMAP_LABEL[card.state]}
        </span>
        <span className='text-[10px] text-gray-500'>{LANE_LABEL[card.status] ?? card.status}</span>
        <InlineEdit label='change area' initial={card.area} busy={busy}
          placeholder='empty to clear'
          onSave={area => onArea(card.id, area)}
          className='text-[10px] text-gray-600 hover:text-violet-300 disabled:opacity-40' />
      </div>
      {card.state === 'blocked' && (
        <p className='text-[11px] text-amber-400'>
          waits on {card.unmet_prerequisites.map(p => blockerName(p) + ' (' + p.status + ')').join(', ')}
        </p>
      )}
    </div>
  )
}

/** One column per area, prerequisites above whatever waits on them. The order
 *  and the states both come from the server — see eng_crew/tickets.py. */
function RoadmapView({ projectId }: { projectId: number }) {
  const [board, setBoard] = useState<Roadmap | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<number | null>(null)

  const load = useCallback(async () => {
    try { setBoard(await getRoadmap(projectId)) }
    catch (e) { setError(errorText(e)) }
  }, [projectId])

  useEffect(() => { load() }, [load])

  const handleArea = async (id: number, area: string) => {
    setBusy(id); setError('')
    try { await setTicketArea(id, area) }
    catch (e) { setError(errorText(e)) }
    finally { setBusy(null); await load() }
  }

  if (!board) {
    return <p className='text-sm text-gray-500 animate-pulse'>Loading roadmap…</p>
  }
  if (board.cards.length === 0) {
    return <p className='text-sm text-gray-500'>No tickets yet — plan the project to fill the roadmap.</p>
  }

  return (
    <div className='space-y-4'>
      <div className='flex flex-wrap gap-2'>
        {ROADMAP_STATES.filter(s => board.counts[s] > 0).map(s => (
          <span key={s} className={'text-[11px] px-2 py-0.5 rounded ' + ROADMAP_BADGE[s]}>
            {count(board.counts[s])} {ROADMAP_LABEL[s]}
          </span>
        ))}
      </div>

      {error && (
        <div className='p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-sm text-red-300'>{error}</div>
      )}

      <div className='grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4'>
        {board.groups.map(([area, cards]) => (
          <div key={area} className='space-y-2'>
            <div className='flex items-center justify-between px-1'>
              <p className='text-[10px] uppercase tracking-wider font-semibold text-gray-500'>{area}</p>
              <span className='text-[10px] text-gray-600 font-mono tabular-nums'>{count(cards.length)}</span>
            </div>
            {cards.map(c => (
              <RoadmapCardView key={c.id} card={c} busy={busy === c.id} onArea={handleArea} />
            ))}
          </div>
        ))}
      </div>
    </div>
  )
}

export default function ProjectTasks() {
  const { id } = useParams<{ id: string }>()
  const projectId = id ? parseInt(id) : NaN

  const [project, setProject] = useState<Project | null>(null)
  const [tickets, setTickets] = useState<Ticket[]>([])
  const [wip, setWip] = useState<Wip | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState<number | null>(null)
  const [error, setError] = useState('')
  // The ticket a refused action belonged to: its card shows the refusal too,
  // since the banner at the top is out of sight from a card further down.
  const [errorTicket, setErrorTicket] = useState<number | null>(null)
  // ?ticket=<id> — the ticket the Tickets page sent us to, opened on arrival.
  const [searchParams] = useSearchParams()
  const focusId = Number(searchParams.get('ticket')) || null
  const [planning, setPlanning] = useState(false)
  const [planningFailed, setPlanningFailed] = useState(false)
  const [goal, setGoal] = useState('')
  // Two views of the same tickets: the queue (by status) and the roadmap (by
  // area, in dependency order).
  const [tab, setTab] = useState<'queue' | 'roadmap'>('queue')

  const load = useCallback(async () => {
    if (isNaN(projectId)) return
    try {
      const queue = await getTicketQueue(projectId)
      setProject(queue.project)
      setTickets(queue.tickets)
      setWip(queue.wip)
      if (queue.tickets.length === 0) {
        const plan = await getProjectPlan(projectId)
        setPlanning(plan.planning)
        setPlanningFailed(!!plan.planning_failed)
        if (plan.error) setError(plan.error)
      } else {
        setPlanning(false)
        setPlanningFailed(false)
      }
    } catch (e) {
      setError(errorText(e))
    } finally {
      setLoading(false)
    }
  }, [projectId])

  useEffect(() => { load() }, [load])

  // Planning, builds and the review a landed build starts all finish out of
  // band; poll while any of them is live.
  const live = planning || tickets.some(t => t.status === 'in_progress'
    || (t.awaiting_review && !t.review_stopped) || t.resolving || t.diagnosing || t.pr_opening)
  useEffect(() => {
    if (!live) return
    const iv = setInterval(load, 4000)
    return () => clearInterval(iv)
  }, [live, load])

  const act = async (ticketId: number, fn: () => Promise<unknown>) => {
    setBusy(ticketId); setError(''); setErrorTicket(null)
    try { await fn() }
    catch (e) { setError(errorText(e)); setErrorTicket(ticketId) }
    finally { setBusy(null); await load() }
  }

  const handlePlan = async (fromClaudeMd: boolean) => {
    setError(''); setPlanning(true); setPlanningFailed(false)
    try {
      if (fromClaudeMd) await planFromClaudeMd(projectId)
      else await createProjectPlan(projectId, goal || project?.description || project?.name || 'Plan this project', true)
      setGoal('')
    } catch (e) {
      setPlanning(false)
      setError(errorText(e))
    }
    await load()
  }

  // 0 goes back to the default limit.
  const handleLimit = async (limit: number) => {
    setBusy(0); setError(''); setErrorTicket(null)
    try { await updateProject(projectId, { wip_limit: limit }) }
    catch (e) { setError(errorText(e)) }
    finally { setBusy(null); await load() }
  }

  const handleRunQueue = async () => {
    setError('')
    try {
      const result = await runQueue(projectId)
      if (result.refused.length > 0) {
        setError(result.refused[0].detail)
        setErrorTicket(result.refused[0].ticket_id)
      }
      else if (result.started.length === 0) setError('Nothing in the queue is ready to build.')
    } catch (e) {
      setError(errorText(e))
    }
    await load()
  }

  if (loading) return <div className='flex items-center justify-center h-64 text-gray-500 animate-pulse'>Loading tickets…</div>
  if (!project) return <div className='flex items-center justify-center h-64 text-red-400'>Project not found.</div>

  const lanes = LANES.map(status => ({ status, items: tickets.filter(t => t.status === status) }))
  const extras = (['rejected', 'shipped'] as TicketStatus[])
    .map(status => ({ status, items: tickets.filter(t => t.status === status) }))
    .filter(l => l.items.length > 0)

  return (
    <div className='p-6 max-w-7xl mx-auto space-y-6'>
      <nav className='flex items-center gap-2 text-sm'>
        <Link to='/projects' className='text-gray-500 hover:text-white transition-colors'>Projects</Link>
        <span className='text-gray-700'>/</span>
        <span className='text-white font-medium'>{project.name}</span>
      </nav>

      <div className='flex flex-wrap items-end justify-between gap-4'>
        <div>
          <h1 className='text-2xl font-bold text-white'>
            {tab === 'queue' ? 'Ticket queue' : 'Roadmap'}
          </h1>
          <p className='text-gray-400 text-sm mt-1'>
            {tab === 'queue'
              ? (project.description || `Continuous queue for ${project.name}.`)
              : 'Every ticket by area, prerequisites first.'}
          </p>
        </div>
        {tab === 'queue' && <button onClick={handleRunQueue}
          disabled={!wip || wip.slots <= 0
                    || tickets.every(t => t.status !== 'ready')
                    || tickets.some(t => t.status === 'in_progress')}
          title='Builds the highest-priority ready ticket.'
          className='px-4 py-2 rounded-lg bg-violet-600 hover:bg-violet-500 text-white text-sm disabled:opacity-40'>
          Run queued work
        </button>}
      </div>

      <SharedSwitch key={project.id} project={project} onChanged={load} />

      <GitHubImport key={'github-' + project.id} project={project} onChanged={load} />

      <div className='flex gap-1 border-b border-white/5'>
        {(['queue', 'roadmap'] as const).map(name => (
          <button key={name} onClick={() => setTab(name)}
            className={'px-3 py-2 text-sm -mb-px border-b-2 transition-colors ' + (
              tab === name
                ? 'border-violet-500 text-white'
                : 'border-transparent text-gray-500 hover:text-gray-300')}>
            {name === 'queue' ? 'Queue' : 'Roadmap'}
          </button>
        ))}
      </div>

      {wip && <WipBar wip={wip} project={project} busy={busy === 0} onLimit={handleLimit} />}

      {error && (
        <div className='p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-sm text-red-300'>
          {error}
        </div>
      )}

      {tab === 'roadmap' && <RoadmapView projectId={projectId} />}

      {tab === 'queue' && tickets.length === 0 && (
        <div className='p-8 bg-[#161927] rounded-2xl border border-dashed border-white/10 space-y-4'>
          {planning ? (
            <div className='text-center'>
              <div className='w-6 h-6 border-2 border-blue-400 border-t-transparent rounded-full animate-spin mx-auto mb-4' />
              <p className='text-white font-medium'>Planning…</p>
              <p className='text-xs text-gray-500 mt-1'>Breaking the goal into tickets with acceptance criteria.</p>
            </div>
          ) : (
            <>
              <p className='text-gray-400 text-sm'>
                {planningFailed
                  ? 'The planner finished without producing any tickets.'
                  : 'No tickets yet. Plan the project to fill the queue.'}
              </p>
              <textarea value={goal} onChange={e => setGoal(e.target.value)} rows={3}
                placeholder='What should this project achieve next?'
                className='w-full bg-white/5 border border-white/10 rounded-lg px-3 py-2 text-sm text-white placeholder:text-gray-500 focus:outline-none focus:border-violet-500 resize-none' />
              <div className='flex gap-2'>
                <button onClick={() => handlePlan(false)}
                  className='px-4 py-2 rounded-lg bg-violet-600 hover:bg-violet-500 text-white text-sm'>
                  Plan project
                </button>
                <button onClick={() => handlePlan(true)}
                  className='px-4 py-2 rounded-lg bg-white/5 text-gray-300 hover:bg-white/10 text-sm'>
                  Plan from CLAUDE.md
                </button>
              </div>
            </>
          )}
        </div>
      )}

      {tab === 'queue' && tickets.length > 0 && (
        <div className='grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4'>
          {[...lanes, ...extras].map(lane => (
            <div key={lane.status} className='space-y-2'>
              <div className='flex items-center justify-between px-1'>
                <p className='text-[10px] uppercase tracking-wider font-semibold text-gray-500'>
                  {LANE_LABEL[lane.status]}
                </p>
                <span className='text-[10px] text-gray-600 font-mono tabular-nums'>{count(lane.items.length)}</span>
              </div>
              {lane.items.length === 0
                ? <p className='text-[11px] text-gray-700 italic px-1'>empty</p>
                : lane.items.map(t => (
                    <TicketCard key={t.id} ticket={t} busy={busy === t.id}
                      focus={focusId === t.id}
                      error={errorTicket === t.id ? error : ''}
                      onMove={(tid, status) => act(tid, () => moveTicket(tid, status))}
                      onRun={tid => act(tid, () => runTicket(tid))}
                      onBudget={(tid, amount) => act(tid, () => setTicketBudget(tid, amount))}
                      onArea={(tid, area) => act(tid, () => setTicketArea(tid, area))}
                      onReview={tid => act(tid, () => reviewTicket(tid))}
                      onResolve={tid => act(tid, () => resolveConflicts(tid))}
                      onDiagnose={tid => act(tid, () => diagnoseTicket(tid))}
                      onApprove={tid => act(tid, () => approveTicket(tid, 'approved from the project board'))}
                      onPullRequest={tid => act(tid, () => openPullRequest(tid))}
                      onChanged={load} />
                  ))}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
