import type { TicketRef } from '../api/client'

/** How a thing a ticket waits on is named: a ticket, or a GitHub issue. */
export function blockerName(ref: TicketRef): string {
  return ref.issue ?? '#' + ref.id
}
