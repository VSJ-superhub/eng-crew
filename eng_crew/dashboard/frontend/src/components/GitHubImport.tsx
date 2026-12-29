import { useState } from 'react'
import type { FormEvent } from 'react'
import { ApiError, updateProject } from '../api/client'
import type { Project } from '../api/client'

/** The API says why it refused as {"error": "..."}. */
function reason(e: unknown): string {
  if (e instanceof ApiError) {
    try { return JSON.parse(e.body).error ?? e.body } catch { return e.body }
  }
  return 'The setting was not saved. Check that the dashboard is running, then try again.'
}

function Switch({ on, disabled, labelledBy, describedBy, onClick }: {
  on: boolean
  disabled: boolean
  labelledBy: string
  describedBy: string
  onClick: () => void
}) {
  return (
    <div className='flex shrink-0 items-center gap-2'>
      <span aria-hidden='true' className='w-6 text-right text-xs text-gray-400'>{on ? 'On' : 'Off'}</span>
      <button type='button' role='switch' aria-checked={on} aria-labelledby={labelledBy}
        aria-describedby={describedBy} disabled={disabled} onClick={onClick}
        className={'relative h-6 w-11 rounded-full transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300 active:brightness-90 disabled:cursor-not-allowed disabled:opacity-40 '
          + (on ? 'bg-violet-600 hover:bg-violet-500' : 'bg-white/15 hover:bg-white/25')}>
        <span className={'absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform '
          + (on ? 'translate-x-5' : '')} />
      </button>
    </div>
  )
}

/** Whether your assigned GitHub issues become backlog tickets here, and which
 *  `gh` account reads them (eng_crew/github_sync.py), and whether a finished
 *  ticket gets a pull request (eng_crew/pull_requests.py). Shared projects only. */
export default function GitHubImport({ project, onChanged }: {
  project: Project
  onChanged: () => Promise<void>
}) {
  const shared = !!project.shared
  const on = shared && !!project.github_sync
  const saved = project.github_account ?? ''
  const [account, setAccount] = useState(saved)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const save = async (change: Partial<Project>) => {
    setBusy(true); setError('')
    try {
      await updateProject(project.id, change)
      await onChanged()
    } catch (e) {
      setError(reason(e))
    } finally {
      setBusy(false)
    }
  }

  const saveAccount = (event: FormEvent) => {
    event.preventDefault()
    save({ github_account: account.trim() })
  }

  return (
    <section className='rounded-xl border border-white/5 bg-[#161927] p-4 space-y-3'>
      <div className='flex items-start justify-between gap-4'>
        <div className='min-w-0'>
          <h2 id='github-title' className='text-sm font-semibold text-white'>GitHub issues</h2>
          <p id='github-help' className='mt-1 text-xs text-gray-400'>
            {!shared
              ? 'Turn on Shared project first. Then your assigned issues can become tickets here.'
              : on
              ? 'Open issues assigned to you arrive in the backlog. Builds start from the newest default branch on GitHub.'
              : 'Turn this on to add your assigned issues to the backlog. You still approve each ticket.'}
          </p>
        </div>
        <Switch on={on} disabled={busy || !shared} labelledBy='github-title'
          describedBy='github-help' onClick={() => save({ github_sync: !on })} />
      </div>

      {on && (
        <div className='flex items-start justify-between gap-4 border-t border-white/5 pt-3'>
          <div className='min-w-0'>
            <h3 id='pr-title' className='text-xs font-medium text-gray-200'>Pull requests</h3>
            <p id='pr-help' className='mt-1 text-xs text-gray-400'>
              {project.auto_pr
                ? 'A ticket that passes its checks and review gets a pull request. A different person merges it.'
                : 'Turn this on to open a pull request for each ticket that passes its checks and review.'}
            </p>
          </div>
          <Switch on={!!project.auto_pr} disabled={busy} labelledBy='pr-title'
            describedBy='pr-help' onClick={() => save({ auto_pr: !project.auto_pr })} />
        </div>
      )}

      {on && (
        <form onSubmit={saveAccount} className='border-t border-white/5 pt-3'>
          <label htmlFor='github-account' className='block text-xs font-medium text-gray-300'>
            GitHub account
          </label>
          <div className='mt-1 flex flex-wrap items-center gap-2'>
            <input id='github-account' value={account} autoComplete='off' spellCheck={false}
              aria-describedby='github-account-help' placeholder='Active gh account'
              onChange={e => setAccount(e.target.value)}
              className='w-56 max-w-full rounded border border-white/10 bg-black/30 px-2 py-1 text-xs text-gray-200 placeholder:text-gray-500 hover:border-white/20 focus:border-violet-500 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300' />
            <button type='submit' disabled={busy || account.trim() === saved}
              className='rounded bg-violet-600 px-3 py-1 text-xs text-white hover:bg-violet-500 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300 active:brightness-90 disabled:opacity-40'>
              Save
            </button>
          </div>
          <p id='github-account-help' className='mt-1 text-[11px] text-gray-400'>
            Fill this in only if you have more than one login. Give the account name, not a token.
          </p>
        </form>
      )}

      {error && <p role='alert' className='text-xs text-red-300'>{error}</p>}
    </section>
  )
}
