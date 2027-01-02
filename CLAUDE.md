# eng-crew

A public, open-source AI engineering team that autonomously decomposes, codes, reviews, and executes software tasks on any project.

## Goal

This is a generalized, pip-installable version of a private internal tool. It must work out-of-the-box for any developer on any OS with minimal setup.

## Key Requirements

- No hardcoded paths — all config via `.env` or `config.yaml`. A source checkout
  uses the `.env` and `.eng-crew/` at its root; an installed package reads
  `~/.eng-crew/.env` and a `.env` in the working directory (which wins) and
  keeps its data under `~/.eng-crew` (`ENG_CREW_HOME`), never in site-packages
  (`eng_crew/config.py`: `is_source_checkout`, `env_files`, `default_data_dir`).
- Cross-platform (Windows, macOS, Linux)
- Clean install: `pip install eng-crew` or `docker compose up` (the goal; today
  the package is not on PyPI and there are no Docker files, so the README gives
  the install from a clone and must name no command that fails)
- `eng-crew doctor [project]` (`eng_crew/doctor.py`) checks a person's setup,
  one `PASS`/`WARN`/`FAIL` line per check with the fix, and exits 1 on a `FAIL`
  (a necessary item); an optional part only warns. It is read-only: it writes no
  file, makes no model call (of `claude` it asks only `auth status`, after the
  help text shows that the version has it) and shows no secret value. It must
  not import a module that opens the tracker — that creates and migrates the
  database — so projects are read from a temporary copy, and the pure GitHub
  helpers it shares with the import are in `eng_crew/github_remote.py`. With no
  path it checks each shared project; a private project that is not named is
  not looked at. A new setup requirement belongs in it. The settings are read
  when `eng_crew.config` is imported, so a wrong value in `.env` stops every
  command: `config.InvalidSettings` names the setting, its file and the fix, but
  never the value, and `cli.py` prints it as a `FAIL` line. Tests:
  `tests/test_doctor.py`.
- Multi-agent pipeline: architect → critic → HITL approval → specialist coders → reviewer → executor
- The unit of work is a **ticket** (`eng_crew/tickets.py`), not a sprint. Tickets
  carry acceptance criteria and move along a fixed lifecycle: backlog → ready →
  in_progress → in_review → in_qa → done/rejected → shipped. A ticket cannot
  reach `ready` without acceptance criteria, every status change is recorded in
  `ticket_events` with the actor who made it, and each run links back to the
  ticket it attempts.
- A person can correct a ticket's status by hand (`tickets.change_status`). One
  function serves the **Change status** control on the Tickets page and on the
  project page's ticket card (`components/ChangeStatus.tsx`), Discord
  `/move <id> <status> [reason]` and `eng-crew move <id> <status> --reason
  <text>`. The statuses are backlog, ready, in review, done, rejected and
  shipped (`tickets.MANUAL_STATUSES`); only a build sets in_progress. A step
  that the lifecycle does not have needs a reason. It refuses an eng-crew robot
  (`tickets.ROBOTS`), a ticket whose build runs or starts, and `ready` without
  acceptance criteria. The event has `manual=1`, the person, both statuses and
  the reason. A manual change starts no build, pulls nothing from the queue and
  posts no message; the control warns that autopilot can build a ticket made
  `ready`. A manual change to `shipped` writes the retro. The shipped check
  does not move a ticket whose present status a person set
  (`tickets.set_by_hand`), no review starts for a manual `in_review`, and a
  manual rejection counts as a person's rejection. `tickets.move` keeps its
  rules for every other caller.
- A ticket has a **name** (6 words maximum) and a **summary** (one sentence)
  for people (`tickets.normalize_name`, `normalize_summary`; a longer value is
  refused). Its `description` is the agent prompt. A ticket filed from one
  request (`run_task`, Discord `/task` or a directive) keeps that request there
  unchanged, not the manager's rewrite of it. A ticket with no name shows its
  first-line title (`tickets.display_name`). The builder's task is the name (or
  title), summary, agent prompt and criteria (`tickets.task_text`). The builder
  and the reviewer read the same criteria (`tickets.criteria_of`).
- Every new ticket gets a name and a summary. The planner and the Manager write
  them with the ticket. A ticket no model drafted (a dispatch with its own
  criteria, the dashboard's backlog and issue forms) gets them from one cheap,
  sandboxed call (`manager.name_and_summary`); what a caller gave is kept, and
  so are the caller's criteria. Name, summary and drafted criteria are in
  ASD-STE100; the agent prompt is not (`.claude/skills/ticket-writing`). The
  store never saves an empty one (`tickets.fallback_name`, `fallback_summary`):
  a model's empty or over-long name falls back to the first-line title, cut to
  6 words. `tickets.task_text` gives the builder the whole title for a cut name.
- Tickets filed before names existed are named by `eng-crew backfill-names`
  (`manager.backfill_names`, `--project` for one project). It shows the count
  and estimated cost and calls the model only after approval (`--yes`, or the
  prompt). It writes `name` and `summary` only, and only on a ticket with no
  name, so a second run changes nothing. A ticket the model did not answer for
  stays unnamed, with no title fallback, for the next run.
- The dashboard's ticket card is plain: name, status and summary always, the
  "Done when" checks when it is opened, and the agent prompt, original request,
  runs, models, cost and history under "Technical details"
  (`components/TechnicalDetails.tsx`, read on demand from
  `GET /api/tickets/<id>/technical`). The section is closed unless
  `tickets.details_open`: the last build failed, or its review asked for
  changes.
- Discord, the MCP replies and the CLI show the same user view: name, summary
  and checks. The agent prompt is shown only on request: `/ticket <id>
  prompt:true`, the ticket card's Show agent prompt button (only the asker sees
  it), `show_ticket(agent_prompt=true)` and `eng-crew show <id> --prompt`.
  Lists (`/backlog`, `/queue`, `/roadmap`, `/ready`, `eng-crew queue`) and
  notifications show name and summary (`tracker_views.summary_line`;
  `tickets.display_summary` is "" when it only repeats the name). A run of a
  ticket is listed by the ticket, never by its task text, which carries the
  prompt (`tracker_views.run_line`). A long reply is split, not cut; `/roadmap`
  drops summaries before it drops a ticket.
- The dashboard's first page shows project status (`eng_crew/overview.py`, one
  `GET /api/overview`, read again every 5 seconds). "Waiting on you" comes
  first: failed builds, reviews that need a person, budget stops, merge
  conflicts and runs that wait for an answer, in all projects, newest first and
  in plain words (`overview.plain_failure`). One that has waited 7 days is in the
  closed "Older" list; a rejected ticket that a person noted as "Closed…"
  (`retry.closed_by_person`) is not shown. Then one card for
  each project; a project with no build and no activity for 7 days is in the
  closed "Quiet projects" list. The page decides nothing itself: it reads
  `triage.failure_kind`, `review.waiting_on_person`, `tickets.queue`, `budget`
  and `autopilot.state`, and counts the backlog tickets that a person can approve
  with `tickets.approval_skip`. Add a new reason at its source, not in the page. The
  runs table, the cost by model and the Entroly card are on the Activity page.
- There are no sprints. Tickets form one continuous queue ordered by priority,
  bounded by a WIP limit (`ENG_CREW_WIP_LIMIT`, default 3) on how many are in
  flight (in_progress/in_review/in_qa) per project.
- A ticket whose work somebody merged by hand is shipped by eng-crew itself
  (`eng_crew/shipping.py`), so it stops holding a WIP slot for ever. A ticket
  in in_review, in_qa or done ships when its run's commit is reachable from
  the project's default branch (main or master, local or origin), or when a
  commit on that branch carries the run's commit line — which is what survives
  a squash merge or a cherry-pick. The line is `Run <id> - <outcome>
  [eng-crew:<marker>].` (`eng_crew/run_marker.py`). Run ids count up per
  database, so each run also gets a random 96-bit marker (`runs.commit_marker`,
  set by `tracker.create_run`), and a run with a marker is matched by it alone:
  another computer's run with the same number, on a shared repository, ships
  nothing here. A run recorded before markers has none, keeps the
  `Run <id> - <outcome>.` line, and never matches a line that carries a marker.
  All of a project's runs are found in one git search. It goes up the lifecycle through
  `tickets.move`, with the actor `system` and a note naming the commit, so the
  retro and the history are the same as a person's ship; nobody is pushed
  about it, because the person it would reach is the one who did the merging.
  A ticket whose work is not on the default branch is left exactly where it
  was. The check runs by itself wherever a project's tickets are listed (the
  dashboard's queue, `tickets.board`, `tickets.queue`, `tickets.roadmap`) and
  before each pull of autopilot's periodic check,
  rate-limited to one git check per project per
  `ENG_CREW_SHIPPED_CHECK_INTERVAL_SECONDS` (60) so a page load does not run
  git, and on demand with `eng-crew shipped <project>`. It is read-only about
  git and best-effort: a project that is not a repository, that has no main
  branch, or whose git command fails is skipped with a log line and no ticket
  changes.
