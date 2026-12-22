/** A ticket that a person must approve. By default that is a ticket in review that the reviewer could not carry to done — it saw part
 *  of the diff, could not run, or asked for changes. Says why in a few words
 *  and offers the one action that moves it on: Approve → Done, which the
 *  server refuses (with its reason) when the run missed the verification gate. */
export default function WaitingOnYou({
  reason, busy, onApprove, className = '', label = 'Approve → Done',
  hint = 'Move this ticket through QA to done, credited to you. Refused if the run did not pass the verification gate.',
}: {
  reason: string
  busy: boolean
  onApprove: () => void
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
        <p className='text-xs text-amber-100/90 break-words'>{reason}</p>
      </div>
      <button type='button' disabled={busy} onClick={onApprove}
        title={hint}
        className='shrink-0 text-[11px] font-medium px-2.5 py-1 rounded bg-violet-600 text-white transition-colors hover:bg-violet-500 active:bg-violet-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300 focus-visible:ring-offset-1 focus-visible:ring-offset-[#161927] disabled:opacity-40 disabled:cursor-not-allowed'>
        {busy ? 'Approving…' : label}
      </button>
    </div>
  )
}
