import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { getOverview } from '../api/client'
import type { Overview, WaitingItem } from '../api/client'
import ProjectCard from '../components/ProjectCard'
import { count, prose } from '../format'

const REFRESH_MS = 5000

const KIND: Record<WaitingItem['kind'], { label: string; tone: string }> = {
  approval:      { label: 'Approval',       tone: 'bg-amber-500/15 text-amber-300' },
  clarification: { label: 'Question',       tone: 'bg-amber-500/15 text-amber-300' },
  failed:        { label: 'Build failed',   tone: 'bg-red-500/15 text-red-300' },
  review:        { label: 'Review',         tone: 'bg-violet-500/20 text-violet-200' },
  budget:        { label: 'Budget',         tone: 'bg-orange-500/15 text-orange-300' },
  conflict:      { label: 'Merge conflict', tone: 'bg-indigo-500/20 text-indigo-200' },
}

/** A run that waits for an answer opens the run; anything else, the ticket. */
function linkFor(item: WaitingItem): string {
  if (item.run_id !== null) return `/run/${item.run_id}`
  return `/projects/${item.project_id}/tasks?ticket=${item.ticket_id}`
}

function WaitingItems({ items }: { items: WaitingItem[] }) {
  return (
    <ul className='divide-y divide-white/5 overflow-hidden rounded-xl border border-amber-500/20 bg-[#161927] shadow-md shadow-black/20'>
      {items.map(item => (
        <li key={`${item.kind}-${item.ticket_id}-${item.run_id}`}>
          <Link to={linkFor(item)}
            className='flex flex-col gap-1 px-4 py-3 transition-colors hover:bg-white/5 active:bg-white/10 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-violet-300 sm:flex-row sm:items-center sm:gap-4'>
            <span className={'w-fit shrink-0 rounded px-2 py-0.5 text-[11px] font-semibold sm:w-28 sm:text-center ' + KIND[item.kind].tone}>
              {KIND[item.kind].label}
            </span>
            <span className='min-w-0 flex-1'>
              <span className='block truncate text-sm font-medium text-white'>
                {item.ticket_id !== null && <><span className='font-mono text-xs font-normal text-[#94a3b8]'>#{item.ticket_id}</span>{' '}</>}
                {item.name}
              </span>
              <span className='block break-words text-xs text-[#94a3b8]'>{prose(item.reason)}</span>
            </span>
            <span className='shrink-0 text-xs text-[#94a3b8]'>{item.project_name}</span>
          </Link>
        </li>
      ))}
    </ul>
  )
}

function WaitingList({ waiting }: { waiting: WaitingItem[] }) {
  const recent = waiting.filter(i => !i.older)
  const older = waiting.filter(i => i.older)
  return (
    <section aria-labelledby='waiting-heading' className='space-y-3'>
      <h2 id='waiting-heading' className='flex items-center gap-2 text-lg font-semibold text-white'>
        Waiting on you
        {recent.length > 0 && (
          <span className='rounded-full bg-amber-500 px-2 py-0.5 text-xs font-bold text-black tabular-nums'>
            {count(recent.length)}
          </span>
        )}
      </h2>
      {recent.length === 0 ? (
        <p className='text-sm text-[#94a3b8]'>{older.length === 0 ? 'Nothing is waiting on you.' : 'Nothing new is waiting on you.'}</p>
      ) : (
        <WaitingItems items={recent} />
      )}
      {older.length > 0 && (
        <details>
          <summary className='w-fit cursor-pointer select-none rounded px-1 text-sm font-medium text-[#94a3b8] transition-colors hover:text-white active:text-violet-300 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
            Older than 7 days ({count(older.length)})
          </summary>
          <div className='mt-3'><WaitingItems items={older} /></div>
        </details>
      )}
    </section>
  )
}

/** The page's own shape, greyed, while the first read is on its way. */
function Loading() {
  return (
    <div aria-busy='true' aria-label='Loading project status' className='space-y-8 animate-pulse'>
      <div className='space-y-3'>
        <div className='h-6 w-40 rounded bg-[#161927]' />
        <div className='h-32 rounded-xl bg-[#161927]' />
      </div>
      <div className='grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3'>
        {[0, 1, 2].map(i => <div key={i} className='h-72 rounded-xl bg-[#161927]' />)}
      </div>
    </div>
  )
}

export default function Dashboard() {
  const [data, setData] = useState<Overview | null>(null)
  const [failed, setFailed] = useState(false)

  const load = useCallback(async () => {
    try {
      setData(await getOverview())
      setFailed(false)
    } catch (e) {
      console.error('overview failed', e)
      setFailed(true)
    }
  }, [])

  // The next read starts only after the last one answered.
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout>
    let stopped = false
    const tick = async () => {
      await load()
      if (!stopped) timer = setTimeout(tick, REFRESH_MS)
    }
    tick()
    return () => { stopped = true; clearTimeout(timer) }
  }, [load])

  const recent = data?.projects.filter(p => !p.quiet) ?? []
  const quiet = data?.projects.filter(p => p.quiet) ?? []

  return (
    <div className='mx-auto max-w-6xl space-y-8'>
      <div className='flex flex-wrap items-center justify-between gap-3'>
        <div>
          <h1 className='text-2xl font-bold text-[#e2e8f0]'>Dashboard</h1>
          <p className='mt-0.5 text-sm text-[#94a3b8]'>The status of your projects.</p>
        </div>
        <Link to='/intake' className='rounded-md bg-violet-600 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-violet-500 active:bg-violet-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>+ New Task</Link>
      </div>

      {failed && (
        <div role='alert' className='flex flex-wrap items-center justify-between gap-3 rounded-lg border border-red-700/50 bg-red-900/30 p-3 text-sm text-red-300'>
          <span>
            {data
              ? 'The status did not update. This page shows the last status that it read.'
              : 'The status did not load. Make sure that the dashboard server runs.'}
          </span>
          <button type='button' onClick={load}
            className='rounded bg-white/10 px-3 py-1 text-white transition-colors hover:bg-white/20 active:bg-white/5 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
            Try again
          </button>
        </div>
      )}

      {!data && !failed && <Loading />}

      {data && (
        <>
          <WaitingList waiting={data.waiting} />

          <section aria-labelledby='projects-heading' className='space-y-3'>
            <h2 id='projects-heading' className='text-lg font-semibold text-white'>Projects</h2>
            {data.projects.length === 0 ? (
              <div className='rounded-xl border border-dashed border-white/10 bg-[#161927] p-8 text-center'>
                <p className='text-sm font-medium text-white'>No projects yet</p>
                <p className='mt-1 text-sm text-[#94a3b8]'>Add a project to see its status here.</p>
                <Link to='/projects' className='mt-4 inline-block rounded-md bg-violet-600 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-violet-500 active:bg-violet-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
                  Add a project
                </Link>
              </div>
            ) : recent.length === 0 ? (
              <p className='text-sm text-[#94a3b8]'>No project had activity in the last 7 days.</p>
            ) : (
              <div className='grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3'>
                {recent.map(p => <ProjectCard key={p.id} project={p} />)}
              </div>
            )}

            {quiet.length > 0 && (
              <details className='group pt-2'>
                <summary className='w-fit cursor-pointer select-none rounded px-1 text-sm font-medium text-[#94a3b8] transition-colors hover:text-white active:text-violet-300 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300'>
                  Quiet projects ({count(quiet.length)})
                </summary>
                <div className='mt-3 grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3'>
                  {quiet.map(p => <ProjectCard key={p.id} project={p} />)}
                </div>
              </details>
            )}
          </section>
        </>
      )}
    </div>
  )
}