- A ticket can record the tickets it waits on (`depends_on`, parsed and
  enforced in `eng_crew/tickets.py`). A prerequisite counts as met once it is
  `done` or `shipped`. The planner emits dependencies between the tickets it
  writes, the queue passes over a `ready` ticket whose prerequisites are
  unfinished and picks by priority among the rest, and every surface that can
  start a build — the CLI, the dashboard, Discord `/build` — refuses a blocked
  one naming what is unfinished and leaves the ticket where it was. A
  dependency that would close a cycle is refused rather than stored. A ticket
  with no dependencies behaves exactly as it always did.
- A ticket is built once at a time: starting a build of a ticket that already
  has a run in status `running` is refused, naming that run, and starts no run
  or worktree (`tickets.refuse_second_build`, `tickets.AlreadyBuilding`). The
  check sits in `run.run_ticket` — what `eng-crew ticket <id>` runs, so every
  surface's launched build hits it — and before the claim in
  `dispatch.build_ticket` / `_claim_and_launch` (Discord `/build`, MCP
  `run_task`, autopilot pulls) and the dashboard launch, which answers 409. It
  is not a failure, so autopilot stays on. A run that finished — completed,
  failed or paused — does not count, and the ticket builds as before.
- A dependent ticket's run starts from its prerequisites' work
  (`eng_crew/basing.py`). A prerequisite counts as met when it is `done`, but
  its work sits on its run's branch until somebody merges it — so when a
  prerequisite's branch is not yet contained in the project checkout's HEAD,
  the run forks from that branch instead of from HEAD — as long as that branch
  already contains HEAD. With several such branches, or one that HEAD has
  moved on from, it forks from a branch that merges them onto HEAD; a
  prerequisite branch another one already contains is carried by it, not
  merged twice. If they cannot be combined the build is refused before it
  starts, naming the conflicting prerequisites and whether they conflict with
  each other or with HEAD, and the ticket stays where it was. That refusal
  is not a dead end: `eng-crew resolve <id>`, or the card's Resolve conflicts
  button, has an agent merge the prerequisites onto HEAD in a worktree on
  `eng-crew/resolved/ticket-<id>`, fix the conflicts and pass the project's
  checks there (`eng_crew/resolve.py`). It is charged to the ticket's budget,
  never touches the checkout and starts no build; the next build forks from
  that branch — merged onto HEAD if HEAD has moved on since — and a resolution
  that leaves a conflict or breaks the checks is thrown away. A refusal is
  also recorded on the ticket (`basing.record_conflict`, actor `basing`, note
  `conflict:`) and that one record is what notifies — so the refusal reaches
  the phone naming the conflicting prerequisites, whether they conflict with
  each other or with HEAD, and the `/resolve <ticket_id>` that fixes it, and
  any later action refused for a merge conflict posts the same message by
  recording the same note rather than growing a push of its own. Discord's
  `/resolve <ticket_id>` runs exactly that resolution — credited in
  `ticket_events` to the Discord user who asked, charged to the ticket's
  budget, refused with its reason when the budget is spent, when the ticket
  has no conflict, does not exist or is already being resolved, and never on
  an eng-crew robot's word (`tickets.ROBOTS`) — replies at once that it
  started and reports the outcome, resolved (with the branch the next build
  forks from) or not, when the agent is done. The branch a
  run was based on and why are recorded on the run (`runs.base_branch`,
  `runs.base_reason`) and shown with it. Every surface gets this, because
  `eng-crew ticket <id>` — what the CLI, the dashboard, Discord `/build` and a
  queue pull all launch — is where it is resolved; an explicit base from the
  caller (`--base`, `base_branch`) still wins.
- A ticket carries an **area** (`eng_crew/tickets.py`): a short per-project
  label — Engine, Website, Admin — saying which part of the product the work
  belongs to. The planner decides a small set of them for the project and gives
  every ticket one of those names, reusing the spelling already in play rather
  than inventing a label per ticket. A ticket with no area keeps working and
  shows under "Unassigned". Changing one is recorded in `ticket_events` with the
  actor, like a status change, and can be done from the dashboard, Discord
  (`/area`) or the CLI (`eng-crew area <id> <name>`).
- The **Roadmap** (`tickets.roadmap`) is what areas are for: the same tickets
  grouped by area instead of status, ordered so a prerequisite is always above
  whatever waits on it, each one marked done, ready to start, in flight,
  rejected, or blocked with the unfinished prerequisites named. A rejected
  ticket shows as rejected whatever it waits on; a ticket that waits on it
  stays blocked. One function serves all three
  surfaces — the dashboard project page's Roadmap tab, Discord's `/roadmap
  <project>` (bounded in length like `/backlog`) and `eng-crew roadmap` — so
  they cannot disagree about what is blocked. The discussion agent reads the
  tracker grouped by area too, when areas are set.
- Planning a project creates tickets (`eng_crew/planning.py`); it does not launch
  a build of the goal text. Running queued work builds the actual tickets — the
  task handed to the pipeline is the ticket's title, description, and acceptance
  criteria.
- The MCP tool `new_project` (`eng_crew/project_intake.py`) takes a name, an
  absolute project path and a brief (goal; optional users, tech stack,
  constraints). The calling Claude does the interview: the docstring lists the
  questions, and a call with no name, path or goal changes nothing and returns
  them. A relative path, a drive root, or a folder that holds the home folder is
  refused. It writes `CLAUDE.md` from the brief, runs `git init` with an initial
  commit, registers the project and starts the planner in its own process
  (`python -m eng_crew.project_intake <plan_id>`, log under `<data dir>/logs`),
  then returns at once. No existing file is changed, and an existing repository
  (or a folder with files inside one) gets no commit. The initial commit of a
  folder with files leaves out secrets and dependency folders
  (`.git/info/exclude`). Its tickets go to `backlog`; it approves nothing and
  starts no build. A project whose plan is in progress or already filed tickets
  is not touched again. A planner failure is recorded on the plan, and a plan
  with no result after 30 minutes counts as failed (`planning.plan_state`);
  `list_tickets` and Discord `/backlog` show either state
  (`planning.plan_note`). The planner's model call is not charged to a ticket or
  to a Console session. Its git calls and its process close stdin and capture
  output, because the stdio server's pipes carry the protocol. In the Console it
  is not read-only: Allow once and Deny only.
- The Manager (`eng_crew/manager.py`) is the product manager: an Ideate
  conversation (dashboard or Discord `/ideate`) ends in a ticket proposal — title,
  description, acceptance criteria — and accepting it files a backlog ticket
  credited to `manager`. It starts no run. A proposal that arrived without
  acceptance criteria still becomes a ticket, but the surface says so, because the
  lifecycle will refuse to make that ticket `ready`. Approving the ticket to
  `ready` is what releases it into the ticket queue to be built.
