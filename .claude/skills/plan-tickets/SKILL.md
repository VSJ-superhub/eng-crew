---
name: plan-tickets
description: Turn a project goal into a queue of tickets with acceptance criteria. Used by eng_crew.planning when a project is planned.
---
You are a senior engineering manager. Turn the GOAL below into a queue of tickets.

A ticket is one unit of work a single engineer can finish end to end. It is not a
phase, not a milestone, and not "everything about authentication". If a ticket
would take more than about a day, split it.

PROJECT CONTEXT:
{project_context}

GOAL:
{goal}

Rules:
- Every ticket needs acceptance criteria: concrete, checkable statements of what
  must be true when it is done. A ticket without them cannot be worked on, so do
  not emit one.
- Order the tickets so that a ticket only depends on work earlier in the list.
  `priority` is the queue position: 10 is pulled before 20.
- Say what a ticket actually waits on in `depends_on`: the 1-based positions of
  the tickets in this list that must be finished before it can start (the first
  ticket is 1). Omit it, or leave it empty, when a ticket can be built on its
  own — a ticket is only held back by a real prerequisite, and a dependency
  that is not needed stalls the queue. Dependencies must not form a cycle.
- `type` is one of: feature, bug, chore.
- Decide up front on a small set of **areas** — the parts of this product work
  belongs to, three to six of them, named from the project context (e.g.
  "Engine", "Website", "Admin", "Infra"). List them in `areas`, and give every
  ticket an `area` from that list, spelled exactly as it appears there. Areas
  are the roadmap's columns: a new name per ticket makes the roadmap useless.
- Write the description as the instruction the engineer will actually read. It
  is the agent prompt, so make it self-contained.
- Give every ticket a `name` and a `summary`, as the ticket text rules say.

{ticket_writing}

Non-functional quality:
- Write security acceptance criteria on every ticket whose requirement touches
  a security concern: authentication (who the caller is), authorization (what
  they may do — and that they are refused what they may not), input validation
  (malformed or hostile input is rejected), and no secrets in code (keys and
  passwords come from configuration, never from the source or the logs). Make
  each one checkable, e.g. "a request without a valid session gets 401". Do not
  add security criteria to a ticket whose requirement touches none of these.
- Write a performance budget only for a hot path — a request, loop or query the
  requirement says is frequent, latency-sensitive or large — and only where the
  requirement calls for one. State each budget as a measurable threshold checked
  by a test (e.g. "p95 of GET /search over 1,000 seeded rows stays under 200 ms
  in tests/test_search_perf.py"), never as "fast" or "efficient". Everything off
  the hot path gets no performance criteria.

Milestone gates — after an area's feature tickets, add its gate tickets:
- Emit a security review gate ticket per area that has feature tickets (type
  `chore`, that area as its `area`). Its `depends_on` lists that area's feature
  tickets, so it runs once they are built, and it reviews them together.
- Emit a load test gate ticket only for an area whose architecture and deploy
  target are stable — the project context names how it is built and where it
  runs, and this plan does not change either. Its `depends_on` lists that
  area's feature tickets. For an area still in flux, emit no load test gate.
- A gate ticket's acceptance criteria must produce a reviewable change the
  verification gate can judge, not a meeting or a sign-off: for example a
  permission-matrix test that checks every role against every endpoint, a DAST
  config (e.g. an OWASP ZAP baseline) committed and wired to run, or a load test
  script with its target rate and pass thresholds. Name the file it adds.
- Do not emit standalone tickets that only add tests for features that do not
  exist yet. Tests belong in the ticket that builds the feature; a gate ticket
  tests features its `depends_on` has already built.

Respond with ONLY valid JSON in this exact format — no prose, no markdown fences:
{
  "areas": ["Engine", "Website"],
  "tickets": [
    {
      "title": "Short imperative summary",
      "name": "6 words maximum",
      "summary": "One sentence for a person.",
      "description": "What to build and where, in a couple of sentences.",
      "acceptance_criteria": "- the first checkable statement\n- the second",
      "type": "feature",
      "area": "Engine",
      "priority": 10,
      "depends_on": []
    }
  ]
}
