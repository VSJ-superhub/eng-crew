import { useState } from 'react'
import { updateProject } from '../api/client'
import type { Project } from '../api/client'

/** Whether other people work on this project's repository too. On, its lessons
 *  and those of the other projects stay apart (eng_crew/tracker.py). */
export default function SharedSwitch({ project, onChanged }: {
  project: Project
  onChanged: () => Promise<void>
}) {
  const on = !!project.shared
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)

  const toggle = async () => {
    setBusy(true); setFailed(false)
    try {
      await updateProject(project.id, { shared: !on })
      await onChanged()
    } catch {
      setFailed(true)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className='flex items-start justify-between gap-4 rounded-xl border border-white/5 bg-[#161927] p-4'>
      <div className='min-w-0'>
        <h2 id='shared-title' className='text-sm font-semibold text-white'>Shared project</h2>
        <p id='shared-help' className='mt-1 text-xs text-gray-400'>
          {on
            ? 'Other people work on this repository too. Work here uses lessons from this project only, and no other project gets them.'
            : 'Turn this on if other people work on this repository too. Lessons from your other projects then stay out of it, and its lessons stay here.'}
        </p>
        {failed && (
          <p role='alert' className='mt-2 text-xs text-red-300'>
            The setting was not saved. Check that the dashboard is running, then try again.
          </p>
        )}
      </div>
      <div className='flex shrink-0 items-center gap-2'>
        <span aria-hidden='true' className='w-6 text-right text-xs text-gray-400'>{on ? 'On' : 'Off'}</span>
        <button type='button' role='switch' aria-checked={on} aria-labelledby='shared-title'
          aria-describedby='shared-help' disabled={busy} onClick={toggle}
          className={'relative h-6 w-11 rounded-full transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300 active:brightness-90 disabled:cursor-wait disabled:opacity-40 '
            + (on ? 'bg-violet-600 hover:bg-violet-500' : 'bg-white/15 hover:bg-white/25')}>
          <span className={'absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform '
            + (on ? 'translate-x-5' : '')} />
        </button>
      </div>
    </section>
  )
}