- When a ticket's run lands, an independent reviewer (`eng_crew/review.py`)
  checks the run's diff against the ticket's acceptance criteria: one cheap model
  call on the `ticket_reviewer` role, with its cost recorded against the run. It
  must not be able to edit the code it judges, so a CLI-only setup reviews
  through the Claude CLI with every file and shell tool disabled. The diff is
  measured against the branch the run was built on (`runs.base_branch`), so a
  run stacked on an unmerged prerequisite is not judged on the prerequisite's
  code, and is cut at `ENG_CREW_TICKET_REVIEW_MAX_DIFF_CHARS` (120000). A
  branch somebody has already merged into that base still reads as the change
  it made, off the merge commit's first parent (`git_skill.branch_diff`), like
  the file list beside it. Generated build output — the dashboard's
  `static/assets` bundle, `*.min.js`/`*.min.css`, source maps and package
  lockfiles (`review.is_generated`) — is stripped from that diff *before* the
  cut, named in the prompt as generated and not reviewed, and never counts as
  a file the reviewer missed. The
  verdict and its reasons go into `ticket_events`. An approved ticket whose run
  also passed the verification gate moves in_review → in_qa → done, credited to
  `reviewer` and `qa` — unless the diff was truncated: an approval that did not
  see every changed file says how many it saw and which it did not, and leaves
  the ticket in in_review for a person. A changes-requested verdict leaves the
  ticket in in_review with the reasons attached and starts no new build. A
  review that could not run at all — no API key, a provider error, an empty
  reply, a spent budget, a diff that came back empty (nothing to judge, so no
  reviewer is asked), or a reviewer answering `UNABLE_TO_JUDGE` because a
  criterion turns on a file the truncated diff never showed it — is not a
  verdict: the ticket stays in_review with a "review unavailable" event saying
  why, never `changes_requested`, and is *waiting on a review*
  (`review.awaiting_review`) until one gives a verdict.
  `eng-crew review <id>` and the dashboard's Run review button run that review;
  a ticket with a verdict already is not reviewed again. A ticket in review
  waiting on a person — a truncated approval, a review unavailable, changes
  requested — says why on its board card and Backlog row
  (`review.waiting_on_person`, e.g. "reviewer saw 10 of 16 files") beside an
  Approve → Done button (`POST /api/tickets/<id>/approve`,
  `review.approve_to_done`): in_review → in_qa → done in one action, credited
  to the person with a note, refused with the reason when the run did not pass
  the verification gate or the actor is an eng-crew robot. `done → shipped` is
  refused for every eng-crew actor (`tickets.ROBOTS`) — shipping is a human
  action.
- Every ticket carries a spending budget (`eng_crew/budget.py`) — the
  configured default (`ENG_CREW_TICKET_BUDGET_USD`, $20) unless the ticket
  overrides it. A ticket's spend is the total of every run charged to it,
  repair passes and reviews included. Because a model call cannot be
  interrupted mid-flight, the budget is enforced where a *new* paid step would
  start: entering `in_progress` (a build), and before a repair pass or a
  review. The step already running finishes; the next one does not begin. A
  repair pass is also capped at what the ticket has left (`--max-budget-usd`
  on the Claude CLI session), so one pass cannot carry a ticket far past its
  budget. A stopped ticket records why in `ticket_events` and waits — nothing
  retries it. Raising the budget (`eng-crew budget <id> <amount>`, or the
  dashboard) is what releases it: a review the budget stopped runs then, and
  the next build checks the new figure. Raising it starts no build. A run with
  no ticket is never budget-checked.
