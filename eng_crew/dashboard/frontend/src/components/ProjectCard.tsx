import { Link } from 'react-router-dom'
import type { ProjectOverview } from '../api/client'

/** How many tickets that need approval a card names. */
const SHOWN = 3

/** "3 hours ago", with the full date on hover. */
function since(iso: string): string {
  const minutes = Math.round((Date.now() - new Date(iso).getTime()) / 60000)
  if (minutes < 1) return 'just now'
  const [amount, unit]: [number, Intl.RelativeTimeFormatUnit] =
    minutes < 60 ? [minutes, 'minute']
    : minutes < 60 * 24 ? [Math.round(minutes / 60), 'hour']
    : minutes < 60 * 24 * 30 ? [Math.round(minutes / (60 * 24)), 'day']
    : [Math.round(minutes / (60 * 24 * 30)), 'month']
  return new Intl.RelativeTimeFormat('en', { numeric: 'auto' }).format(-amount, unit)
}

function Count({ label, value }: { label: string; value: number }) {
  return (
    <div className='rounded-md bg-[#0f1117] px-2 py-2 text-center'>
      <dd className={'text-xl font-semibold tabular-nums ' + (value ? 'text-[#e2e8f0]' : 'text-[#64748b]')}>
        {value.toLocaleString()}
      </dd>
      <dt className='text-[11px] text-[#94a3b8]'>{label}</dt>
    </div>
  )
}

/** One project's status. The card opens the project; a ticket that needs
 *  approval opens that ticket. */
export default function ProjectCard({ project }: { project: ProjectOverview }) {
  const { counts, autopilot, last_activity } = project
  const current = project.building[0]
  const more = project.building.length - 1
  const paused = autopilot.enabled && autopilot.paused_until_text

  return (
    <div
      className='relative flex min-w-0 flex-col gap-4 rounded-xl border border-white/5 bg-[#161927] p-4 shadow-md shadow-black/20 transition hover:-translate-y-0.5 hover:border-violet-400/40 hover:shadow-lg hover:shadow-black/30 active:translate-y-0 focus-within:border-violet-400/40'>
      <div className='flex items-start justify-between gap-3'>
        <h3 className='min-w-0 break-words text-base font-semibold text-white'>
          {/* Stretched over the card, so the whole of it is one target. */}
          <Link to={`/projects/${project.id}/tasks`}
            className='rounded after:absolute after:inset-0 after:rounded-xl focus:outline-none focus-visible:after:ring-2 focus-visible:after:ring-violet-300'>
            {project.name}
          </Link>
        </h3>
        <span className={'shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium ' + (
          paused ? 'bg-amber-500/15 text-amber-300'
          : autopilot.enabled ? 'bg-violet-500/20 text-violet-200'
          : 'bg-white/5 text-[#94a3b8]')}>
          {paused ? 'Autopilot paused' : autopilot.enabled ? 'Autopilot on' : 'Autopilot off'}
        </span>
      </div>
      {paused && <p className='-mt-2 text-xs text-amber-300'>Until {autopilot.paused_until_text}</p>}

      <div>
        <p className='text-[11px] font-semibold uppercase tracking-wider text-[#94a3b8]'>Building now</p>
        {current ? (
          <p className='mt-0.5 flex items-center gap-2 text-sm text-[#e2e8f0]'>
            <span aria-hidden='true' className='h-2 w-2 shrink-0 animate-pulse rounded-full bg-blue-400' />
            <span className='min-w-0 truncate'>
              <span className='font-mono text-xs font-normal text-[#94a3b8]'>#{current.ticket_id}</span>{' '}
              {current.name}
            </span>
            {more > 0 && <span className='shrink-0 text-xs text-[#94a3b8]'>+{more} more</span>}
          </p>
        ) : (
          <p className='mt-0.5 text-sm text-[#94a3b8]'>Nothing is building.</p>
        )}
      </div>

      <dl className='grid grid-cols-3 gap-2'>
        <Count label='Ready' value={counts.ready} />
        <Count label='In progress' value={counts.in_progress} />
        <Count label='Done' value={counts.done} />
      </dl>

      <div>
        <p className='text-[11px] font-semibold uppercase tracking-wider text-[#94a3b8]'>Next to start</p>
        {project.next
          ? <p className='mt-0.5 truncate text-sm text-[#e2e8f0]'>
              <span className='font-mono text-xs font-normal text-[#94a3b8]'>#{project.next.ticket_id}</span>{' '}
              {project.next.name}
            </p>
          : <p className='mt-0.5 text-sm text-[#94a3b8]'>No ticket is ready.</p>}
      </div>

      {project.to_approve.length > 0 && (
        <div>
          <p className='text-[11px] font-semibold uppercase tracking-wider text-amber-300'>Needs your approval</p>
          <ul className='mt-0.5 space-y-0.5'>
            {project.to_approve.slice(0, SHOWN).map(t => (
              <li key={t.ticket_id} className='relative z-10'>
                <Link to={`/projects/${project.id}/tasks?ticket=${t.ticket_id}`}
                  className='block truncate rounded py-0.5 text-sm text-[#e2e8f0] underline decoration-white/20 underline-offset-2 transition-colors hover:text-amber-200 hover:decoration-amber-300 active:text-amber-300 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
                  <span className='font-mono text-xs font-normal text-[#94a3b8]'>#{t.ticket_id}</span>{' '}
                  {t.name}
                </Link>
              </li>
            ))}
          </ul>
          {project.to_approve.length > SHOWN && (
            <p className='mt-0.5 text-xs text-[#94a3b8]'>+{project.to_approve.length - SHOWN} more</p>
          )}
        </div>
      )}

      <p className='mt-auto text-xs text-[#94a3b8]'
        title={last_activity ? new Date(last_activity).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : undefined}>
        {last_activity ? `Last activity ${since(last_activity)}` : 'No activity yet'}
      </p>
    </div>
  )
}
