# eng-crew

An autonomous AI engineering team that decomposes, codes, reviews, and executes software tasks on any project.

The pipeline runs: **architect → critic → approval → coders → reviewer → executor**

## Quickstart

eng-crew is not on PyPI. Install it from a clone of this repository.

### Before you start

Install these programs:

- [Python](https://www.python.org/downloads/) 3.11 or newer.
- [git](https://git-scm.com/downloads).
- [Claude Code](https://claude.ai/code). eng-crew builds with it and uses your Claude login.

Tell git who you are:

```bash
git config --global user.name "Your Name"
git config --global user.email "you@example.com"
```

Install Claude Code on Windows, in PowerShell:

```powershell
irm https://claude.ai/install.ps1 | iex
```

Install Claude Code on macOS or Linux:

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

Then open a new terminal and sign in:

```bash
claude auth login
```

On Windows, use this installer. eng-crew cannot start the `claude.cmd` script
that an npm installation makes.

### 1. Install

On Windows, in PowerShell:

```powershell
git clone https://github.com/VSJ-superhub/eng-crew
cd eng-crew
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[mcp]"
```

If PowerShell does not run the activation script, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` one time.

On macOS or Linux:

```bash
git clone https://github.com/VSJ-superhub/eng-crew
cd eng-crew
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[mcp]"
```

The `eng-crew` command works in a terminal where the virtual environment is
active. To work on eng-crew itself, install `".[dev,mcp]"`.

### 2. Configure

In the `eng-crew` folder:

```bash
cp .env.example .env
```

With only a Claude login, add these two lines to `.env`:

```dotenv
ENG_CREW_TICKET_REVIEWER_PROVIDER=claude_cli
ENG_CREW_ARCHITECT_PROVIDER=claude_cli
```

Without them, the ticket review and the planner call the Anthropic API, which
needs `ANTHROPIC_API_KEY`.

**Where `.env` and the data live.** Running from a clone of this repository,
eng-crew uses the `.env` and `.eng-crew/` directory beside `eng_crew/` — if you
already have those, nothing moves. Installed as a package (not from a clone),
there is no such directory to use (it would be `site-packages`), so eng-crew
reads `~/.eng-crew/.env` and then a `.env` in the directory you run it from,
which wins; and it keeps its database, logs and run artifacts under
`~/.eng-crew`. Point that elsewhere with `ENG_CREW_HOME`, or set
`ENG_CREW_DATA_DIR` to put only the data somewhere specific.

**Other providers.** `ENG_CREW_STACK` selects the models for each role.
`ENG_CREW_PROVIDER` alone does not change the models of a stack.

| `ENG_CREW_STACK` | Builds run on | Plan and review use | You need |
|---|---|---|---|
| `quality` (default) | Claude Code | Anthropic API, or your Claude login with the two lines above | A Claude login |
| `fast` | [Gemini CLI](https://github.com/google-gemini/gemini-cli) | Gemini API | `GEMINI_API_KEY` |
| `free` | Claude Code | OpenRouter free models | `OPENROUTER_API_KEY` and a Claude login |

For a stack that is not `quality`, delete the `ENG_CREW_*_MODEL` lines from
`.env`. For the `fast` stack, install the CLI with
`npm install -g @google/gemini-cli` and run `gemini` one time to sign in. Claude
Code also drafts acceptance criteria and runs Ideate, in every stack.

### 3. Check the setup

```bash
eng-crew doctor                        # this computer, and each shared project
eng-crew doctor /path/to/your/project  # this computer and one project
```

`doctor` prints one line for each check: `PASS`, `WARN` or `FAIL`, with the
correction. It checks Python, git and your git identity, the provider CLI and
its sign-in, the keys that the roles need, the MCP extra, the data directory,
the dashboard port, the `.env` files and the user skills. For a project with the
[GitHub import](#github-issues) on, it also checks the `gh` sign-in, access to
the repository and the default branch.

It changes no file, makes no paid model call and shows no secret value. It exits
with code 1 if a necessary item is missing.

### 4. Add eng-crew to Claude Code

This registers eng-crew's MCP server for all your Claude Code sessions. Run the
command in the `eng-crew` folder.

On Windows, in PowerShell:

```powershell
claude mcp add --scope user project-starter -- "$PWD\.venv\Scripts\python.exe" -m eng_crew.mcp_server
```

On macOS or Linux:

```bash
claude mcp add --scope user project-starter -- "$PWD/.venv/bin/python" -m eng_crew.mcp_server
```

Then install eng-crew's [user skills](#ask-claude-code-the-user-skill):

```bash
eng-crew install-skills
```

### 5. Run a task

Start the dashboard in a second terminal. Activate the virtual environment there
too.

```bash
eng-crew dashboard
```

Open **http://localhost:9000**. Then run a task:

```bash
eng-crew run "Add pagination to the users table, 20 rows per page" /path/to/your/project
```

The dashboard shows the progress. The work is on a new branch of your project.

With `ENG_CREW_ENABLE_MULTI_AGENT=true`, the run stops after the architect makes
a plan. Review the subtasks on the dashboard, then click **Approve**. To skip the
approval:

```bash
eng-crew run --no-approval "Fix the login bug" /path/to/your/project
```

## Set up one shared project for a group

Each person runs a separate eng-crew: a separate tracker database and a separate
Claude login. The group shares one GitHub repository. GitHub holds the task list
and the pull requests.

### One time, for the repository

1. Create the repository on GitHub.
2. Give each person write access to it.
3. Write the team decisions in the `CLAUDE.md` of the repository. Each person's
   builds read it.
4. Add `.env` and `.yourmemory/` to the `.gitignore` of the repository.
5. Agree to merge only through eng-crew. See
   [Review and merge shared pull requests](#review-and-merge-shared-pull-requests).

### Each person, one time

1. Do the [Quickstart](#quickstart) steps 1 to 3.
2. Install the [GitHub CLI](https://cli.github.com/).
3. Sign in to GitHub and get the project. Replace `OWNER`, `REPO` and
   `YOUR-LOGIN` with your values.

```bash
gh auth login
gh auth setup-git
git clone https://github.com/OWNER/REPO
```

4. Mark the project as shared, then turn on the import with your login.

```bash
eng-crew shared      /path/to/REPO on
eng-crew github-sync /path/to/REPO on --account YOUR-LOGIN
eng-crew auto-pr     /path/to/REPO on   # optional: a pull request for each finished ticket
```

5. Install the user skills.

```bash
eng-crew install-skills
```

6. Register the MCP server with `claude mcp add`, as in
   [Quickstart step 4](#4-add-eng-crew-to-claude-code).
7. Check the setup. Correct each `FAIL` line.

```bash
eng-crew doctor /path/to/REPO
```

### Day to day

1. One person [creates the issues](#create-and-change-shared-issues) from a goal
   and assigns them.
2. Each person imports the assigned issues with `eng-crew sync /path/to/REPO`.
3. Each person approves and builds their tickets.
4. A different person [checks and merges](#review-and-merge-shared-pull-requests)
   each pull request.

To update eng-crew, run these commands in the `eng-crew` folder. All persons must
use the same version or a newer one.

```bash
git pull
pip install -e ".[mcp]"
eng-crew install-skills
```

## Configuration reference

All settings are environment variables (see `.env.example` for the full list).

| Variable | Default | Description |
|---|---|---|
| `ENG_CREW_STACK` | `quality` | The models for each role: `quality`, `fast`, `local`, `deepseek`, `free` |
| `ENG_CREW_PROVIDER` | `claude_cli` | LLM provider for a role that the stack does not name: `claude_cli`, `gemini_cli`, `anthropic`, `gemini`, `openrouter` |
| `ANTHROPIC_API_KEY` | — | Anthropic API key (only needed for `anthropic` provider) |
| `GEMINI_API_KEY` | — | Google Gemini API key (only needed for `gemini` provider) |
| `OPENROUTER_API_KEY` | — | OpenRouter API key (only needed for `openrouter` provider) |
| `ENG_CREW_ARCHITECT_MODEL` | `claude-sonnet-5-6` | Model for architect agent |
| `ENG_CREW_CODER_MODEL` | `claude-sonnet-5-6` | Model for coder agents |
| `ENG_CREW_REVIEWER_MODEL` | `claude-sonnet-5-6` | Model for reviewer agent |
| `ENG_CREW_BUDGET_USD` | `5.00` | Max spend per run in USD (0 = unlimited) |
| `ENG_CREW_DASHBOARD_PORT` | `9000` | Dashboard port |
| `ENG_CREW_MCP_TOKEN` | — (empty: `/mcp` refuses all) | Bearer token for the dashboard's `/mcp` endpoint |
| `ENG_CREW_CF_ACCESS_TEAM_DOMAIN` | — (empty: Access sign-in off) | Cloudflare Access team domain (`<team>.cloudflareaccess.com`) whose keys sign the `/mcp` JWT |
| `ENG_CREW_CF_ACCESS_AUD` | — (empty: Access sign-in off) | Audience (AUD) tag of the Access application in front of `/mcp` |
| `ENG_CREW_CF_ACCESS_ALLOWED_EMAILS` | — (empty: admits nobody) | Comma-separated emails an Access JWT may carry to use `/mcp` |
| `ENG_CREW_REQUIRE_APPROVAL` | `true` | Pause for human approval before coding |
| `ENG_CREW_VERIFICATION_TIMEOUT` | `300` | Seconds that one check of the verification gate can run. See [The test check](#the-test-check) |
| `ENG_CREW_VERIFICATION_TEST_WORKERS` | `2` | Most pytest processes for a project that selects parallel tests (`0` or `1` = one at a time). **A high number can hang a computer** |
| `ENG_CREW_WIP_LIMIT` | `3` | Max tickets in flight per project at once. A project can have its own limit: `eng-crew wip-limit` |
| `ENG_CREW_GITHUB_SYNC_INTERVAL_SECONDS` | `300` | How often the periodic check imports [GitHub issues](#github-issues) |
| `ENG_CREW_PR_CHECK_BUDGET_USD` | `1.00` | What one [check of a shared pull request](#review-and-merge-shared-pull-requests) may spend on its reviewer |
| `ENG_CREW_AUTOPILOT_DAILY_CAP_USD` | `45.00` | What autopilot's own builds may cost one project in a day |
| `ENG_CREW_AUTOPILOT_POLL_SECONDS` | `300` | How often autopilot's periodic check sweeps
| `ENG_CREW_WORKTREE_CLEANUP_INTERVAL_HOURS` | `24` | Hours between two runs of the job that removes spent build worktrees (`0` = off). See [Build worktree cleanup](#build-worktree-cleanup) |
| `ENG_CREW_WORKTREE_PRUNE_ON_FINISH` | `false` | Also remove clean, merged worktrees when a run finishes |
| `ENG_CREW_TIMEZONE` | the limit message's zone, else the machine's | Your IANA time zone, for when a Claude usage limit resets |
| `ENG_CREW_SHIPPED_CHECK_INTERVAL_SECONDS` | `60` | How often a ticket listing may check git for work merged by hand |
| `ENG_CREW_CODER_PARALLELISM` | `2` | Number of parallel coder agents (1–8) |
| `ENG_CREW_DATA_DIR` | `.eng-crew` in a checkout, else `~/.eng-crew` | Directory for the database, logs, and run artifacts |
| `ENG_CREW_HOME` | `~/.eng-crew` | Where an installed eng-crew looks for `.env` and keeps data |
| `ENG_CREW_TICKET_REVIEWER_PROVIDER` | from the stack | Provider for the independent ticket review |
| `ENG_CREW_TICKET_REVIEW_ENABLED` | `true` | Set `false` to skip the independent ticket review |
| `ENG_CREW_TRIAGE_ENABLED` | `true` | Diagnose a failing ticket automatically (advisory only); set `false` to turn it off |
| `ENG_CREW_TRIAGE_PROVIDER` | `ollama` | Provider for the failure triage model |
| `ENG_CREW_TRIAGE_MODEL` | `llama3.2` | Model for the failure triage |
| `ENG_CREW_TRIAGE_MAX_LOG_CHARS` | `8000` | How much of a run's log triage is shown, from the end |
| `ENG_CREW_CONSOLE_ENABLED` | `false` | Switch on the dashboard's Console: a live Claude Code session that asks in the chat before each tool |
| `ENG_CREW_CONSOLE_PERMISSION_TIMEOUT_SECONDS` | `300` | A Console permission request with no answer in this time is denied |
| `ENG_CREW_CONSOLE_SESSION_CAP_USD` | `5.00` | What one Console session may spend before it takes no new message (0 = no cap) |
| `ENG_CREW_CONSOLE_EFFORT` | `medium` | The `--effort` level of a Console session |
| `ENG_CREW_CONSOLE_ENG_CREW_MCP` | `false` | Give the Console (and no other agent) eng-crew's own MCP server: file and build tickets and manage services from the chat. A call that starts, stops or spends always asks, and the Console may not stop the dashboard |
| `ENG_CREW_CALIBRATION_GOLDEN_SET` | eng-crew's own set | Shipped tickets calibration replays: `<ticket id>@<base commit>,...` or a path to a YAML/JSON file |
| `ENG_CREW_CALIBRATION_SPEND_CAP_USD` | `25.00` | `eng-crew calibrate run` stops before the next replay that would pass this (`--cap` overrides) |
| `ENG_CREW_CALIBRATION_REPLAY_ESTIMATE_USD` | `2.00` | Estimated cost of one replay on Sonnet at medium effort; the pre-approval estimate scales it per model and effort |

## The test check

The verification gate runs your project's own tests and build after each build.

### Time limit

Each check can run for `ENG_CREW_VERIFICATION_TIMEOUT` seconds. At the limit,
eng-crew stops the check and each process that the check started. The run fails.
The ticket, the dashboard and the repair prompt name the limit and the setting.
If a pytest run reached the limit with no failed test, eng-crew starts no repair
pass. A repair cannot make a slow test suite correct.

### Parallel tests

eng-crew can run a pytest suite in parallel with
[pytest-xdist](https://pytest-xdist.readthedocs.io/). Do these steps:

1. Make sure that your tests do not depend on their order or on shared data.
2. Add `pytest-xdist` to the development dependencies of your project.
3. Install it in the virtual environment of your project (`.venv` or `venv`).
4. Add these lines to the `pyproject.toml` of your project:

```toml
[tool.eng-crew]
parallel-tests = true
```

Without these lines, eng-crew runs your tests as before. If `pytest-xdist` is not
installed, eng-crew runs the tests one at a time. eng-crew installs nothing in
your project. Tests of one file stay in one process (`--dist=loadfile`). The
check that new tests fail without the change stays serial.

eng-crew uses 2 processes. `ENG_CREW_VERIFICATION_TEST_WORKERS` sets a different
number. It never uses the number of processor cores.

**Warning: a high number can hang a computer whose antivirus examines each new
program.** Many tests start new programs. The antivirus can hold them all, and
you then must restart the computer. More than one build can also run at the same
time.

## Build worktree cleanup

Each build uses its own git worktree. The dashboard runs one daily job that
removes the spent worktrees of all registered projects. If the dashboard was off
when the job was due, the job runs after the next start.

The job removes a worktree only if all of these are true:

- eng-crew made it.
- No active, starting or paused run uses it.
- It has no uncommitted files.
- It is more than 24 hours old.
- Its work is in the default branch, or its run finished with no changes.

The job keeps a worktree if it cannot check a condition. It never removes a
project checkout or a git branch. The file
`<data dir>/logs/worktree_cleanup.log` names each removal and its reason.

To see what the job will remove from a project, run this command:

```bash
eng-crew prune-worktrees /path/to/project --dry-run
```

## Tickets

The unit of work is a **ticket**, not a sprint. A ticket carries acceptance
criteria and moves along a fixed lifecycle:

```
backlog -> ready -> in_progress -> in_review -> in_qa -> done -> shipped
                                                    \-> rejected -/
```

- **Acceptance criteria are required to reach `ready`.** "Ready" means an agent
  could pick the ticket up and know when it is finished, so a ticket with no
  definition of done cannot get there.
- **Moving a ticket to `ready` is the approval step.** The planner only
  proposes: its tickets land in `backlog`, and a human promotes the ones worth
  building.
- **Every status change is recorded** with who made it, so a ticket's history
  shows how it got where it is (`GET /api/tickets/<id>/events`).
- **Runs are linked to the ticket they attempt**, and a run is handed the
  ticket's own title, description, and acceptance criteria.
- **Acceptance criteria make the build test-first.** The builder writes tests
  that encode the criteria and confirms they fail before implementing anything,
  and the verification gate replays those tests against the pre-change code to
  check they actually discriminate. A test that would have passed anyway fails
  the run (`ENG_CREW_VERIFICATION_RED_PHASE=warn` to only report it, `off` to
  disable).
- **A landed run is reviewed by something that is not the builder.** One cheap
  model call reads the run's diff against the ticket's acceptance criteria and
  records `approve` or `changes_requested` with reasons in the ticket's history;
  its cost lands on the run. It has no file tools: when your only provider is a
  CLI one, the review runs through the Claude CLI with every file and shell tool
  disabled, so it cannot edit the code it judges. An approved ticket whose run
  also passed the verification gate moves through `in_qa` to `done`, credited to
  `reviewer` and `qa`. Changes requested leaves the ticket in `in_review` with
  the reasons and starts no new build — moving it back to `in_progress` is your
  call (`ENG_CREW_TICKET_REVIEWER_MODEL`, `ENG_CREW_TICKET_REVIEW_ENABLED=false`).
- **A review that could not run is not a rejection.** No API key for the
  configured reviewer, a provider that errors, an empty reply — none of that is
  evidence about the work. The ticket stays in `in_review` and its history says
  the review was **unavailable** and why, rather than recording a verdict
  nothing actually reached.
- **`done -> shipped` is a human action.** No agent decides a ticket is live.
  eng-crew makes that move in one case only, and it is still the person's act:
  when a ticket's run has been merged into the project's default branch, the
  ticket is shipped with a note naming the commit, so it stops holding a WIP
  slot. The ticket listings run that check themselves (rate-limited), and
  `eng-crew shipped /path/to/project` runs it now.
  Each run writes a random marker into its commit line
  (`Run 12 - verified [eng-crew:<marker>].`), so on a shared repository another
  computer's run 12 ships nothing of yours. The marker holds no computer name,
  user name or path. Keep that line when you squash or cherry-pick. Runs from
  before the marker are still found by their `Run <id>` line. All computers
  that share a repository need this version of eng-crew or a newer one.
- **There are no sprints.** Tickets form one continuous queue ordered by
  priority; `ENG_CREW_WIP_LIMIT` bounds how many are in flight at once. Nothing
  enters `in_progress` past the limit.

### Change a status by hand

Sometimes the record is wrong. For example, you merged the work of a `rejected`
ticket by hand. Correct it in one of these places:

- The **Change status** control on the Tickets page or on a ticket card.
- Discord `/move <ticket_id> <status> [reason]`.
- The CLI: `eng-crew move 42 done --reason "merged by hand"`.

These rules apply:

- You can select `backlog`, `ready`, `in_review`, `done`, `rejected` or
  `shipped`. Only a build sets `in_progress`.
- A step that the lifecycle does not have needs a reason.
- The ticket history records you, both statuses, the reason and a
  "manual change" mark.
- eng-crew itself cannot make a manual change.
- You cannot change a ticket while its build runs.
- A ticket with no acceptance criteria cannot become `ready`.
- A manual change starts no build. If autopilot is on, it can build a ticket
  that you make `ready`.
- A manual change to `shipped` writes the retro.
- The automatic shipped check does not move a status that you set by hand.

Planning a project produces tickets — it does not build the goal text:

```bash
# On the dashboard: open a project -> "Plan project"
eng-crew queue  /path/to/project        # see the queue and the WIP count
eng-crew show 42                        # name, summary and checks (--prompt adds the agent prompt)
eng-crew shipped /path/to/project       # ship the tickets already merged into main
eng-crew ticket 42                      # build one ticket
```

### Start a new project from Claude

The MCP tool `new_project` starts a project from a short brief. In Claude Code,
or in a remote connector on `/mcp`, say "start a new project". Claude asks you
for these items before it calls the tool:

| Item | Required |
|---|---|
| Name | Yes |
| Folder, as an absolute path | Yes |
| Goal | Yes |
| Users | No |
| Tech stack | No |
| Constraints | No |

If a required item is missing, the tool changes nothing and returns the question
for it. A complete call does these steps:

1. It makes the folder, if the folder does not exist.
2. It writes `CLAUDE.md` from the brief. It keeps an existing `CLAUDE.md`.
3. It runs `git init` and makes an initial commit. It makes no commit in an existing repository.
4. It registers the project.
5. It starts the planner in a separate process, then returns the project id.

The planner is a paid model call. Its tickets go to `backlog`. The tool approves
no ticket and starts no build. `list_tickets` shows the tickets. It also shows
when the planner is at work, or why it failed.

The tool keeps each existing file unchanged. When it makes the initial commit of
a folder with files, it leaves out secrets (`.env`, keys) and dependency folders.
It records that list in `.git/info/exclude`. It refuses a relative path, a drive
root and your home folder. A second call does not start a second plan while a
plan is in progress, and it does not plan a planned project again. A plan with
no result after 30 minutes counts as failed.

### Autopilot

A queue that needs `/build` typed once per ticket moves only as fast as your
attention. Autopilot pulls the next ticket itself, per project and off by
default:

```bash
eng-crew autopilot /path/to/project on          # the queue pulls its own work
eng-crew autopilot /path/to/project --cap 20    # a daily spend cap for it
eng-crew autopilot /path/to/project             # where it stands today
```

Both approvals stay with you. Autopilot pulls from the `ready` queue, so
approving a ticket into it is still your move, and a run's output is still a
branch to merge — it never merges, never pushes, and cannot ship a ticket.

- It starts the first *unblocked* `ready` ticket whenever a WIP slot frees (a
  ticket reached `done`, a claim came off), and on a periodic check in case that
  signal was lost. A blocked ticket is passed over, and the WIP limit binds.
- The build is the one `/build` runs, so the independent review, the ticket
  budget and the retro all apply.
- **Any failure switches it off** for that project and posts the cause: a failed
  run, a rejection, a prerequisite conflict, or a budget stop. It never retries a
  ticket by itself.
- At the project's daily spend cap it switches itself off and posts that too.
  Only autopilot's own builds count against the cap — what you start is your
  spend.

### Shared projects

Mark a project as **shared** when other people work on its repository too, each
with their own eng-crew. What eng-crew learned on your other projects then stays
out of that repository.

```bash
eng-crew shared /path/to/project on     # off for every project until you turn it on
eng-crew shared /path/to/project        # where it stands
eng-crew shared /path/to/project off
```

The dashboard's project page has the same switch, and the Projects page marks a
shared project. Turn it on before the first build. When it is on:

- Builds of the project get lessons from its own tickets only.
- No other project gets its lessons, not even a read that names no project.
- A folder inside the project counts as the project.
- A Claude session of the project loads no `CLAUDE.md` from a folder above the
  checkout (your `~/.claude/CLAUDE.md` is one), no Claude auto memory and none
  of `ENG_CREW_AGENT_MCP_SERVERS`.
- The product vision stays in eng-crew. It is not copied to yourmemory.
- A Discord channel or the Ideate page does not carry a conversation between the
  project and a different one.

While any project is shared, calls that have no project folder of their own
(the ticket reviewer, triage, the planner, the multi-agent graph's agents) load
no `CLAUDE.md`, no auto memory and no configured MCP server.

With the switch off for all projects, eng-crew behaves as it did before. The
switch is per computer: each person sets it in their own eng-crew.

Limits:

- The `gemini_cli` provider still loads your `~/.gemini/GEMINI.md`.
- The Console with `ENG_CREW_CONSOLE_ENG_CREW_MCP=true` can still call eng-crew
  tools that show other projects. Each call asks you first.
- eng-crew does not restrict which files an agent can read on your computer.

### GitHub issues

Turn this on to add the GitHub issues assigned to you to a project's backlog.
It is for a repository that more than one person works on, each with their own
eng-crew. It is off for every project until you turn it on.

Before you start:

1. Install the [GitHub CLI](https://cli.github.com/).
2. Run `gh auth login`.
3. Make sure that the `origin` remote of the project points to GitHub.
4. Mark the project as shared: `eng-crew shared /path/to/project on`.

Then:

```bash
eng-crew github-sync /path/to/project on                        # turn the import on
eng-crew github-sync /path/to/project --account my-work-login   # only if you have more than one gh login
eng-crew sync        /path/to/project                           # import now
eng-crew github-sync /path/to/project off
```

The dashboard's project page has the same switch and account field. The
dashboard and the Discord bot also import on a schedule
(`ENG_CREW_GITHUB_SYNC_INTERVAL_SECONDS`).

What becomes a ticket:

- An open issue that is assigned to you.
- The author of the issue is an owner, a member or a collaborator of the
  repository. The issue text becomes an agent prompt, so eng-crew ignores all
  other authors.
- The ticket starts in `backlog`. eng-crew never approves it.
- One issue makes one ticket. A second sync adds no copy.

**Acceptance criteria** come from a `Done when` section of the issue. If there
is none, they come from its checklist (`- [ ]`). If there is neither, the ticket
says so, and you must add criteria before you approve it. eng-crew does not
import text in HTML comments.

**Edits.** A ticket in `backlog` follows an edit of its issue. It keeps a field
that you changed in eng-crew. After you approve a ticket, its text does not
change. The ticket history records that the issue changed.

**Closed or reassigned.** If the issue closes or goes to a different person
before the build starts, autopilot does not start the ticket. The hold stops
when the issue is open and assigned to you again. You can still start the build
yourself.

**Blocked by.** A ticket waits for each issue that blocks its issue. It waits
until that issue is closed as completed. An issue closed as "not planned" still
blocks. This is how work on a different computer becomes visible.

**Builds.** eng-crew runs `git fetch origin` at each sync and before each build.
A build starts from the newest default branch on GitHub, in its own worktree.
Your checkout, your branches and your uncommitted files do not change. Commits
that you did not push are not part of the build.

**Failures.** A GitHub or network failure goes to the log. It does not fail a
build, and it does not stop a different project.

eng-crew stores no GitHub token. With `--account`, it asks `gh` for the token of
that account each time, and uses it for that command only. If you turn the
shared switch off, the import also turns off.

**In progress.** When the build of an imported ticket starts, eng-crew adds the
label `in progress` to its issue. It removes the label when the ticket goes back
to the queue or is rejected. A GitHub failure does not fail or delay the build.
The next sync corrects the label.

### Create and change shared issues

For a shared project with the import on, eng-crew can also write the tasks of a
group to GitHub. GitHub holds the only task list: a drafted task is not a local
ticket. Each person's import then files the issues assigned to them.

```bash
eng-crew issues draft   /path/to/project "Let people export reports"
eng-crew issues show    1                        # the whole list
eng-crew issues show    1 --json > tasks.json    # edit this file, then:
eng-crew issues edit    1 --file tasks.json
eng-crew issues publish 1                        # shows the list and asks
```

- Each task has a title, a short description, a `Done when` checklist, an area,
  a suggested assignee and the tasks that block it. One model call drafts them.
  That call has no tools.
- eng-crew writes nothing to GitHub until you approve the list as it is shown. A
  changed list needs a new approval.
- eng-crew creates the issues, the assignees and the GitHub `blocked by`
  relations. It assigns only a person that GitHub says is assignable.
- If it stops part way, publish the same draft again. It creates only the missing
  issues. Each issue has a hidden comment that identifies its task.

To change an issue:

```bash
eng-crew issues update /path/to/project 12                          # show the issue
eng-crew issues update /path/to/project 12 --assignee bo --blocked-by 9,10
eng-crew issues update /path/to/project 12 --close not_planned --comment "We do not need it."
```

eng-crew shows the change and asks before it writes. It refuses the change if the
issue changed on GitHub after it was shown.

**What an issue never holds.** eng-crew refuses text with a path on your
computer, a cost or an amount of money, a token, the agent prompt of a ticket, or
the name, path or ticket text of a different project of yours. Change the text
and approve it again. These checks look for known shapes, so read the list
before you approve it.

### Ask Claude Code (the user skill)

Install eng-crew's user skill for your own Claude Code sessions:

```bash
eng-crew install-skills
```

It goes to `~/.claude/skills` (or `$CLAUDE_CONFIG_DIR/skills`). Run the command
again after an upgrade. It updates a file that you did not change, and it keeps a
file that you changed. Then ask Claude, for example, "create GitHub issues for
this goal". The skill calls the MCP tools (`draft_issues`, `show_issue_draft`,
`edit_issue_draft`, `publish_issues`, `preview_issue_update`,
`apply_issue_update`) or the CLI. The rules are in eng-crew, not in the skill.
Agents that build tickets get none of these tools. In the Console, a tool that
writes to GitHub offers only **Allow once** and **Deny**.

### Pull requests for finished tickets

eng-crew can open a GitHub pull request for each finished ticket. It is off for
every project until you turn it on. It needs the [GitHub import](#github-issues),
so the project is shared and `gh` is signed in.

> **Rule: a different person merges.** The person whose eng-crew wrote the work
> does not merge it. eng-crew never merges by itself. A different person can
> [check and merge it with eng-crew](#review-and-merge-shared-pull-requests).
> eng-crew cannot stop a merge on the GitHub website.

```bash
eng-crew auto-pr /path/to/project on    # turn it on
eng-crew pr      TICKET_ID              # open or find one ticket's pull request
eng-crew auto-pr /path/to/project off
```

The project page has the same switch. The ticket card shows the pull request
link, and an **Open pull request** button if a done ticket has none.

**When it opens by itself.** The ticket moves to `done`, its build passed the
tests and build, and the independent reviewer approved it. A failed check or a
request for changes opens nothing. If you approve such a ticket yourself, open
the pull request with the button or `eng-crew pr`.

**What it pushes.** eng-crew itself pushes one new branch,
`eng-crew/issue-<n>-<name>-<random>`. The random part comes from the run, so two
computers do not use the same name. It never pushes the default branch and never
uses a force push. It never merges the pull request here. It updates the branch
later only to keep two [lessons](#lessons-for-the-team). An agent session still
cannot run `git push`.

**What the pull request shows.** The ticket name, the summary, the "Done when"
checks, the check result, and `Closes #<issue>`. It does not show the agent
prompt, the costs or local paths. eng-crew rewrites a commit message that holds
more than the ticket name.

**What stops it.** The ticket stays `done`, and a note on it gives the reason:

- The push or the GitHub call failed. Try again with `eng-crew pr`.
- The build holds commits of your local branch that are not on GitHub.
- The change adds a path of your computer to a file.

**Prerequisites.** If the work of a prerequisite ticket is not merged yet, the
pull request says so and links to it. Review and merge that one first.

**Conflicts.** If the branch conflicts with the default branch, the ticket gets a
note. With `ENG_CREW_DISCORD_WEBHOOK_URL` set, one Discord message gives the
link and the conflict.

**After the merge.** The merged-work check moves the ticket to `shipped`. It
reads the `Run <id>` line in the commit messages. If your repository squashes
pull requests, keep the pull request description or the commit messages in the
squash message. With the title only, ship the ticket yourself.

### Lessons for the team

A difficult ticket can leave one short lesson for your team. eng-crew adds it to
the "Lessons learned" section of `CLAUDE.md` in the ticket's own pull request.
Every teammate and every build reads that file. The person who merges the pull
request approves the lesson. This works only with automatic pull requests on.

```bash
eng-crew lesson TICKET_ID "Run the migration test after you add a column."
```

**Which tickets.** A ticket gets a lesson only after a failed build, a repair
pass or a request for changes. A clean ticket gets none and costs nothing. A
usage limit does not count. A fault of one computer (a missing tool, a timeout,
a sign-in) does not count.

**Who writes it.** One cheap model call with no tools drafts it from the recorded
history. The call counts against the ticket's budget. To write the lesson
yourself, use `eng-crew lesson` before the pull request opens. Your line replaces
the draft. An agent cannot use this command.

**What eng-crew refuses.** A lesson is one line of 200 characters maximum. It
must not hold a local path, a cost, a secret, an agent prompt or data of a
different project. It must not hold an HTML comment, a heading or an `@` mention.
eng-crew does not add a lesson that is in the section already. A refusal is a
note on the ticket, and the pull request opens without a lesson.

**The limit is 30 lessons.** At the limit, eng-crew adds none. It says so on the
ticket and in the pull request. Delete old lines to make room. eng-crew does not
delete them.

**Two open pull requests.** Both add a line at the same place, so GitHub shows a
conflict after you merge the first one. eng-crew corrects this: it merges the
default branch into the second branch and keeps both lines. It does this at the
periodic check of the dashboard or the Discord bot, at `eng-crew sync` and at
`eng-crew pr-check`. It pushes without force. A conflict of any other kind stays
for a person.

> Wait for this correction before you merge on the GitHub website. Do not use the
> website's conflict editor for these lines.

### Review and merge shared pull requests

Check a friend's pull request with tests and a review, then approve and merge
it or ask for changes. It works for pull requests that eng-crew opened and for
pull requests that a person made by hand. The project must be shared with the
[GitHub import](#github-issues) on.

```bash
eng-crew pr-list    /path/to/project                 # what waits for your review
eng-crew pr-check   /path/to/project 12              # test and review #12
eng-crew pr-merge   /path/to/project 12              # approve and merge it
eng-crew pr-changes /path/to/project 12 --reason "Add a test for zero."
```

The same actions are MCP tools: `list_pull_requests`, `check_pull_request`,
`merge_pull_request` and `request_pull_request_changes`.

**The list** holds the open pull requests that you did not open, that are not
drafts, and that you did not approve or ask changes on at their present commit.

**The check** combines the exact head commit of the pull request with the newest
default branch in a separate worktree. If an eng-crew pull request conflicts only
because of two [lessons](#lessons-for-the-team), the check first pushes a merge
that keeps both. It runs the tests, build and configured linters in the
worktree. Your checkout does not move. The reviewer then judges the change
against the `Done when` list of the linked issue (`Closes #12`). Without such a
list, it looks only for mistakes and harm, and the result says so. The result
shows what changed, the tests, the verdict and the files that the reviewer did
not see.

> **Warning: a check runs somebody else's code on your computer. This is not
> full isolation.** The code runs as your user. It can read your files, use the
> network and use logins that are on disk or in the system keychain. It can
> change the dependency folders (`.venv`, `node_modules`) that the worktree
> shares with your checkout. Check only pull requests of people that you trust.

eng-crew lowers the risk:

- It runs only a branch of the same repository, by an owner, member or
  collaborator. It does not run a pull request from a fork.
- The test processes get no eng-crew setting or secret, no variable with a
  credential name, and no live eng-crew data directory.

**What stops a merge:**

- You opened the pull request, or you wrote one of its commits.
- The tests failed or did not run.
- The pull request or the default branch changed after the check. Check it
  again.
- A required GitHub check failed, is pending or cannot be read.
- The reviewer asked for changes or gave no verdict. Only this one has an
  override: `--override "your reason"`. eng-crew records the reason and posts it
  with your approval.

Only a person can start a merge. eng-crew refuses its own robots, autopilot and
every agent session. In the Console, a check, a merge and a request for changes
offer only **Allow once** and **Deny**.

eng-crew merges through the GitHub API, bound to the commit that you checked. It
does not force a push and does not push the default branch. Your local default
branch does not change. After the merge, the linked issue closes. The ticket
moves to `shipped` in the eng-crew that built it, at its next merged-work check.

**GitHub's free plan does not stop a merge on the website.** A private
repository on the free plan has no branch protection. A person with write access
can merge there and skip every rule above. These rules apply only to a merge
through eng-crew. Agree with your team to merge only through eng-crew, or use a
plan or a public repository with branch protection that requires one approval.

**Cost.** A check is one reviewer call. eng-crew records its cost, and
`ENG_CREW_PR_CHECK_BUDGET_USD` (default $1.00) limits it. If the change is too
large for the limit, the reviewer sees less of it, and the result names the
files it did not see.

**Ask Claude Code.** One command installs a skill for your own Claude Code
sessions, so you can say "check pull request 12":

```bash
eng-crew install-skills
```

It writes to `~/.claude/skills` (or `CLAUDE_CONFIG_DIR`). It never overwrites a
file that you changed.

### A WIP limit for one project

```bash
eng-crew wip-limit /path/to/project 1         # this project only
eng-crew wip-limit /path/to/project default   # use ENG_CREW_WIP_LIMIT again
```

The dashboard's project page has a **Change limit** control below the bar.

## Discord

The bot is an optional surface for the same ticket queue, so a plan made at a
desk can be worked from a phone.

```bash
pip install -e ".[discord]"             # in the eng-crew folder: the bot's extra dependency
# put DISCORD_BOT_TOKEN=... in your .env, then:
eng-crew discord --check                # will it start? says what is missing
eng-crew discord                        # run it in the foreground
```

| Command | What it does |
|---|---|
| `/projects` | Project aliases — every project eng-crew has registered, plus any in `bot_config.json` |
| `/queue <project>` | That project's ticket queue: id, priority, status, name, summary, whether it has acceptance criteria, spend against budget, and WIP in flight — the same data `eng-crew queue` prints |
| `/backlog <project> [status]` | The whole tracker as an embed: WIP, a tally per status, and the tickets grouped in lifecycle order — optionally one status only |
| `/ticket <id>` | One ticket: name, summary, acceptance criteria, spend, the latest review verdict, its runs and its history. `prompt:true` adds the agent prompt |
| `/build <ticket_id>` | Build a ticket that already exists. A `backlog` ticket is approved to `ready` in your name first; nothing new is filed |
| `/retry <ticket_id> [force] [build]` | Put a `rejected` ticket back in `ready`. It first shows the last failure, the spend and the budget, and moves nothing until you press **Retry**. It refuses when the red phase found the new tests pass without the change, when the ticket failed the same way two times in a row, or when a person rejected it; `force:true` overrides that, and the override is recorded on the ticket. It warns when less than 25% of the budget is left. With `build:true` it is built as well, under the WIP limit; without, it waits for `/build` or autopilot. Same check as `eng-crew retry` |
| `/resume <project>` | Show a Claude usage-limit pause and its reset time. Before the reset it starts nothing; after it, it continues that project's autopilot at once (and switches it on again in your name if the limit switched it off) |
| `/move <ticket_id> <status> [reason]` | [Change a status by hand](#change-a-status-by-hand), in your name. Starts no build |
| `/budget <ticket_id> [amount]` | Show or change a ticket's budget, as `eng-crew budget` does. Starts no build |
| `/resolve <ticket_id>` | Resolve the merge conflicts that refused a ticket's build: an agent merges its prerequisites onto HEAD on a branch of their own and fixes them there. Charged to the ticket's budget, credited to you, and it starts no build — the next `/build` forks from the resolved branch |
| `/triage <ticket_id>` | Diagnose why a failing ticket failed: a category (real bug, flaky test, environment, unclear criteria, budget, merge conflict, unknown), what went wrong and one next step. Free on the default local model; moves nothing and starts no build. Same as the dashboard card's **Diagnose failure** button |
| `/autopilot <project> [on\|off]` | Let that project's queue pull its own next `ready` ticket whenever a WIP slot frees, or show where it stands. Off by default. It approves nothing, merges nothing and ships nothing; a failure, a conflict, a budget stop or the daily spend cap switches it off and posts the cause |
| `/task <project> <task>` | Hand *new* work to the Manager. It decides whether it needs code, an existing command or nothing; only code gets a ticket card, which files a `backlog` ticket and builds nothing |
| `/ideate <project>` | Talk an idea through with the Manager; it ends in a ticket proposal |
| `/status` | Recent and active runs |

Chat is read-only. An @mention or a DM gets an answer, or — for a directive
that names a project — the Manager's decision: the command that does it, where
the behaviour already is, or a ticket card that files a `backlog` ticket. No
message starts a build. A message that starts with a slash command
(`/autopilot project:eng-crew state:on` typed as text) is answered with that
command, filled in from the text, and goes nowhere else. A build starts only
from `/build`, `/retry ... build:true`, or autopilot pulling a ticket a person
moved to `ready`.

`/build` is bound by exactly what the dashboard and the CLI are bound by: a
ticket with no acceptance criteria is refused, a ticket that has spent its
budget is refused with the figure, and a project at its WIP limit leaves the
ticket `ready` in the queue and starts nothing.

`/resolve` is `eng-crew resolve` and the dashboard's **Resolve conflicts**
button, reached from a phone: it replies at once that an agent has started, and
reports back when it is done — the branch the next build forks from, or why it
could not (a conflict it left, or the project's own checks failing on the merged
tree). It is refused, with the reason, on a ticket that has no conflict, does
not exist, is already being resolved, is past building or has spent its budget,
and no part of eng-crew can ask for it: a resolution spends money and rewrites a
merge, so it is a person's call.

`start_services` keeps the bot's output in `<data dir>/logs/discord_bot.log`, so
a bot that dies at startup leaves its reason there and in `services_status()`.

### Getting told when a ticket needs you

The bot is for asking. This is for being told — a push to your phone the moment
a ticket is waiting on you, with no bot running and no browser open.

```bash
# in your .env
ENG_CREW_DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/.../...
ENG_CREW_DISCORD_NOTIFY_USER_ID=123456789012345678
```

**The webhook URL:** in Discord, open the channel you want the messages in →
*Edit Channel* → *Integrations* → *Webhooks* → *New Webhook* → *Copy Webhook
URL*. Treat it like a password — anyone holding it can post to that channel.
eng-crew never logs it, never writes it into a ticket's history and never shows
it on the dashboard.

**Your user id** (optional, but it is what makes a phone actually buzz): Discord
→ *User Settings* → *Advanced* → turn on **Developer Mode**, then right-click
your own name → *Copy User ID*. You are then the only person the message is
allowed to mention: an `@everyone` or `@here` sitting in a ticket's title pings
nobody. Leave it unset and no one is mentioned at all.

You get a message when a ticket **is done**, when the reviewer **asks for
changes** or **could not be reached**, when a **run fails** or the ticket is
**rejected**, when its **budget stops it**, and when a build is **refused
because its prerequisites' branches conflict** — that one names the
prerequisites, says whether they conflict with each other or with HEAD, and
tells you the command that fixes it, `/resolve <ticket_id>`, so the whole round
trip happens on your phone. The outcome of that resolution posts too, either
way. Nothing else posts. Each one
names the ticket, its project, what it has spent against its budget, the
one-line reason — the review verdict, the verification gate's failure line, or
the budget note — and links straight to the ticket on the dashboard (set
`ENG_CREW_DASHBOARD_URL` if you reach the dashboard through a tunnel or proxy).

The push comes from the ticket lifecycle itself, so it does not matter which
surface started the build — the CLI, the dashboard, MCP `run_task`, Discord or a
queue pull all notify the same way. It is best-effort: a webhook that times out
or errors is logged and dropped, never failing or slowing a build. With no
webhook configured, nothing is posted and nothing else changes.

### Reading a failure for you

A failing ticket tells you *that* it failed. Triage is on by default: a cheap
local model tells you what *kind* of failure it was, and what to do about it.
It needs no setup beyond a running model; these are the defaults:

```bash
# in your .env (optional)
ENG_CREW_TRIAGE_PROVIDER=ollama        # the default: free, local, offline
ENG_CREW_TRIAGE_MODEL=llama3.2
# ENG_CREW_TRIAGE_ENABLED=false        # turn automatic triage off
```

When a ticket's run finishes failed, its review comes back **changes requested**
or **could not run**, its **budget stops it**, or a build is **refused for a
prerequisite conflict**, triage reads what is already recorded — the run status,
the verification gate's own line, the end of the run's log, the review verdict,
the ticket's history — and writes one diagnosis into the ticket's history,
credited to `triage`:

```
triage: flaky_test — two tests failed on a timeout waiting for the dev server,
not on anything the change did.
Next step: build the ticket again; if it fails the same way, raise the timeout.
```

The category is always exactly one of `real_bug`, `flaky_test`, `environment`,
`unclear_criteria`, `budget_exhausted`, `merge_conflict`, `unknown`. A budget
stop and a merge conflict are read straight out of the ticket's events, so they
are right even with no model running. With a webhook configured, the category
and the next step ride along on the Discord push, so the diagnosis reaches your
phone with the failure.

Triage is **advisory only**: it never moves a ticket, starts a run, retries a
build or changes a budget — the only thing it writes is that one note. It is
**best-effort**: a model that is unreachable, errors or answers with something
unreadable records nothing, logs why, and never delays or fails the transition
that triggered it. It is **on by default**; set `ENG_CREW_TRIAGE_ENABLED=false`
to turn it off, and with it off nothing is called and nothing is recorded. `eng-crew triage <ticket_id>` runs it on demand either
way — asking for it is asking for it.

## CLI reference

```
eng-crew run      "task description" PATH              Run a task
eng-crew doctor   [PATH]                               Check the setup and show how to correct it
eng-crew show     TICKET_ID [--prompt]                 Show one ticket
eng-crew ticket   TICKET_ID                            Build one ticket
eng-crew move     TICKET_ID STATUS [--reason TEXT]     Change a ticket's status by hand
eng-crew queue    PATH                                 Show the ticket queue and WIP
eng-crew plans    PATH                                 Show run plans for a project
eng-crew backfill-names [--project PATH] [--yes]       Name old tickets; shows the estimated cost first
eng-crew resume   RUN_ID                               Resume an interrupted run
eng-crew status                                         Show recent runs
eng-crew dashboard                                      Open the dashboard
eng-crew triage   TICKET_ID                            Diagnose why a ticket failed (records nothing else)
eng-crew retry    TICKET_ID [--force] [--build]        Put a rejected ticket back in ready, after a check of why it failed
eng-crew autopilot PATH [on|off] [--cap N] [--sweep]   Show or set whether the queue pulls its own next ticket
eng-crew shared PATH [on|off]                          Show or set whether other people work on the repository too
eng-crew github-sync PATH [on|off] [--account NAME]    Show or set the GitHub issue import of a shared project
eng-crew sync     PATH                                 Import your assigned GitHub issues now
eng-crew issues draft PATH "goal"                      Draft shared GitHub issues (writes nothing)
eng-crew issues show|edit|publish DRAFT_ID             Show, change, or approve and create a draft
eng-crew issues update PATH NUMBER [...]               Show a change to an issue, then write it
eng-crew issues apply CHANGE_ID                        Write a change that you were shown
eng-crew install-skills [--dir DIR]                    Install the user skills for Claude Code
eng-crew auto-pr  PATH [on|off]                        Show or set automatic pull requests
eng-crew pr       TICKET_ID                            Open or find a done ticket's pull request
eng-crew lesson   TICKET_ID "TEXT"                     Write the lesson its pull request adds
eng-crew pr-list  PATH                                 List the pull requests that wait for your review
eng-crew pr-check PATH NUMBER                          Test and review one pull request
eng-crew pr-merge PATH NUMBER [--override REASON]      Approve and merge a checked pull request
eng-crew pr-changes PATH NUMBER --reason TEXT          Ask for changes on a pull request
eng-crew wip-limit PATH [N|default]                    Show or set a project's own WIP limit
eng-crew discord  [--check]                             Run the Discord bot, or say why it will not start
```

## Troubleshooting

**Something does not work after the installation**
Run `eng-crew doctor`. It names each problem and its correction.

**`ModuleNotFoundError: No module named 'eng_crew'`**
Activate the virtual environment, then run `pip install -e .` in the `eng-crew`
folder.

**Dashboard not opening**
Check `ENG_CREW_DASHBOARD_PORT` is not in use: `lsof -i :9000` (macOS/Linux) or `netstat -ano | findstr 9000` (Windows).

**API key errors**
Ensure your `.env` is in the directory where you run `eng-crew`, in
`~/.eng-crew/.env`, or at the root of your checkout — or set the key directly in
your shell environment.

**A ticket is stuck at `in_review` saying "review unavailable"**
The independent reviewer could not run — usually no API key for the provider on
the `ticket_reviewer` role. The ticket's history says which one. Set that key,
switch the role to a provider you do have (`ENG_CREW_TICKET_REVIEWER_PROVIDER`),
or turn the step off with `ENG_CREW_TICKET_REVIEW_ENABLED=false`.

**The Discord bot will not come online**
Run `eng-crew discord` and it prints the reason instead of hiding it in a log:
no `DISCORD_BOT_TOKEN`, the optional extra not installed
(`pip install -e ".[discord]"` in the `eng-crew` folder), a token Discord rejects, or the Message
Content intent not enabled for your app in the Discord Developer Portal
(your app -> Bot -> Privileged Gateway Intents). Started as a service, the
bot's output is in `<data dir>/logs/discord_bot.log`.

**The project I planned is not in Discord**
Planning files tickets, it does not start a build. `/queue <project>` shows
them and `/build <ticket_id>` builds one; `/projects` lists the aliases.

**Run stuck waiting for approval**
Visit http://localhost:9000, find the pending run, and click Approve — or rerun with `--no-approval`.

**Resume an interrupted run**
```bash
eng-crew resume <run-id>
```
Run IDs are shown in the dashboard and in terminal output. The dashboard's
**Resume** button and the MCP `resume_run` tool follow the same rules.

A resumed run of a ticket is a build of that ticket. The WIP limit and the
ticket's budget apply, the cost is charged to the ticket, and the ticket goes
through the usual stages, with review and QA. A run that a Claude usage limit
paused continues in its worktree and on its branch, if they still exist. The
paused run then shows as resumed. A run with no ticket can also be resumed.

eng-crew refuses a resume, says why and starts nothing when:

- the ticket is building, in review, in QA, done or shipped;
- a newer run of the ticket replaced the run;
- the WIP limit or the ticket's budget does not permit a build, or another run
  of the project is active;
- the ticket waits on unfinished tickets, or has no acceptance criteria;
- the run is still recorded as running. If its process is gone, cancel the run
  first.

## eng-crew's own MCP server: stdio and HTTP

Claude Code launches eng-crew's tools (`run_task`, `new_project`,
`list_projects`, `list_tickets`, `show_ticket`, `show_roadmap`, `resume_run`,
`start_services`, `services_status`, `stop_services`, `set_autopilot`, and the
[shared issue tools](#create-and-change-shared-issues)) over stdio
with `python -m eng_crew.mcp_server`. The dashboard also serves the same tools
over streamable HTTP at `/mcp`, for a remote Claude connector.

1. Make a token: `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. Put it in `.env` as `ENG_CREW_MCP_TOKEN=<token>`. Do not commit it.
3. Restart the dashboard.
4. Point the connector at `https://<your-host>/mcp` with the header `Authorization: Bearer <token>`.

`/mcp` checks the token itself, so it stays closed if a proxy or Cloudflare
Access in front of it is misconfigured. With no token set, it answers 401 to
every request. The dashboard pages and `/api` routes do not use the token.

**Sign in through Cloudflare Access instead.** A connector that signs in with
Cloudflare Access OAuth does not send the token. To admit it, set all three of
these in `.env` and restart the dashboard:

1. `ENG_CREW_CF_ACCESS_TEAM_DOMAIN` — your team domain, for example `myteam.cloudflareaccess.com`.
2. `ENG_CREW_CF_ACCESS_AUD` — the Access application's Application Audience (AUD) tag.
3. `ENG_CREW_CF_ACCESS_ALLOWED_EMAILS` — a comma-separated list of the emails that may use `/mcp`.

`/mcp` then also admits a request whose `Cf-Access-Jwt-Assertion` header is an
RS256 JWT signed by a key from `https://<team domain>/cdn-cgi/access/certs`,
issued by that team domain, for that audience, not expired, with an `email` in
the list (case-insensitive). A valid token or a valid Access JWT admits the
request; a wrong token does not cancel a valid JWT. With any of the three
empty, `/mcp` ignores the header and fetches no keys. The keys are cached for
10 minutes and fetched again at most once a minute.

---

## Optional MCP integrations

eng-crew works without any other MCP server. yourmemory is one that you can add
to your own Claude Code sessions.

---

### yourmemory — persistent memory across sessions

yourmemory is optional. It is a personal memory for your own Claude Code
sessions: a local, offline-first store. Source:
[github.com/VSJ-superhub/rusty-mempalace](https://github.com/VSJ-superhub/rusty-mempalace).

It is not on crates.io, so build it from the source. You need:

- Rust, from [rustup.rs](https://rustup.rs).
- A C compiler. On Windows, install the Visual Studio C++ Build Tools. On macOS,
  install the Xcode Command Line Tools. On Linux, install `build-essential`,
  `pkg-config` and `libssl-dev`, or the equivalent packages.

Build and install it:

```bash
git clone https://github.com/VSJ-superhub/rusty-mempalace
cd rusty-mempalace
cargo install --locked --path cli
```

This installs `yourmemory` and `yourmemory-mcp` in the Cargo `bin` folder, which
rustup adds to your `PATH`. Open a new terminal, then register the server.

On Windows, in PowerShell:

```powershell
claude mcp add --scope user yourmemory -e YOURMEMORY_PALACE="$HOME\.yourmemory" -- yourmemory-mcp
```

On macOS or Linux:

```bash
claude mcp add --scope user yourmemory -e YOURMEMORY_PALACE="$HOME/.yourmemory" -- yourmemory-mcp
```

`YOURMEMORY_PALACE` is the folder of the database. With it, all your projects use
one database in your home folder, and no project folder gets one. Open a new
Claude Code session to use it.

> **Warning: do not share a memory database.** It holds facts from every project
> of its owner, the private projects too. Do not send it to another person, do
> not commit it and do not put it in a shared folder. Write team decisions in the
> `CLAUDE.md` of the shared repository.

The main tools are `wakeup`, `search`, `store_fact`, `recall` and `persist`.

Builds do not get yourmemory unless you add it to `ENG_CREW_AGENT_MCP_SERVERS`.
Builds of a shared project never get it.

---

### Not needed: decisions and cognitive-stack

Earlier versions recommended two more servers. eng-crew now does their work itself, so do not add them:

- **decisions** (task ranking, next action, agent routing, sprint planning): tickets carry a priority and `depends_on`, the queue picks the next unblocked ticket, autopilot pulls it, and the complexity tier sets the effort. There are no sprints.
- **cognitive-stack** (System 1 / System 2 routing with a lesson loop): the complexity tier routes each ticket, and retros written at `done → shipped` feed later builds through the lessons store.

---

## License

MIT