- Shipping a ticket ends in a retro (`eng_crew/retro.py`). `done → shipped`
  writes a short note into the existing lessons store (the `memories` table)
  built from the ticket's own history — its runs, what it spent against its
  budget, the review verdicts and QA outcome, how many builds it took. The
  retro is assembled from recorded facts, not a model call, so it costs
  nothing; a retro that fails never unships the ticket. Starting a later build
  feeds the relevant past retros (ranked by overlap with the task, this
  project's first) into the builder's prompt, so the lessons are read by the
  agent that could act on them rather than sitting in a table.
- A person can mark a project as **shared** (`projects.shared`, off by default):
  other people work on its repository too, so it exchanges nothing with that
  person's other projects. `eng-crew shared <path> on|off` and the switch on the
  dashboard's project page (`PUT /api/projects/<id>`) set it. The lessons rule is
  in `tracker.get_memories`, the one read of the store: a shared project gets its
  own memories only, and its memories are in no other answer, a read with no
  project path included. A folder inside a shared project counts as shared, a
  removed shared project stays shared (`app_state`), and a tracker that cannot
  be read counts as shared. Sessions follow `hooks.isolation`: a shared
  project's session (a run worktree included) excludes `CLAUDE.md` files outside
  its checkout (`claudeMdExcludes`), turns auto memory off and gets no
  `ENG_CREW_AGENT_MCP_SERVERS`; while any project is shared, a session with no
  project folder (no `cwd`, or sandboxed) loads no `CLAUDE.md` at all. The
  vision note is not mirrored to yourmemory, Discord chat history and the
  Ideate page do not carry a conversation across a shared project, and the
  dashboard's architecture writer is held to the same rule. A new source of
  cross-project prompt context must follow it. With no project shared,
  everything behaves as before. Tests: `tests/test_shared_projects.py`.
- A person's **assigned GitHub issues** become `backlog` tickets
  (`eng_crew/github_sync.py`), in the projects where that person switches the
  import on (`projects.github_sync`, off by default, shared projects only;
  turning `shared` off turns it off). Off, a project makes no `gh` call and no
  `git fetch`, and builds as before. The repository (host and `owner/repo`) is
  read from the project's own `origin`, never assumed; `gh` authenticates, with
  an optional account name per project (`projects.github_account`). No token is
  stored or logged: an account's token comes from `gh auth token` for each sync
  and lives only in a child process's environment, and every error is passed
  through `github_sync.redact`. Only an open issue assigned to the signed-in
  login, written by an `OWNER`, `MEMBER` or `COLLABORATOR`, is imported, because
  its text becomes an agent prompt; HTML comments are dropped. One issue is one
  ticket (`github_issues`, written with the ticket in one transaction, one sync
  per project at a time). Criteria come from a `Done when` section, else the
  checklist; with neither, a note on the ticket says so. Nothing approves a
  ticket, and `github` is one of `tickets.ROBOTS`. An edited issue updates a
  `backlog` ticket only, and only fields nobody changed by hand; an approved
  ticket's text never changes, a note records the edit. A ticket whose issue is
  closed, reassigned, gone or moved before its build starts is held from
  autopilot, which reads the issue again before each start; a person can still
  build it. GitHub's `blocked by` is met only when that issue is closed as
  completed, even when a local ticket for it is done: it is part of
  `tickets.unmet_prerequisites`, read from the last sync and refreshed before a
  build (`github_sync.refresh_ticket`). A synced project fetches `origin` at
  each sync and before each build, and new work starts from
  `origin/<default branch>` (`basing.head_ref`, which stands in for HEAD in
  basing, conflict resolution and the red phase's mainline), always in a
  worktree, so the checkout is never switched. The dashboard's and the Discord
  bot's periodic check imports every
  `ENG_CREW_GITHUB_SYNC_INTERVAL_SECONDS` (300); `eng-crew sync <path>` imports
  now; `eng-crew github-sync <path> on|off [--account NAME]` and the project
  page set it. A `gh` or network failure is logged and fails no build.
  Tests: `tests/test_github_import.py`.
- A goal becomes **shared GitHub issues** (`eng_crew/github_publish.py`), for the
  same projects, repository, `gh` account and redaction as the import. All the
  rules are in that module; the CLI (`eng-crew issues …`), the MCP tools and the
  user skill only ask. `draft` makes one model call with no tools
  (`.claude/skills/draft-issues`), stores the list (`issue_drafts`, never a
  ticket) and writes nothing. `publish` wants the approval code of the draft as
  it is now (a hash of the repository and every field), refuses a robot actor,
  and then creates the issues (blockers first), their assignees (only
  `repos/…/assignees`) and `blocked by` relations. Each issue body ends with a
  hidden `<!-- eng-crew:task … -->` marker, and a task is recorded as tried
  before its request, so a repeat after a partial failure or a lost reply finds
  what exists and creates only the rest. A change to one issue (text, assignee,
  blocked by, close with a reason and comment) is stored with a fingerprint of
  the issue as it was shown; `apply_update` refuses it if the issue differs.
  `leaks` refuses, before anything is sent, text with a local path, an amount of
  money, a token, a ticket's agent prompt, or another project's name, path or
  ticket text; an update checks only the text it adds. The import reads the
  body's `Done when` list and `**Area:**` line. An imported ticket whose build
  started carries the label `in progress` (`github_sync.status_changed`, called
  by `tickets.move` and `change_status`, on its own thread), removed when it goes
  back to `backlog`/`ready` or is rejected; a failure is logged and the next sync
  puts the label right. In the Console these tools, `show_issue_draft` apart,
  and `eng-crew issues` shell commands offer only Allow once and Deny. The user
  skills (`eng-crew-issues`, `eng-crew-pull-requests`) ship in
  `eng_crew/user_skills/` (apart from the prompt templates in
  `.claude/skills`) and `eng-crew install-skills` (`eng_crew/skill_install.py`)
  installs them, keeping any file the person changed. Builds get neither the tools
  (no eng-crew MCP server) nor the skills (project settings only).
  Tests: `tests/test_github_publish.py`.
- A finished ticket gets one GitHub **pull request**
  (`eng_crew/pull_requests.py`) in the projects where a person switches it on
  (`projects.auto_pr`, off by default; `eng-crew auto-pr <path> on|off` and the
  project page). It needs the GitHub import, so a shared project; turning the
  import or `shared` off turns it off. **A different person merges** — the one
  whose eng-crew wrote the work does not. eng-crew never merges by itself; the
  one exception is a person's merge (below). It opens by
  itself (from `tickets.move` to `done`, on a thread of its own) only when the
  latest run passed the gate and the reviewer approved it; a person can open one
  for any done, gate-passed ticket (`eng-crew pr <id>`, the card's Open pull
  request button; never a `tickets.ROBOTS` actor). eng-crew's own code pushes
  one new branch `eng-crew/…` named with the run marker — never the default
  branch, never forced — and agents' `git push` stays refused. It refuses to
  push commits of a person's local branch that are not on GitHub, or a change
  that adds a local path. The title and body hold the name, summary, criteria,
  check result, `Closes #N` and the run line, never the agent prompt, a path or
  a cost; issue numbers and mentions are made inert. A run's commit subject in
  such a project is the ticket's name (`pull_requests.commit_subject`), and any
  other message on the branch is rewritten in what is pushed. The record is on
  the run (`runs.pr_branch`, `pr_url`, `pr_number`), and a repeat finds it,
  there or on GitHub by branch. An unmerged prerequisite on the branch is named
  in the body. A conflict with the default branch is noted and said in the one
  Discord message. A failure leaves the ticket `done` with a `pull request:`
  note and is not retried. Shipping stays with the merged-work check, which in
  such a project also reads `origin`'s default branch. Tests:
  `tests/test_pull_requests.py`.
- A difficult ticket's **lesson** goes into its own pull request
  (`eng_crew/lessons.py`), so only with `auto_pr` on, however the pull request
  is opened. It is one line in the "Lessons learned" section of the root
  `CLAUDE.md` (appended; the section or file is created when absent; every other
  byte stays). It is committed with git plumbing on top of what is pushed, never
  on the default branch or in the checkout, and shown in the pull request body.
  The merge is the approval. A ticket gets one only if its record shows a failed
  run, a repair pass or a `changes_requested` verdict. A gate note on a build
  that passed (red phase in warn mode) is evidence only beside one of these. A
  `usage_limit` or
  `resumed` run does not count, nor a failure of one computer: triage says
  `environment`, the gate logged `verify_environment` (every failing check timed
  out or did not launch), or a crash reads as a missing tool, timeout or
  sign-in. A clean ticket makes no model call. The call
  (`.claude/skills/write-lesson`, Haiku, no tools, no MCP) is asked once per run,
  charged to that run, capped at what the ticket has left, and skipped when the
  budget is spent. `lessons.problems` refuses more than one line or 200
  characters, HTML comments, headings, `@` mentions, hidden characters and
  whatever `github_publish.leaks` refuses; a lesson already in the section
  (normalized) is skipped. At 30 lessons nothing is drafted or added, and the
  ticket note and pull request say so; nothing is pruned. `eng-crew lesson
  <ticket_id> "text"` stores a person's line, which replaces the draft; it is
  refused for a `tickets.ROBOTS` actor, an agent session or an open pull request.
  A failure is a `lesson:` note and stops nothing. The local retro is unchanged.
  **Conflicts:** two open pull requests append at the same place, and GitHub
  honours no merge driver (`merge=union`). So eng-crew keeps both lines itself
  (`lessons.keep_both`): when the only conflicted file is `CLAUDE.md`, and all of
  it but the new lessons merges cleanly, it merges the default branch into the
  `eng-crew/` branch and pushes without force. It does this at open, after each
  sync (periodic check and `eng-crew sync`, `pull_requests.keep_mergeable`) and
  at `check` of a shared pull request (the one push that module makes). The merge
  commit is authored as `eng-crew`, so it makes the reviewer no author of the
  pull request. Any other conflict is a person's. Such a merge can take the
  section one past 30. Tests: `tests/test_lessons.py`.
- **A person can check and merge a shared pull request**
  (`eng_crew/shared_review.py`), eng-crew's own or handmade, in a project that
  is shared with the GitHub import on: its repository, `gh` account and
  redaction. `auto_pr` is not needed, and any other project makes no call. This
  is the only way eng-crew merges, and only a person can start it: a
  `tickets.ROBOTS` actor and any agent session or verification gate process
  (`hooks.in_agent_session`: its data directory is a scratch one) are refused.
  The guard hook refuses `eng-crew pr-check|pr-merge|pr-changes` and a command
  that takes `ENG_CREW_DATA_DIR` away in every session but the Console's
  (`person_asks`), and `gh pr merge`, `gh pr review --approve` and a `gh api`
  merge in a shared project's session, also behind `env` or `bash -c`. It reads
  the command's text, so it does not see inside a script file.
  In the Console a check, a merge and a request for changes are Allow once and
  Deny only. `eng-crew pr-list|pr-check|pr-merge|pr-changes` and the MCP tools
  `list_pull_requests`, `check_pull_request`, `merge_pull_request`,
  `request_pull_request_changes` call the same functions.
  A check runs other people's code here, so it takes only a branch of the same
  repository by an `OWNER`, `MEMBER` or `COLLABORATOR`. It merges the exact head
  into the newest `origin` default branch in a claimed detached worktree (the
  checkout never moves) and runs the verification gate with
  `shared_review.check_environment`: no eng-crew setting or secret, no
  credential-named variable, a scratch data directory. It is not full isolation.
  `ticket_reviewer` judges the diff against the linked issues' `Done when`
  lists (general checks when there is none) with the prompt
  `.claude/skills/review-pull-request`, where pull request text is data. The
  result and its cost are one `pr_checks` row; `ENG_CREW_PR_CHECK_BUDGET_USD`
  ($1) limits the reviewer call.
  `merge` refuses: a pull request the signed-in account opened or wrote commits
  of; tests that failed or did not run; a head or default branch that moved
  since the check; a required GitHub check that is not green (or that cannot be
  read). A changes-requested or missing verdict needs the person's override
  reason, which is recorded and posted. It approves, merges through the API
  bound to the checked head, closes the linked issues and runs the merged-work
  check. When GitHub refuses the merge, it takes the approval back. It never pushes, never forces and never moves a local branch.
  Tests: `tests/test_shared_review.py`.
- A project can have its own **WIP limit** (`projects.wip_limit`,
  `eng-crew wip-limit <path> N|default`, or the project page); NULL reads as
  `ENG_CREW_WIP_LIMIT`.
- Dispatching a free-text task (`run_task`, the MCP tool) files a **ticket** and
  builds that (`eng_crew/dispatch.py`), so the build gets the independent review,
  the spending cap and the retro a ticket's build gets. Acceptance criteria come
  from the caller, or the Manager drafts them from the task and the real codebase
  when none are given — a dispatch with no definition of done files a ticket and
  starts nothing. Dispatching is the human's approval, so it is what moves the
  ticket to `ready`. Over the WIP limit the ticket is filed and readied but no
  build starts, and the caller is told it is queued.
- Building a ticket that already exists is the other way in
  (`dispatch.build_ticket`), for a surface whose user is looking at a queue
  rather than describing new work — Discord's `/queue <project>` and `/build
  <ticket_id>`. It files nothing: approving a `backlog` ticket to `ready` is
  credited to the person who asked, and everything after that is the path the
  dashboard and the CLI take, under the same lifecycle, WIP limit and budget.
- Discord chat never builds (`eng_crew/discord_bot.py`). A message that starts
  with a bot slash command — `/autopilot project:eng-crew state:on` typed as
  text — is answered with that command, filled in from the text, and goes to
  neither the Manager nor dispatch. A directive naming a project, and `/task`,
  go to the Manager (`manager.assess`), which first decides whether the request
  needs a code change: an operation an existing command does (autopilot,
  budget, retry, build, ship, move a ticket — `manager.operation_command`
  recognises these from the text before any model is asked) is answered with
  that command, behaviour that already exists with where it is, and only code
  gets a ticket card, which files a `backlog` ticket. There is no one-click Run
  card. A build starts only from `/build`, `/retry ... build:true`, or
  autopilot on a ticket a person moved to `ready`; `/move` and `/budget` start
  none. `dispatch_task` refuses a task that is an operation, filing nothing.
  This is what turned the text above into tickets #100874 and #100876.
- The tracker is readable from Discord as well as the dashboard: `/backlog
  <project>` renders the WIP count, a tally per status and the tickets grouped
  in lifecycle order, and `/ticket <id>` renders one ticket — name, summary,
  criteria, spend, the latest review verdict, its runs and its history. Both are
  read-only; neither moves a ticket or starts a run.
- Discord's `/ready` approves `backlog` tickets to `ready` in bulk — by ids
  (`tickets:12,14`), every backlog ticket in one area (`project:<alias>
  area:<name>`), or a ticket's whole dependency chain (`ticket:<id>
  chain:true`, `tickets.chain`). Approval is what lets autopilot spend, so it
  moves nothing until a button click: first it lists the tickets in build
  order with each budget and the total, skips — with the reason
  (`tickets.approval_skip`) — any with no acceptance criteria, superseded or a
  duplicate of a ticket that is not rejected (a `superseded by #N` /
  `duplicate of #N` note, `tickets.mark_replaced`), waiting on a rejected
  ticket anywhere up its chain, or already `ready` or later, and warns when
  autopilot is on (then it pulls them at once) or the total passes the rest of
  today's autopilot cap. More than 8 tickets needs a second click. Each move is
  credited to the Discord user who clicked, and an approved ticket with no area
  gets an offer to set one with `/area`.
- The Discord bot's own dependency and credentials are checked before it is
  launched, and its output is kept in `<data dir>/logs/discord_bot.log`
  (`eng_crew/discord_service.py`), so a bot that dies at startup says why
  instead of being reported as "started" and then, silently, "stopped".
  `eng-crew discord [--check]` runs it in the foreground with the reason
  printed at you.
- A ticket that needs a person reaches one (`eng_crew/notify.py`): with
  `ENG_CREW_DISCORD_WEBHOOK_URL` set to a Discord channel webhook, eng-crew
  posts when a ticket moves to `done`, when a review comes back
  `changes_requested` or is recorded as review unavailable, when its run
  finishes `failed` or the ticket is `rejected`, when its budget stops it, when
  its pull request is opened, when
  a build is refused because its prerequisites' branches conflict, and when a
  resolution of those conflicts lands or fails. No other transition posts. The push fires from the ticket lifecycle itself —
  `tickets.move` and `tickets.note`, beside the budget check and the retro — so
  a build started from the CLI, the dashboard, MCP `run_task`, Discord or a
  queue pull all notify identically, and the Discord bot does not have to be
  running. Each message names the ticket id, title, project, what happened, the
  spend against budget, the one-line reason (the review verdict, the
  verification gate's own failure line, or the budget note) and a dashboard link
  to the ticket. `ENG_CREW_DISCORD_NOTIFY_USER_ID` @mentions you so the mobile
  push fires, and is the *only* mention the message allows: `@everyone`, `@here`
  and any mention in a ticket's own text ping nobody. Posting is best-effort —
  a timeout (4s), a network error or a non-2xx reply is logged and dropped,
  never failing or delaying a build or a status change — one transition posts
  once, and the webhook URL is a bearer credential, so it is never written to a
  log, to `ticket_events` or to the dashboard. With no webhook configured
  nothing is posted and behaviour is exactly as it was.
- A project's queue can pull its own next ticket (`eng_crew/autopilot.py`).
  Autopilot is a per-project switch, off by default
  (`projects.autopilot_enabled`), set from the CLI (`eng-crew autopilot <path>
  on|off`) or Discord (`/autopilot project:<alias> state:on|off`). On, eng-crew
  starts the first *unblocked* ticket in that project's `ready` queue whenever a
  WIP slot frees — a ticket reached `done`, a claim came off — and on a periodic
  check (`ENG_CREW_AUTOPILOT_POLL_SECONDS`, run by the dashboard and the Discord
  bot) in case that signal was lost. The build is
  `dispatch.build_ticket`, the path Discord's `/build` takes, so the WIP limit,
  the ticket budget, the independent review and the retro all apply unchanged.
  Both approvals stay with the person: autopilot pulls from `ready` and never
  approves a `backlog` ticket, and it never merges, never pushes and — being one
  of `tickets.ROBOTS` — cannot move a ticket to `shipped`. A failed run, a
  rejection, a prerequisite conflict or a budget stop switches that project's
  autopilot off and posts the cause to Discord (`notify.autopilot_off`), and it
  never retries a ticket by itself. Each project also has a daily spend cap for
  autopilot's own builds (`projects.autopilot_daily_cap_usd`, else
  `ENG_CREW_AUTOPILOT_DAILY_CAP_USD`): at the cap autopilot switches off and
  posts that too, while a build a person started is their spend and does not
  count against it. The two hooks are in the places every surface already passes
  through — `tickets.move` for the freed slot and `notify.ticket_event` for the
  failure — so the CLI, the dashboard, Discord and MCP all behave identically,
  and neither can raise into a transition. Off, nothing is pulled and behaviour
  is exactly as it was.
- A Claude usage limit is a pause, not a failure (`eng_crew/usage_limit.py`).
  A run that stops on one — the CLI's `CLIErrorResult` with limit text, at the
  start or mid-build, a repair pass included — is recorded with run status
  `usage_limit`, and its ticket goes back to `ready`, not `rejected`. That run
  is not in the ticket's failure history or its build count, and the limit
  itself charges nothing. The run's worktree is kept, and the ticket's next
  build continues in it, on the same branch and base, so finished work is not
  lost. Autopilot is not switched off: it pauses for every project until the
  reset time read from the message (in the zone the message names; one hour
  when no time can be read), stored in `app_state` so every process sees it,
  and posts one Discord message with that time in the user's zone
  (`ENG_CREW_TIMEZONE`, else the message's, else the machine's). The first
  pull after the reset time continues by itself. After three automatic
  continues in one day (`autopilot.MAX_LIMIT_CONTINUES_PER_DAY`), the next
  limit switches autopilot off for every project and posts once, asking a
  person.
- A resumed run of a ticket is a build of that ticket (`run.resume_run`, the
  one function behind `eng-crew resume`, the MCP `resume_run` tool and the
  dashboard's Resume button; the last two pass `detach=True`, which checks the
  refusals and then starts `eng-crew resume` in its own process). It goes
  through `run.run_ticket`, so the claim, WIP limit, budget, spend, lifecycle,
  review and QA are a build's, and a second usage limit pauses it again. A
  `backlog` or `rejected` ticket is approved to `ready` first, credited to the
  person. A paused run whose ticket builds again, by a resume or any other
  build, becomes run status `resumed` (`usage_limit.RESUMED_STATUS`); like
  `usage_limit` it is not a failure or a build. A run with no ticket resumes as
  a new run, and continues in its worktree if a usage limit paused it.
  `run.resume_refusal` refuses, before anything changes: a ticket that is
  building, in flight, done or shipped; a run a newer run of the ticket
  replaced; anything a build would refuse (WIP, budget, prerequisites, another
  active run of the project); and a run still recorded as running.
- A failing ticket is read for you (`eng_crew/triage.py`). Triage is on by
  default; `ENG_CREW_TRIAGE_ENABLED=false` turns it off. A ticket whose run
  finishes `failed`, whose review comes back `changes_requested` or is
  recorded review unavailable, that its budget stops, or whose build is refused for a prerequisite conflict gets
  one advisory diagnosis written into `ticket_events` by the actor `triage`: a
  category — exactly one of real_bug, flaky_test, environment,
  unclear_criteria, budget_exhausted, merge_conflict, unknown — a plain
  summary, and one suggested next step. The evidence is only what was already
  recorded: the run's status and the verification gate's own summary, the tail
  of the run's log (cut to `ENG_CREW_TRIAGE_MAX_LOG_CHARS`), the latest review
  verdict and the ticket's history. The model is configurable
  (`ENG_CREW_TRIAGE_PROVIDER`, `ENG_CREW_TRIAGE_MODEL`) and defaults to a local
  Ollama one, so it costs nothing and is not charged to the ticket's budget; a
  CLI provider is run with every file and shell tool denied. It is advisory
  only: it never moves a ticket, starts a run, retries a build or changes a
  budget. It is best-effort: a model that cannot be reached, errors or answers
  unreadably records nothing as a verdict, logs the reason and never raises
  into the transition that triggered it. Nor does it hold that transition up:
  automatic triage runs on a thread of its own, one diagnosis at a time, and
  the Discord push for a triaged fact goes out from that thread once the
  diagnosis is in. An Ollama model is asked with thinking off and its reply
  held to a JSON schema of the three fields, so a local reasoning model
  answers in seconds rather than minutes — while a budget stop and a merge
  conflict are recognised from the recorded events even with no model at all,
  and a recorded fact overrides the model's guess. The trigger hangs off the
  same recognition as the Discord push (`notify.ticket_event`), so every
  surface triages identically and the push carries the category and the next
  step when a webhook is configured. Off, nothing is called and nothing is
  recorded. `eng-crew triage <id>` runs it on demand whether or not the
  automatic hook is on, and so do the dashboard card's Diagnose failure button
  and Discord's `/triage <ticket_id>` — those two only for a ticket failing
  *now* (`triage.failure_kind`: its run failed or it was rejected, its review
  asked for changes or could not run, its budget stopped it, or a conflict
  refused its build and nothing has been built or resolved since), refused
  with the reason otherwise or while one is already running, sharing one
  pre-flight (`triage.refusal`). The card shows the latest diagnosis — its
  category, summary and next step — for as long as the ticket is still in
  that failure, and not once it has moved past it.
- A rejected ticket goes back in the queue only after a check of why it
  failed (`eng_crew/retry.py`). `retry.check` reads the last failure cause, the
  spend and the budget; `retry.retry` refuses — and says why — when the last
  run's red phase found its new tests pass without the change (`[RED]`, so no
  code change may be needed), when the last two builds failed the same way, or
  when a person rejected it (a run-settling note is a failed run, whoever it is
  credited to). `force` overrides the refusals, is recorded on the ticket with
  the actor, and is never an eng-crew robot's to give. Under 25% of the budget
  left is a warning naming `eng-crew budget <id> <amount>`, not a refusal.
  Discord has one `/retry <ticket_id> [force] [build]`: it shows the check and
  moves nothing until its Retry button is pressed, and only with `build:true`
  does it build — through `build_reply`, the path `/build` takes, under the WIP
  limit; without it the ticket waits in `ready` for autopilot or `/build`.
  `eng-crew retry <id> [--force] [--build]` is the same function. Discord's
  `/resume <project>` (`autopilot.resume`) shows a usage-limit pause and its
  reset time: before it, nothing starts; after it, autopilot continues for
  that project at once, switched back on in the person's name if it was off.
