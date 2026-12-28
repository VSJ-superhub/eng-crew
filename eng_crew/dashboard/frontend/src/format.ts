/** How the dashboard shows money, durations, counts, percentages and dates.
 *
 *  Every page reads these, so a figure looks the same wherever it is. The
 *  language is English like the rest of the interface; the time zone is the
 *  reader's own. Imports nothing, and uses only type syntax that can be
 *  stripped, so the tests can run it in Node as it is. */

export const NOT_AVAILABLE = 'Not available'

type Value = number | null | undefined

const known = (n: Value): n is number => typeof n === 'number' && Number.isFinite(n)

const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })
const whole = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 })
const places = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 })
const share = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 0 })
const moment = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit',
})

/** $1,234.50 — `<$0.01` below one cent. */
export function money(n: Value): string {
  if (!known(n)) return NOT_AVAILABLE
  if (n > 0 && n < 0.01) return '<$0.01'
  return usd.format(n || 0)
}

/** An amount as a form field takes it: digits only. */
export function moneyInput(n: number): string {
  return n.toFixed(2)
}

/** 1,234 */
export function count(n: Value): string {
  return known(n) ? whole.format(n) : NOT_AVAILABLE
}

/** "1 run", "1,500 runs". */
export function counted(n: number, one: string, many = one + 's'): string {
  return `${count(n)} ${n === 1 ? one : many}`
}

/** A ratio or an average: at most two places. */
export function decimal(n: Value): string {
  if (!known(n)) return NOT_AVAILABLE
  if (n > 0 && n < 0.01) return '<0.01'
  return places.format(n)
}

/** A share of one as a percentage: 0.87 is 87%. Only none is 0% and only all
 *  is 100%. */
export function percent(rate: Value): string {
  if (!known(rate)) return NOT_AVAILABLE
  if (rate > 0 && rate < 0.01) return '<1%'
  if (rate > 0.99 && rate < 1) return '>99%'
  return share.format(rate)
}

/** 350ms, 45s, 4m 36s, 2h 5m or 3d 4h, from seconds. */
export function duration(seconds: Value): string {
  if (!known(seconds) || seconds < 0) return NOT_AVAILABLE
  if (seconds === 0) return '0s'
  const ms = Math.round(seconds * 1000)
  if (ms < 1000) return ms < 1 ? '<1ms' : `${ms}ms`
  // Each unit is chosen after rounding, so 59.7s is 1m 0s and never 60s.
  const secs = Math.round(seconds)
  if (secs < 60) return `${secs}s`
  if (secs < 3600) return `${Math.floor(secs / 60)}m ${secs % 60}s`
  const mins = Math.round(seconds / 60)
  if (mins < 24 * 60) return `${Math.floor(mins / 60)}h ${mins % 60}m`
  const hours = Math.round(seconds / 3600)
  return `${count(Math.floor(hours / 24))}d ${hours % 24}h`
}

/** "Dec 27, 2026, 3:04 PM" in the reader's time zone. `missing` is what to say
 *  when there is no time to show. */
export function dateTime(iso: string | null | undefined, missing = NOT_AVAILABLE): string {
  if (!iso) return missing
  // The server's clock is UTC; a stamp that does not say so is still UTC.
  const zoneless = /^\d{4}-\d\d-\d\d[ T]\d\d:\d\d(:\d\d(\.\d+)?)?$/.test(iso)
  const date = new Date(zoneless ? iso.replace(' ', 'T') + 'Z' : iso)
  return Number.isNaN(date.getTime()) ? missing : moment.format(date)
}

const ISO_TIME = /\b\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?/g
// An amount with no separators yet, or with more or fewer places than money has.
const AMOUNT = /\$(\d+\.\d{2,}|\d{4,})(?!\d|,\d|\.\d)/g

/** A sentence the server wrote — a ticket note, a reason, a log line — with the
 *  amounts and ISO times inside it shown like every other. */
export function prose(text: string | null | undefined): string {
  return (text ?? '')
    .replace(AMOUNT, (_, amount: string) => money(Number(amount)))
    .replace(ISO_TIME, stamp => dateTime(stamp, stamp))
}
