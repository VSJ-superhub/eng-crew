import { useCallback, useEffect, useId, useRef, useState } from 'react'
import type { FormEvent, KeyboardEvent } from 'react'
import { ApiError, changeTicketStatus, getStatusChoices } from '../api/client'
import type { StatusChoices, TicketStatus } from '../api/client'
import { prose } from '../format'

/** A refusal arrives as {"error": "..."}; show the server's own reason. */
function errorText(e: unknown): string {
  if (e instanceof ApiError) {
    try { return prose(JSON.parse(e.body || '{}').error ?? e.body) } catch { return prose(e.body) }
  }
  return String(e)
}

const RING = 'focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-300 disabled:opacity-40 disabled:cursor-not-allowed transition-colors'
const QUIET = 'text-xs px-3 py-1.5 rounded bg-white/5 text-gray-300 hover:bg-white/10 active:bg-white/[0.15] ' + RING
const FIELD = 'mt-1 block w-full min-w-0 rounded-md bg-[#0f1117] border border-white/10 px-2.5 py-1.5 text-sm text-gray-100 hover:border-white/20 placeholder:text-gray-500 ' + RING

/** A person correcting a ticket's status by hand. The server decides what is
 *  offered, which steps need a reason and why a change is refused. */
export default function ChangeStatus({ ticketId, status, onChanged, className = '' }: {
  ticketId: number
  /** The ticket's present status; the choices are read again when it moves. */
  status: string
  onChanged: () => void
  className?: string
}) {
  const [open, setOpen] = useState(false)
  const [options, setOptions] = useState<StatusChoices | null>(null)
  const [target, setTarget] = useState<TicketStatus | ''>('')
  const [reason, setReason] = useState('')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const id = useId()
  const trigger = useRef<HTMLButtonElement>(null)
  const select = useRef<HTMLSelectElement>(null)
  const returnFocus = useRef(false)

  const load = useCallback(async () => {
    setError(''); setOptions(null); setTarget('')
    try { setOptions(await getStatusChoices(ticketId)) }
    catch (e) { setError(errorText(e)) }
  }, [ticketId])

  useEffect(() => { if (open) load() }, [open, status, load])
  useEffect(() => { if (options) select.current?.focus() }, [options])
  useEffect(() => {
    if (!open && returnFocus.current) { returnFocus.current = false; trigger.current?.focus() }
  }, [open])

  const close = () => {
    returnFocus.current = true
    setOpen(false); setOptions(null); setTarget(''); setReason(''); setError('')
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (!target || saving) return
    setSaving(true); setError('')
    try {
      await changeTicketStatus(ticketId, target, reason.trim())
      close()
      onChanged()
    } catch (e) { setError(errorText(e)) }
    finally { setSaving(false) }
  }

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key === 'Escape') close()
  }

  if (!open) {
    return (
      <div className={className}>
        <button ref={trigger} type='button' aria-expanded={false}
          onClick={() => setOpen(true)} className={QUIET}>
          Change status
        </button>
      </div>
    )
  }

  const chosen = options?.options.find(o => o.status === target)

  return (
    <form onSubmit={submit} onKeyDown={onKeyDown} aria-label={`Change status of ticket ${ticketId}`}
      className={'w-full rounded-lg border border-white/10 bg-white/[0.03] p-3 space-y-3 shadow-sm shadow-black/30 ' + className}>
      <p className='text-sm font-semibold text-white'>
        Change status
        {options && <span className='ml-2 text-xs font-normal text-gray-400'>now {options.current.label}</span>}
      </p>

      {!options && !error && (
        <div role='status' className='space-y-2 animate-pulse'>
          <span className='sr-only'>Loading statuses</span>
          <div className='h-3 w-20 rounded bg-white/10' />
          <div className='h-8 w-full rounded-md bg-white/5' />
        </div>
      )}

      {options && (
        <>
          {options.refusal && (
            <p className='text-xs text-amber-300 break-words'>Not now: {prose(options.refusal)}.</p>
          )}
          <div>
            <label htmlFor={id + 'status'} className='text-xs font-medium text-gray-300'>New status</label>
            <select ref={select} id={id + 'status'} value={target} className={FIELD}
              onChange={e => { setTarget(e.target.value as TicketStatus); setError('') }}>
              <option value='' disabled>Choose a status</option>
              {options.options.map(o => <option key={o.status} value={o.status}>{o.label}</option>)}
            </select>
          </div>
          <div>
            <label htmlFor={id + 'reason'} className='text-xs font-medium text-gray-300'>
              Reason{' '}
              <span className='font-normal text-gray-400'>
                {chosen?.needs_reason ? '(required for this step)' : '(optional)'}
              </span>
            </label>
            <input id={id + 'reason'} value={reason} className={FIELD}
              aria-required={chosen?.needs_reason === true}
              placeholder='For example: merged by hand'
              onChange={e => setReason(e.target.value)} />
          </div>
          {target === 'ready' && options.autopilot && (
            <p role='status' className='rounded-md border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-200'>
              Autopilot is on for this project. It can build this ticket after you make it Ready.
            </p>
          )}
        </>
      )}

      {error && (
        <p role='alert' className='rounded-md border border-red-500/30 bg-red-500/10 px-2.5 py-1.5 text-xs text-red-300 break-words'>
          {error}
        </p>
      )}

      <div className='flex flex-wrap gap-2'>
        {options ? (
          <button type='submit' disabled={!target || saving || !!options.refusal}
            className={'text-xs font-medium px-3 py-1.5 rounded bg-violet-600 text-white hover:bg-violet-500 active:bg-violet-700 ' + RING}>
            {saving ? 'Saving…' : 'Save status'}
          </button>
        ) : error && (
          <button type='button' onClick={load} className={QUIET}>Try again</button>
        )}
        <button type='button' onClick={close} className={QUIET}>Cancel</button>
      </div>
    </form>
  )
}