- Every agent CLI call eng-crew makes — builders, repair passes, the ticket
  reviewer, the manager, the discussion agent — runs with an explicit MCP
  configuration and `--strict-mcp-config` (`eng_crew/mcp_policy.py`), so it
  ignores the user's global and project MCP servers rather than inheriting
  whatever can mail, trade or dispatch on their behalf. eng-crew's own server is
  never among an agent's servers, however it is spelled: a run may not dispatch,
  plan or build other eng-crew work from inside itself. What agents do get is
  `ENG_CREW_AGENT_MCP_SERVERS` — inline JSON or a path to a JSON file, empty by
  default — and a sandboxed call (the reviewer) gets none at all.
- A session that names its tools is limited to them: the Claude CLI provider
  passes the caller's `allowed_tools` as `--tools` rather than `--allowedTools`
  (`providers/claude_cli._build_cmd`). Every agent session runs with
  `--dangerously-skip-permissions`, under which `--allowedTools` only
  pre-approves — a session given `--allowedTools Read` still ran Bash — while
  `--tools` decides which built-in tools exist in the session at all. So the
  simple executor, the single-agent builder, a repair pass, the conflict
  resolver, calibration, the manager and the discussion agent can each use
  only the tools they name, and one whose list leaves out Bash cannot run
  Bash. `--tools` covers built-in tools only: MCP tools come from the
  session's explicit MCP config and stay usable beside it. A session that
  names no tools keeps the default set, and the reviewer sandbox is unchanged
  — no tool list, `--disallowedTools` for every file and shell tool, no MCP,
  one turn.
