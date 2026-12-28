import { prose } from '../format'

/** A ticket that waits on a person: why, and the one action that moves it on.
 *  By default that is Approve → Done, for a ticket in review that the reviewer
 *  could not carry to done. When the server would refuse that approval,
 *  `blocked` says why and the action is to build the ticket again. */
export default function WaitingOnYou({
  reason, busy, onApprove, blocked, onBuild, className = '', label = 'Approve → Done',
  hint = 'Move this ticket through QA to done, credited to you.',
}: {
  reason: string
  busy: boolean
  onApprove: () => void
  blocked?: string | null
  onBuild?: () => void
  className?: string
  label?: string
  hint?: string
}) {
  return (
    <div role='status'
      className={'flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-md border border-amber-500/20 bg-amber-500/[0.07] px-2.5 py-1.5 shadow-sm shadow-black/20 ' + className}>
      <div className='flex-1 min-w-[10rem]'>
        <p className='text-[10px] uppercase tracking-wider font-semibold text-amber-300/90'>
          Waiting on you
        </p>
        <p className='text-xs text-amber-100/90 break-words'>{prose(reason)}</p>
        {blocked && <p className='mt-1 text-xs text-[#94a3b8] break-words'>{prose(blocked)}</p>}
      </div>
      <button type='button' disabled={busy} onClick={blocked ? onBuild : onApprove}
        title={blocked ? 'Start a new build of this ticket. It spends from the ticket’s budget.' : hint}
        className='shrink-0 text-[11px] font-medium px-2.5 py-1 rounded bg-violet-600 text-white transition-colors hover:bg-violet-500 active:bg-violet-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300 focus-visible:ring-offset-1 focus-visible:ring-offset-[#161927] disabled:opacity-40 disabled:cursor-not-allowed'>
        {busy ? 'Please wait…' : blocked ? 'Build again' : label}
      </button>
    </div>
  )
}