- Every such session also loads **project settings only**
  (`--setting-sources project`), so it does not inherit the user's own settings
  or hooks — a personal SessionStart brief, a Stop hook that posts somewhere —
  and does not pay for them on every call eng-crew makes. The project's own
  CLAUDE.md and `.claude/skills` are memory and skills, not settings, and are
  still loaded (which is why `--bare` is not what is used). What a session does
  get is eng-crew's *own* hooks, handed to it through eng-crew's own settings
  file (`--settings`, written under `<data dir>/agent-sessions`, so the target
  project receives no files): a **PreToolUse guard** (`eng_crew/hooks.py`) that
  refuses `git push`, a git command that would move `main`/`master` or point at
  another checkout, an Edit/Write outside the session's working directory, a
  write to a `.env`, and any call that names eng-crew's live data directory or
  its tracking.db (written out, relative, `~`- or Git Bash-spelled) — each with
  a reason the agent reads, while leaving a run's
  ordinary work, the conflict resolver's merges inside its worktree included,
  alone; and a **SessionStart `compact` hook** that puts the ticket's title,
  acceptance criteria and base branch back after a compaction, which is exactly
  when an agent forgets what it was asked for. A session with no ticket gets no
  such hook. Every session, and the verification gate's checks, also run with
  `ENG_CREW_DATA_DIR` (and `ENG_CREW_HOME`) pointed at a scratch directory for
  that run's worktree (`hooks.session_env`, under the system temp directory),
  so eng-crew run from inside a build — its own test suite included, when the
  target is eng-crew itself — opens a throwaway tracker, never the live one.
  The hooks are the standard library and this interpreter — no
  bash-only syntax, so they work on Windows — and the guard fails *closed* (a
  guard that cannot decide refuses) while the compaction hook fails open with a
  warning.
- The project's CLAUDE.md is not carried in the prompt when the session's own
  CLI will discover that file in the directory it runs in
  (`project_context.prompt_context`): it would arrive twice, and the copy spends
  the orientation block's token budget. It is still injected when the file is
  absent there, or for a provider that reads no CLAUDE.md of its own.
- Agent prompts live in `.claude/skills/<name>/SKILL.md` (frontmatter + template),
  loaded by `eng_crew/prompts.py` — edit a prompt without touching agent code.
- Runs execute in their own git worktree and branch (`worktree_isolation`, on by
  default), so a run never stashes your changes or moves the branch you are on.
- Pause is honoured between graph nodes (an agent turn is one CLI call and cannot
  be interrupted mid-flight); resume releases the same run rather than restarting it.
- A run commits its output in the worktree after verification, so the result is a
  reviewable diff on a branch rather than loose uncommitted files.
- One daily job removes spent build worktrees for all registered projects
  (`eng_crew/worktree_cleanup.py`). The dashboard runs it on its own thread.
  `ENG_CREW_WORKTREE_CLEANUP_INTERVAL_HOURS` (24) sets the interval, and 0 sets
  the job to off. One `app_state` row, claimed atomically, gives one run for
  each interval across processes and restarts. A dashboard that was off runs a
  due job at its next start. The job removes a worktree only if all of these are
  true: eng-crew made it (its folder and name), no active, starting or paused
  run uses it, it has no uncommitted files, it is more than 24 hours old, and
  its work is in the default branch (`shipping.default_refs`; a squash merge
  counts) or its run finished with no commit. A condition that the job cannot
  check keeps the worktree. It never removes a project checkout or a branch.
  "Active or starting" is the `worktree_claims` check. A usage-limit pause holds
  its worktree until the ticket builds on a different branch.
  `<data dir>/logs/worktree_cleanup.log` names each removal, its reason and each
  failure. A failure in one project does not stop the others.
- A finished run removes no worktrees unless
  `ENG_CREW_WORKTREE_PRUNE_ON_FINISH=true` (default false). The start of a run
  still prunes clean, fully merged worktrees that are older than 7 days, but
  keeps the newest 5. `eng-crew worktrees` lists worktrees.
  `eng-crew prune-worktrees` applies the daily job's rules to one project, and
  `--dry-run` only lists them with the reason. `--keep` or `--days` prunes by
  age instead.
- A worktree in use is never deleted, however clean it is
  (`eng_crew/worktree_claims.py`). Whoever works in one — a run, from before
  `git worktree add` until it ends; a conflict resolution, a calibration replay,
  a merge or the gate's scratch checkout — holds an OS file lock under the
  repository's git directory. Every delete path takes that lock first: the
  prune at the start and end of a run, the daily job, `prune-worktrees`,
  leftover-directory cleanup and the clearing of an earlier resolution. The OS drops the lock when
  a process dies, so a crashed run's worktree goes under the usual rules. A lock
  that cannot be taken or checked keeps the worktree. Code that makes a worktree
  to work in passes `claim=True` to `create_worktree`.
- A run's branch forks from the project checkout's HEAD by default. Pass a base
  (`eng-crew run --base <branch>`, or `base_branch` to `run_task`) to stack the
  run on an earlier run's branch instead.
- Every execution tier (simple / single-agent / full graph) exits through a deterministic
  verification gate (`eng_crew/verify.py`) that runs the project's own tests and build.
  A run that leaves the tree broken is recorded as `failed`, not `completed`.
- The gate runs pytest in parallel only for a project that opted in with
  `[tool.eng-crew] parallel-tests = true` in its `pyproject.toml`
  (`verify.parallel_opt_in`) and whose interpreter (`python_for`) has
  pytest-xdist; else it runs the tests as before. Nothing is installed into a
  project. The command gets `-n N --dist=loadfile`, N from
  `ENG_CREW_VERIFICATION_TEST_WORKERS` (2; 0 or 1 is serial). N is never derived
  from the core count (no `-n auto`): 10 processes with antivirus once hung a
  computer. The red phase stays serial. eng-crew opts in, so its tests must be
  safe under workers: `tests/conftest.py` gives each worker its own
  `ENG_CREW_DATA_DIR`. While you work on eng-crew, never run the suite with
  more than 2 workers, and run no other heavy check at the same time.
- Tests start as few programs as they can, because process starts are the
  suspected load that once hung a computer. A test repository is built once for
  a session and copied (`tests/repo_templates.py`: `copy`, `read_ref`); do not
  run `git init`/`commit`/`push` in each test. A fake pass or fail replaces a
  Python child only where the child's behaviour is not what the test checks.
  `git_skill.repo_root` reads an ordinary checkout or linked worktree from the
  disk and asks git for every other layout.
- A check that passes `ENG_CREW_VERIFICATION_TIMEOUT` has its whole process
  tree killed (`eng_crew/process_tree.py`: a Windows job object, a POSIX process
  group). The summary names the limit and the setting
  (`VerificationResult.time_limit_note`), as do the ticket's run note and the
  dashboard. A pytest run that only timed out, with no failing test reported,
  gets no repair pass, in a build or a calibration replay (`only_slow`); the
  run still fails.
- A failed check says which tests failed (`eng_crew/failed_tests.py`). The
  names are read from the check's whole output, before it is cut: pytest's short
  summary, and the reports of `cargo test`, `go test` and `npm test` (jest,
  vitest, TAP). Each failing gate run, the first and the one after each repair,
  puts them in the run log and in a `verify_failed_tests` run event. The run row
  keeps those of the last gate run (`runs.failed_tests`; a pass clears it), and
  the same text is added below the gate's line in `final_summary`, which stays
  as it was. At most 20 names and 2000 characters, with the number left out. A
  check that names no test keeps the end of its output instead (600 characters).
  All of it is redacted first. Triage gets the names and the last repair pass's
  closing note, together within `ENG_CREW_TRIAGE_MAX_LOG_CHARS`; the ticket's
  Technical details and the Discord failed-run message show the names, the
  message within its 2000 characters. It changes no verdict and retries
  nothing. Tests: `tests/test_failed_tests.py`.
- The gate also runs the linters and type checkers the project has *configured*
  — ruff, mypy, eslint/`npm run lint`, tsc/`npm run typecheck`, cargo clippy —
  detected from files in the repo, never from what happens to be installed, so
  a project with none configured verifies exactly as it did before
  (`ENG_CREW_VERIFICATION_LINT=false` turns them off). A run answers only for what it
  introduced: the check is pointed at the files the run changed (one that needs
  the whole project, like tsc or clippy, is run whole and its findings filtered
  to lines naming those files — mypy reports modules the run never opened), and
  what survives is compared against the same check run against the run's base
  in a scratch worktree, so a violation that only moved, or that the project
  already lived with, is not this run's. The new findings go into the failure
  report a repair pass is handed, like a failing test.
- When a task carries acceptance criteria (tickets do), the single-agent builder
  works test-first: it writes tests encoding the criteria, confirms they fail,
  then implements until they pass. The gate's red phase then replays those tests
  against pre-change code and is strict by default — a new test that passes
  without the change fails the run. "Pre-change code" is normally the run's own
  base, and the run log names which base the comparison used. It cannot be that
  base for a follow-up stacked on an earlier ticket's unmerged branch: that
  branch already carries the earlier work, so tests covering it pass there
  however well they discriminate. A run whose tests pass against a base its
  mainline does not contain yet is compared a second time, against the point
  where that base left mainline (`git_skill.mainline_branch`), and judged on
  that — so the follow-up is not rejected, while a test that proves nothing is
  still rejected in both places. A run based on mainline gets one comparison,
  exactly as before. A run that adds no tests skips the phase,
  unless the task carried acceptance criteria and the project has a test suite:
  then adding no tests fails the run too, since test-first never happened.
  A repair pass may not rewrite a test the failures it was handed never named
  (the test lock) — except the pass that finishes a build cut off by its turn
  limit, which is still the build writing its own tests. The test files that
  pass changed, and any a warn-mode lock let through, are named to the ticket
  reviewer, who is told to check they were not weakened.
- When the project has a web frontend (`agents/single_agent.has_web_frontend`)
  — a package.json depending on a UI framework, HTML pages/templates of its own,
  or a full HTML page inside its Python source (a doctype or `<html>` tag and a
  closing `</html>` or `</body>` in one file) — or when the task or its criteria
  ask for a web page, a dashboard or a user interface
  (`agents/single_agent.task_asks_for_ui`, so a project's first screen gets it;
  a UI the task rules out or only scrapes does not count)
  — the builder's prompt carries a UI quality bar (`.claude/skills/ui-quality`):
  a type scale, neutrals with brand colours as accents, elevation and
  interaction states, designed fallbacks for images, empty, loading and error
  states, human labels instead of raw enum values, phone-width layout and
  accessibility, building on the project's own tokens and shared components
  rather than inventing new ones. A project with no UI, on a task that asks
  for none, is not handed it. The scan is shallow and skips dependencies and
  build output; HTML files and Python pages in tests or documents (`tests/`,
  `docs/`, `test_*.py`) do not count. It reads at most
  `_MAX_PYTHON_READS` Python files and `_MAX_PACKAGE_READS` package.json files,
  `_MAX_READ_BYTES` of each, and passes over a file it cannot read.
- The **Entroly** context optimizer (`eng_crew/entroly_integration.py`) is an
  optional extra, off by default (`ENTROLY_ENABLED`, with `ENTROLY_QUALITY` and
  `ENTROLY_TOKEN_BUDGET`). Enabled and installed, a run refreshes the project's
  Entroly index before the agents start, the project context they are handed is
  compressed to the token budget, and `entroly` is added to the MCP servers the
  CLI gives agents (`providers/claude_cli._extra_mcp_servers`, so a sandboxed
  session still gets none). Off, or with the CLI missing, eng-crew behaves
  exactly as it does without it, and every entry point falls back to the
  uncompressed context rather than failing a run. `/api/entroly/status` and the
  dashboard card report the real state.
- Every Claude model id is written once, in `eng_crew/models.py`, and every
  module reads it from there — the stacks, the manager, the discussion agent,
  the review sandbox, the dashboard intake, the vision distiller. A grep of
  `eng_crew/` for a Claude id finds only that file. The stacks route to the
  current generation (`claude-opus-5-6`, `claude-sonnet-5-6`,
  `claude-haiku-5-5`); a previous generation stays selectable and stays priced,
  because somebody pinned it on purpose.
- That module is also the one price table. `providers/base.py` (`COST_RATES`)
  and `usage.py` (`_PRICING`) are built from it, so they cannot disagree about
  what a call cost. A call on a model with no known price is **never** recorded
  as $0 — the old behaviour, which let a ticket spend past its budget without
  the budget noticing: `models.price_for` logs a warning and charges the
  highest rate it knows, so the budget still stops the run. A model run locally
  or on a free tier is priced at zero explicitly, so it is known to be free
  rather than merely unpriced.
- Every Claude session says how hard to think, explicitly
  (`--effort`, `models.effort_for`) rather than inheriting whichever default
  the resolved model happens to carry. The ticket's complexity tier sets it —
  simple=low, medium=medium, complex=high — and two things raise it, never
  lower it: acceptance criteria, because a test-first build has to write tests
  that genuinely fail before the change, and a security area
  (`projects`/`tickets` area, threaded to the run as `ticket_area`). The
  builder, the simple tier, a repair pass, the conflict resolver, the ticket
  reviewer, the manager, the discussion agent and the dashboard intake each
  name their level; a caller that names none still gets one.
- **Calibration** (`eng_crew/calibrate.py`) measures a (model, effort) pair
  on work already shipped. The golden set is config
  (`ENG_CREW_CALIBRATION_GOLDEN_SET`, else `eng_crew/golden_tickets.yaml`): a
  ticket id and the commit its build started from, and an invalid entry is
  refused naming the entry. `calibrate.replay` rebuilds one golden ticket in a
  fresh worktree on a throwaway branch at that commit with the given model and
  effort and runs the gate. When the gate fails, the replay takes the repair
  passes a real build gets — the same failure report and repair prompt
  (`agents/verifier.repair_prompt`), on the replay's own model and effort, in
  its worktree — and runs the gate again, until it passes or
  `ENG_CREW_CALIBRATION_MAX_REPAIR_PASSES` passes have run (unset: the build's
  `verification_max_fix_attempts`; 0 is the old one-shot replay). Only when
  the last gate passes does the ticket reviewer run (`review.judge`, which
  records nothing). It returns gate pass/fail, the checks that failed before
  any repair and after the last, the repair passes used, the verdict, the
  build, repair and review costs and the turns. It never moves an existing
  branch, never touches the ticket or its budget, and removes its worktree and
  branch afterwards, also when the build or a repair raises.
  `eng-crew calibrate replay --pair <model>:<effort>` (repeatable, `calibrate.compare`)
  replays the whole golden set for each pair, prints each ticket's checks
  before and after repair, and one table with the pairs side by side: gate
  pass rate, approvals, total cost and cost per passing ticket. A replay that
  raises is reported against its ticket and the rest still run; a bad pair or
  golden set is a readable error and a non-zero exit.
  `eng-crew calibrate` (alone, or `calibrate models`) lists the models the
  provider offers and flags any newer than the active stack's.
  `eng-crew calibrate run` (`calibrate.run_calibration`) replays every golden
  ticket with each candidate `--candidate <model>@<effort>` (default: the
  stack's builder at medium and high). It first shows an estimated cost
  (`ENG_CREW_CALIBRATION_REPLAY_ESTIMATE_USD`, scaled by the model's price and
  the effort) and replays nothing without explicit approval (`--yes`, or the
  prompt); a spend cap (`ENG_CREW_CALIBRATION_SPEND_CAP_USD`, `--cap`, always
  positive) stops it before the next replay that would pass the cap, and the
  report says so. The report — one row per candidate: gate pass rate, reviewer
  verdicts, total cost, mean turns — is printed as a table and saved under
  `<data dir>/calibration`, where the dashboard's read-only Calibration page
  (`GET /api/calibration/reports`, newest first) shows it. Calibration never
  changes the stack, its overrides or a .env: a person picks the setup.
- The **Console** (`eng_crew/console.py`, `dashboard/routers/console.py`) is a
  live Claude Code session the user drives from the dashboard, in a registered
  project. It is off unless `ENG_CREW_CONSOLE_ENABLED=true`; while off, its page
  says how to switch it on and every `/api/console` endpoint answers 404 and
  starts nothing. Unlike a build, it does not skip permissions: it runs with
  `--permission-prompt-tool stdio`, and each `can_use_tool` request becomes a
  card in the chat (the full command, or the file path and diff) with Allow
  once, Always allow for this session and Deny with a reason the agent reads.
  For a shell command, Always allow is scoped the way the Claude Code
  terminal's "don't ask again" rules are (`console.always_rules`): the command
  is split into its parts — on `;`, `&&`, `||`, `|`, newlines, and into each
  `$(…)`, backtick and `(…)` subshell — and gets one rule per part, the program
  (`pytest`) or, for git, npm, cargo, docker, gh and similar, the program and
  its subcommand (`git status`) — both levels where there are two (`gh pr
  view`, `npm run test`, `docker compose ps`). A later command is allowed by
  the session only when every part is covered, and the card's label names
  exactly what will be. Interpreters and shells (python, node, bash,
  powershell…), commands run through env, sudo, xargs, eval or `find -exec`,
  subcommands that change what a later allowed call runs (`git config`), and
  any command the splitter cannot read with confidence get no Always allow —
  only Allow once and Deny. A file tool's
  (Read, Edit, MultiEdit, Write, NotebookEdit, NotebookRead — `console.FILE_TOOLS`)
  Always allow is scoped to the session's project folder: it is offered only
  when the call's path is inside that folder, its label names the tool and the
  folder, and it covers a later call of that tool only when the path resolves
  inside the folder once `..` and symlinks are followed (`console.path_in_folder`).
  A path outside the folder, or no path, gets only Allow once and Deny; the log
  records the decision with scope `session` and the `folder`. Any other
  tool's rule is the tool itself. The tool waits for the answer. Silence past
  `ENG_CREW_CONSOLE_PERMISSION_TIMEOUT_SECONDS` is a denial, and a disconnect is
  never an allow: the transcript is a list the browser reads and replays, so a
  reload finds the same pending card. A card that a dashboard restart left
  unanswered is closed as denied. The session follows the agent policy (explicit
  MCP config with `--strict-mcp-config`, project settings only, the guard hook,
  explicit `--effort`). Each turn's cost is shown, and a session at
  `ENG_CREW_CONSOLE_SESSION_CAP_USD` starts no new turn. Every decision goes to
  `<data dir>/console/permissions.jsonl`, readable on the page, and `.env`
  values are redacted from that log and from the chat. The session's Claude
  process starts without eng-crew's secrets (`console.session_env`): every
  variable eng-crew's .env files define and every credential-named one is
  removed, while PATH, home, temp, system and locale variables stay so the CLI
  still uses its own login. `ENG_CREW_CONSOLE_ENV_ALLOWLIST` (empty by
  default) lets named variables through. Builds' agents are not filtered.
  With `ENG_CREW_CONSOLE_ENG_CREW_MCP=true` (unset means no) the Console — and
  only the Console — also gets eng-crew's own MCP server, as `project-starter`
  (`mcp_policy.own_server`, passed as `own=` by `console.build_command` and by
  nothing else), so the chat can file and build tickets and manage services.
  Builders, repair passes, the resolver, the reviewer, triage, the manager and
  the discussion agent still never get it under any spelling. An eng-crew tool
  that starts, stops or spends (`run_task`, `resume_run`, `start_services`,
  `stop_services`, and any tool not named read-only) offers only Allow once and
  Deny; the read-only `list_projects` and `services_status` may be
  always-allowed. `stop_services` for the dashboard or `all` is refused before
  any card (`console.policy_refusal`, logged `by: policy`), and the server
  refuses it again for a Console caller, because the Console runs inside the
  dashboard. A build the Console dispatches is an ordinary ticket, charged to
  that ticket's budget and never to the session's cap.
- Dashboard at configurable port (default 9000)
- eng-crew's MCP tools are served two ways from one server object
  (`eng_crew.mcp_server.mcp`): over stdio for Claude Code, unchanged, and over
  streamable HTTP at the dashboard's `/mcp` (`eng_crew/dashboard/mcp_http.py`)
  for a remote Claude connector. `/mcp` checks `Authorization: Bearer
  <ENG_CREW_MCP_TOKEN>` itself, independent of Cloudflare Access. As an
  alternative, not a replacement, it admits a connector that signed in through
  Access OAuth: a `Cf-Access-Jwt-Assertion` that verifies (RS256 only) against
  the keys at `ENG_CREW_CF_ACCESS_TEAM_DOMAIN`'s `/cdn-cgi/access/certs`, is
  issued by that domain for `ENG_CREW_CF_ACCESS_AUD`, is not expired and
  carries an email in `ENG_CREW_CF_ACCESS_ALLOWED_EMAILS` (case-insensitive).
  Either valid credential admits — a wrong bearer does not cancel a valid JWT.
  With any of the three unset the header is ignored and no key is fetched. The
  keys are cached (`KEY_CACHE_SECONDS`) and refetched — for an unknown key id
  or after a failed fetch — at most once per `KEY_REFRESH_SECONDS`, off the
  event loop's blocking path. With neither credential configured it refuses
  everyone (401); a key fetch or verify error is a 401, never a 500, and every
  401 reads the same. Neither the JWT nor the keys are logged. It is stateless
  with JSON replies, and the SDK's DNS rebinding check is off so a tunnel's
  public Host header is accepted — the credentials are what protect it. No
  other route needs them. A connector can act as well as read: `run_task`
  files and builds a ticket over `/mcp` as over stdio, and `set_autopilot
  (project_path, state)` turns a registered project's autopilot on or off
  through `autopilot.set_enabled` — the CLI's and Discord's `/autopilot` path —
  in a person's name (`user`, never one of `tickets.ROBOTS`), replying with the
  new state and today's spend against the cap. An unregistered path is refused
  with a reason, not registered.
- Supports multiple LLM providers: Anthropic Claude CLI, OpenRouter, Gemini
