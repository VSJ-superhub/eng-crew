"""
eng-crew Discord bot — dispatch tasks to your engineering team from mobile.

Thin, single-agent-first bot:
  /task project:<alias> task:<desc>   Hand a task to the Manager. It decides
                                      whether it needs code, an existing
                                      command, or nothing; only code gets a
                                      ticket card, which files a backlog
                                      ticket and builds nothing.
  /ideate project:<alias>             Ideate with the manager. It writes tickets,
                                      not builds: accepting a proposal files a
                                      backlog ticket with acceptance criteria and
                                      starts nothing. Approving that ticket to
                                      `ready` is what releases it to the queue.
  /endideate                          Leave ideation mode (and remember the session)
  /backlog project:<alias>            The project's ticket tracker — WIP, the
                                      queue, and every ticket by status
  /ticket id:<n>                      One ticket in full: criteria, spend,
                                      review verdict, runs, history
  /roadmap project:<alias>            The same tickets grouped by area, in
                                      dependency order, each one done, ready to
                                      start, in flight, or blocked by what is
                                      unfinished
  /area ticket_id:<id> area:<name>    Put a ticket in an area, or clear it
  /ready tickets:<ids>                Approve backlog tickets to `ready`: by
  /ready project:<alias> area:<name>  ids, every backlog ticket in an area, or
  /ready ticket:<id> chain:true       a ticket with what it waits on and what
                                      waits on it. It lists them in build order
                                      with each budget and the total, names
                                      what it skips and why, warns when
                                      autopilot will start them at once or the
                                      total passes today's cap, and moves
                                      nothing until you click Approve (twice
                                      for more than 8). Credited to you.
  /queue project:<alias>              That project's ticket queue — id, priority,
                                      status, acceptance criteria, spend, WIP
  /build ticket_id:<id>               Build a ticket that already exists. A
                                      backlog ticket is approved to `ready` in
                                      your name first; nothing new is filed.
  /retry ticket_id:<id> [force] [build]
                                      Put a rejected ticket back in `ready`,
                                      after showing why it failed and what it
                                      spent, behind a Retry button. Refused when
                                      the red phase showed no code change is
                                      needed, when it failed the same way twice
                                      in a row, or when a person rejected it —
                                      `force` overrides that, on the record.
                                      With build:true, build it as well.
  /resume project:<alias>             Show a Claude usage-limit pause and its
                                      reset time; past it, continue autopilot.
  /move ticket_id:<id> status:<s>     Move a ticket to backlog, ready,
                                      rejected or shipped (shipping is yours).
  /budget ticket_id:<id> amount:<usd> Show or change a ticket's budget.
  /resolve ticket_id:<id>             Resolve the merge conflicts that refused a
                                      ticket's build: an agent merges its
                                      prerequisites onto HEAD on a branch of
                                      their own and fixes the conflicts there.
                                      Charged to the ticket's budget, credited
                                      to you, and it starts no build — the next
                                      `/build` forks from the resolved branch.
                                      This is what the conflict notification in
                                      your channel tells you to run.
  /triage ticket_id:<id>              Have the triage model read why a failing
                                      ticket failed: a category, what went
                                      wrong and one next step. Free on the
                                      local model; moves nothing, builds nothing.
  /autopilot project:<alias> state:on|off
                                      Let that project's queue pull its own
                                      next ready ticket whenever a WIP slot
                                      frees. Off by default. It approves
                                      nothing, merges nothing and ships
                                      nothing; a failure, a conflict, a budget
                                      stop or the daily spend cap switches it
                                      off and posts the cause.
  /status                             Recent and active runs
  /projects                           Configured project aliases
  /newtopic                           Forget this channel's conversation
  @mention / DM                       Ask anything and it is a conversation.
                                      Name a project alias with a directive
                                      ("resolvemind add a logout button") and the
                                      Manager decides what it needs: an answer,
                                      the command that does it, or a ticket card
                                      to file in the backlog. Chat is read-only:
                                      no message starts a build. A slash command
                                      typed as text is answered with the slash
                                      command to use.

A build starts only from an explicit action: `/build`, `/retry ... build:true`,
or autopilot pulling a ticket a person moved to `ready`.

There is no plan-approval gate: eng-crew's default single-agent tier plans
internally and applies the change on an isolated ai-team/* branch. You review
the diff afterward. (The opt-in multi-agent graph keeps its dashboard HITL gate.)

Run:  python -m eng_crew.discord_bot   (requires DISCORD_BOT_TOKEN in .env)
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import load_env_into_environ

load_env_into_environ()

import discord
from discord import app_commands

# Project aliases are one user's own list, so they live with that user's data,
# never in the package. ENG_CREW_BOT_CONFIG points anywhere else.
def bot_config_path() -> Path:
    from .config import DATA_DIR

    override = os.environ.get("ENG_CREW_BOT_CONFIG")
    return Path(override).expanduser() if override else Path(DATA_DIR) / "bot_config.json"

# ── Per-channel ideation state ──────────────────────────────────────────────────
# When a channel is in ideation mode, @mention/DM messages are routed to the
# grounded manager instead of being dispatched as a task.
_ideate_project: dict[int, dict] = {}   # channel_id -> project cfg
_ideate_history: dict[int, list] = {}   # channel_id -> [{"role","content"}]
_ideate_mode: set[int] = set()          # channel_ids currently in ideation mode

# ── Per-channel discussion memory ───────────────────────────────────────────────
# Anything that is not a build request is a conversation, and conversations need
# continuity — "why?" as a follow-up has to know what it follows.
_chat_history: dict[int, list] = {}     # channel_id -> [{"role","content"}]


# ── Project resolution ──────────────────────────────────────────────────────────
def load_projects() -> dict:
    """Merge bot_config.json aliases with DB-registered projects (aliases win)."""
    projects: dict = {}
    path = bot_config_path()
    if path.exists():
        try:
            projects = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            projects = {}

    known = {v["path"].rstrip("/\\").lower() for v in projects.values() if v.get("path")}
    try:
        from .tracker import list_projects as _list
        for p in _list(active_only=False):
            path = (p.get("project_path") or "").rstrip("/\\")
            if not path or path.lower() in known:
                continue
            key = (p.get("name") or f"project_{p.get('id')}").lower().replace(" ", "_")
            if key in projects:
                key = f"{key}_{p.get('id')}"
            projects[key] = {
                "name": p.get("name") or key,
                "path": path,
                "claude_md": p.get("claude_md_path") or path + "/CLAUDE.md",
            }
            known.add(path.lower())
    except Exception as e:
        # Aliases still work, but a project registered by planning or a run would
        # silently go missing from /projects — say so rather than shrug.
        print(f"[discord_bot] could not read registered projects: {e}", file=sys.stderr)
    return projects


def _unknown_project(key: str, projects: dict) -> str:
    """The one reply every project-taking command gives for a name it has not got."""
    available = ", ".join(f"`{k}`" for k in projects)
    return (
        f"❓ Unknown project `{key}`. Available: "
        + (available or f"none — register one on the dashboard, or add it to {bot_config_path()}")
    )


# ── The ticket queue, from Discord ──────────────────────────────────────────────
# A project is planned into tickets, not into a build (see eng_crew/planning.py),
# so a phone with only /task on it could file new work but never touch the queue
# that planning produced. These two read and pull from that queue, under the same
# lifecycle, WIP limit and budget as the dashboard and the CLI.

_QUEUE_ROWS = 20


def queue_lines(cfg: dict, settings=None) -> list[str]:
    """A project's queue as Discord lines — the data `eng-crew queue` prints."""
    from . import budget as budget_mod
    from . import tickets, tracker

    path = cfg["path"]
    state = tickets.wip(path, settings)
    lines = [
        f"**{cfg.get('name') or path}** — WIP {state['in_flight']}/{state['limit']} "
        f"in flight ({state['slots']} slot(s) free)"
    ]
    rows = tracker.list_project_tickets(path)
    if not rows:
        lines.append("_No tickets for this project yet._")
        return lines

    for ticket in rows[:_QUEUE_ROWS]:
        spend = budget_mod.annotate(ticket, settings)
        money = f"${spend['spent_usd']:.2f}/${spend['budget_usd']:.2f}"
        if spend["budget_exhausted"]:
            money += " ⚠️"
        criteria = "AC ✅" if (ticket.get("acceptance_criteria") or "").strip() else "AC ❌"
        lines.append(
            f"`#{ticket['id']}` p{ticket.get('priority', '')} · "
            f"**{ticket.get('status', '')}** · {str(ticket.get('title', ''))[:60]} · "
            f"{criteria} · {money}{_depends(ticket)}"
        )
    if len(rows) > _QUEUE_ROWS:
        lines.append(f"_…and {len(rows) - _QUEUE_ROWS} more — see the dashboard._")
    lines.append("Build one with `/build <ticket_id>`.")
    return lines


def autopilot_reply(cfg: dict[str, Any], switch: str, actor: str,
                    settings: Any = None) -> str:
    """Show or set a project's autopilot, as one Discord line.

    `/autopilot project:<alias> state:on` is the whole interface: the queue then
    pulls its own next ready ticket whenever a slot frees. It approves nothing —
    a `ready` ticket is still a person's decision — and any failure switches it
    back off with the cause posted here.
    """
    from . import autopilot as autopilot_mod

    path = cfg["path"]
    name = cfg.get("name") or path
    wanted = (switch or "").strip().lower()
    if wanted and wanted not in ("on", "off"):
        return f"❓ `{switch}` is not `on` or `off`."
    if wanted:
        autopilot_mod.set_enabled(path, wanted == "on", actor, settings=settings)

    state = autopilot_mod.state(path, settings)
    if not state["registered"]:
        return (f"❌ eng-crew has no project at `{path}` to switch — plan it, or "
                f"build one ticket on it first.")
    icon = "🟢" if state["enabled"] else "⚪"
    line = (
        f"{icon} Autopilot is **{'on' if state['enabled'] else 'off'}** for "
        f"**{name}** — ${state['spent_usd']:.2f} of today's "
        f"${state['cap_usd']:.2f} cap spent."
    )
    if state["enabled"]:
        line += (" It starts the first unblocked `ready` ticket whenever a WIP "
                 "slot frees. It approves nothing, merges nothing, and switches "
                 "off on any failure.")
    if state.get("paused_until_text"):
        line += (f"\n⏸️ Paused by a Claude usage limit — it continues by itself "
                 f"at {state['paused_until_text']}.")
    return line


def build_reply(ticket_id: int, actor: str, settings=None) -> str:
    """Build an existing ticket and say what happened. Never files a new one."""
    from . import dispatch

    result = dispatch.build_ticket(ticket_id, actor=actor, settings=settings)
    if not result.ok:
        return f"❌ {result.detail}"
    if not result.started:
        return f"⏸️ {result.detail}"
    return (
        f"🚀 Building ticket **#{ticket_id}** — "
        f"{result.wip.get('in_flight', '?')}/{result.wip.get('limit', '?')} in flight. "
        f"Track it on the dashboard; the result lands on an `ai-team/*` branch."
    )


# ── Unblocking a build the branches refused ─────────────────────────────────────
# A build refused because its prerequisites' branches conflict is a dead end from
# a phone: the fix was a terminal or the dashboard. These two are the same
# resolution `eng-crew resolve` runs, split so the command can answer at once
# and report the outcome when the agent is done.
def resolve_start(ticket_id: int, actor: str, settings=None) -> tuple[bool, str]:
    """(will it run, what to say now) for `/resolve <ticket_id>`.

    Every reason it cannot run is known before anything is paid for, so the
    person who typed it hears why instead of watching nothing happen. The
    checks are :func:`eng_crew.resolve.refusal`'s, the same ones the dashboard's
    Resolve conflicts button and `eng-crew resolve` are bound by.
    """
    from . import resolve as resolve_mod

    reason = resolve_mod.refusal(ticket_id, actor=actor, settings=settings)
    if reason:
        return False, f"❌ {reason}"
    return True, (
        f"🔧 Resolving **#{ticket_id}**'s prerequisite conflicts — an agent is "
        f"merging them onto HEAD on a branch of its own. This takes a few "
        f"minutes and starts no build; I'll report back here."
    )


def resolve_outcome(ticket_id: int, actor: str, settings=None) -> str:
    """Run the resolution and say how it went. The slow half of `/resolve`."""
    from . import budget as budget_mod
    from . import resolve as resolve_mod

    try:
        outcome = resolve_mod.resolve(ticket_id, settings, actor=actor)
    except (resolve_mod.ResolveRefused, resolve_mod.ResolveFailed,
            budget_mod.BudgetExhausted) as exc:
        return f"❌ **#{ticket_id}**'s conflicts were not resolved — {exc}"
    except Exception as exc:                                  # pragma: no cover
        return f"❌ **#{ticket_id}**'s conflicts were not resolved — {exc}"
    if not outcome.branch:
        return f"✅ Nothing to resolve on **#{ticket_id}** — {outcome.summary}"
    return (
        f"✅ Resolved **#{ticket_id}**'s conflicts on `{outcome.branch}` "
        f"(${outcome.cost_usd:.2f}) — the next build forks from it. "
        f"Build it with `/build {ticket_id}`."
    )


# ── Diagnosing a failure from a phone ───────────────────────────────────────────
# The same diagnosis the dashboard's Diagnose button and `eng-crew triage` make,
# split like /resolve so the command answers at once and reports when done.
def triage_start(ticket_id: int, settings=None) -> tuple[bool, str]:
    """(will it run, what to say now) for `/triage <ticket_id>`."""
    from . import triage as triage_mod

    reason = triage_mod.refusal(ticket_id, settings)
    if reason:
        return False, f"❌ {reason}"
    return True, (f"🩺 Diagnosing **#{ticket_id}** — reading its run's log, "
                  f"review and history. I'll report back here.")


def triage_outcome(ticket_id: int, settings=None) -> str:
    """Run the diagnosis and say what it found. The slow half of `/triage`."""
    from . import triage as triage_mod
    from .notify import defang  # model text: no @everyone from a diagnosis

    try:
        diagnosis = triage_mod.request(ticket_id, settings)
    except triage_mod.TriageRefused as exc:
        return f"❌ {exc}"
    except Exception as exc:                                  # pragma: no cover
        return f"❌ **#{ticket_id}** was not diagnosed — {exc}"
    if not diagnosis:
        return (f"❌ **#{ticket_id}** was not diagnosed — the triage model gave no "
                f"readable answer or could not be reached. Nothing was recorded.")
    category = diagnosis["category"]
    label = triage_mod.LABELS.get(category, category)
    return (f"🩺 **#{ticket_id}: {label}** (`{category}`)\n"
            f"{defang(diagnosis['summary'])}\n"
            f"**{triage_mod.NEXT_STEP_PREFIX}** "
            f"{defang(diagnosis['next_step'])}")


# ── A slash command typed as text ───────────────────────────────────────────────
# On 2026-12-11 `/autopilot project:eng-crew state:on` was typed into the channel
# instead of picked from the slash menu. It named a project and read as a
# directive, so it became tickets #100874 and #100876, both built and rejected.
# A message that starts with a command's name is that command: say how to run it.
def _command_text(name: str, values: dict[str, str], params: list[Any]) -> str:
    parts = [f"/{name}"]
    for param in params:
        if param.name in values:
            parts.append(f"{param.name}:{values[param.name]}")
        elif param.required:
            parts.append(f"{param.name}:<{param.name}>")
    return " ".join(parts)


def slash_command_reply(text: str) -> str | None:
    """The reply to a message that starts with a bot slash command, else None.

    `/name ...` counts, and so does `name key:value ...` when `key` is one of
    that command's options. The command is filled in from the text: options
    written `key:value` keep their key, and bare words fill the remaining options
    in order. Nothing is run, and nothing is sent to the Manager or to dispatch.
    """
    tokens = str(text or "").split()
    if not tokens:
        return None
    first = tokens[0]
    slashed = first.startswith("/")
    name = first.lstrip("/").lower()
    command = bot.tree.get_command(name) if name else None
    if command is None or not hasattr(command, "parameters"):
        return None
    params = list(command.parameters)
    names = [p.name for p in params]

    def _option(token: str) -> tuple[str, str] | None:
        key, sep, value = token.partition(":")
        return (key.lower(), value) if sep and key.lower() in names else None

    if not slashed and not any(_option(t) for t in tokens[1:]):
        return None

    values: dict[str, str] = {}
    current = None
    for token in tokens[1:]:
        option = _option(token)
        if option:
            current = option[0]
            values[current] = option[1]
            continue
        free = next((n for n in names if n not in values), None)
        if free is not None:
            current = free
            values[free] = token
        elif current is not None:
            values[current] = f"{values[current]} {token}"
    filled = _command_text(command.name, values, params)
    return (
        f"⌨️ That is the `/{command.name}` slash command typed as text, so I did "
        f"not run it, and nothing was filed or built. Type `/` and pick "
        f"**/{command.name}** from Discord's menu:\n`{filled}`"
    )


# ── Explicit ticket actions ─────────────────────────────────────────────────────
# /retry looks before it acts. It shows why the ticket failed and what it has
# spent, refuses what eng_crew.retry refuses (the same check `eng-crew retry`
# runs), and moves nothing until the Retry button is pressed. /resume starts
# nothing before a usage limit's reset time.
def retry_preview(ticket_id: int, force: bool = False, build: bool = False,
                  settings: Any = None) -> tuple[bool, str]:
    """(may the button be offered, what to show) for `/retry <ticket_id>`."""
    from . import retry as retry_mod
    from .notify import defang  # ticket and note text: no @everyone from a card

    found = retry_mod.check(ticket_id, settings)
    if found.error:
        return False, f"❌ {found.error}"

    lines = [
        f"🔁 **Retry #{ticket_id}** — {defang(found.title[:120])}",
        f"**Last failure:** {defang(found.cause[:600])}",
        f"**Spend:** ${found.spent_usd:.2f} of a ${found.budget_usd:.2f} budget "
        f"(${max(0.0, found.remaining_usd):.2f} left)",
    ]
    if found.warning:
        lines.append(f"⚠️ {found.warning}")
    if found.refusals and not force:
        lines.append(f"⛔ **Not retried:** {defang(found.refusal)}.")
        lines.append(f"Run `/retry ticket_id:{ticket_id} force:true` to retry it "
                     f"anyway — the override is recorded on the ticket.")
        return False, "\n".join(lines)
    if found.refusals:
        lines.append(f"⚠️ **Forcing past:** {defang(found.refusal)}. The override "
                     f"is recorded on the ticket.")
    lines.append(
        "Press **Retry** to move it from **rejected** to **ready**"
        + (" and start the build now." if build
           else " — autopilot or `/build` picks it up from there.")
    )
    return True, "\n".join(lines)


def retry_reply(ticket_id: int, actor: str, force: bool = False,
                build: bool = False, settings: Any = None) -> str:
    """Retry the ticket and say what happened. What the Retry button runs.

    The check is :func:`eng_crew.retry.retry`'s. `/retry ... build:true` is one
    of the two commands that start a build from Discord (the other is
    `/build`), and it builds through :func:`build_reply`, as `/build` does.
    Without `build:true` the ticket waits in `ready` for `/build` or autopilot.
    """
    from . import retry as retry_mod

    outcome = retry_mod.retry(ticket_id, actor, force=force, build=False,
                              settings=settings)
    if not outcome.ok:
        return f"❌ {outcome.detail}"
    forced = " (forced — recorded on the ticket)" if outcome.forced else ""
    if build:
        built = build_reply(ticket_id, actor, settings)
        return f"{built}\nRetried #{ticket_id}{forced}." if forced else built
    return (f"📋 **#{ticket_id}** is back in **ready**{forced}. Nothing was built: "
            f"`/build {ticket_id}` builds it, or autopilot pulls it.")


class RetryView(discord.ui.View):
    """The confirm card for `/retry`: nothing moves until Retry is pressed."""

    def __init__(self, ticket_id: int, force: bool = False, build: bool = False,
                 settings: Any = None) -> None:
        super().__init__(timeout=300)
        self._ticket_id = ticket_id
        self._force = force
        self._build = build
        self._settings = settings

    def _close(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        self.stop()

    @discord.ui.button(label="🔁 Retry", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction[Any],
                      button: discord.ui.Button[RetryView]) -> None:
        try:
            await interaction.response.defer()
            self._close()
            actor = str(getattr(interaction.user, "name", None) or interaction.user)
            loop = asyncio.get_running_loop()
            reply = await loop.run_in_executor(
                bot.executor, retry_reply, self._ticket_id, actor,
                self._force, self._build, self._settings,
            )
            await interaction.edit_original_response(content=reply[:2000], view=self)
        except Exception as e:
            try:
                await interaction.edit_original_response(content=f"❌ Error: {e}", view=None)
            except Exception:
                pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction[Any],
                     button: discord.ui.Button[RetryView]) -> None:
        self._close()
        await interaction.response.edit_message(
            content=f"Cancelled — **#{self._ticket_id}** stays rejected.", view=None
        )


def resume_reply(cfg: dict[str, Any], actor: str, settings: Any = None) -> str:
    """Show a usage-limit pause, and continue past it if its time has come."""
    from . import autopilot as autopilot_mod
    from .notify import defang

    name = cfg.get("name") or cfg["path"]
    found = autopilot_mod.resume(cfg["path"], actor, settings=settings)
    if found.state == "none":
        return (f"▶️ No usage-limit pause is recorded — there is nothing to resume "
                f"for **{name}**, and nothing was started.")
    head = (f"⏸️ Paused by a Claude usage limit — it resets at "
            f"**{found.until_text}**.")
    if found.message:
        head += f"\n> {defang(found.message[:300])}"
    if found.state == "waiting":
        return (f"{head}\nThat time has not come yet, so nothing was started. "
                f"Autopilot continues by itself then, or run `/resume` again.")

    lines = [head, f"The reset time has passed — continuing autopilot for **{name}**."]
    if found.switched_on:
        lines.append("Autopilot was off for this project; it is on again in your name.")
    pulled = found.pull
    if pulled and pulled.started:
        lines.append(f"🚀 Building ticket **#{pulled.ticket_id}**.")
    else:
        lines.append(f"Nothing started yet — {pulled.detail if pulled else 'no pull ran'}.")
    return "\n".join(lines)


#: Where a person may move a ticket from Discord. In-flight statuses belong to a
#: build, and `done` to the review; neither is a person's move to make here.
MOVE_STATUSES = ("backlog", "ready", "rejected", "shipped")


def move_reply(ticket_id: int, status: str, actor: str, settings: Any = None) -> str:
    """Move a ticket, credited to the person. Starts no build."""
    from . import tickets, tracker

    wanted = (status or "").strip().lower()
    if wanted not in MOVE_STATUSES:
        return f"❓ `{status}` is not one of: " + ", ".join(f"`{s}`" for s in MOVE_STATUSES)
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        return f"❌ No ticket #{ticket_id}."
    before = ticket.get("status") or tickets.BACKLOG
    try:
        tickets.move(ticket_id, wanted, actor, "moved from Discord", settings=settings)
    except tickets.TransitionRefused as exc:
        return f"❌ {exc}"
    return f"✅ #{ticket_id}: {before.replace('_', ' ')} → **{wanted}**. Nothing was built."


def budget_reply(ticket_id: int, amount: float | None, actor: str,
                 settings: Any = None) -> str:
    """Show or change a ticket's budget, as `eng-crew budget` does. Starts no build."""
    from . import budget as budget_mod

    if amount is not None and amount < 0:
        return "❌ A budget cannot be negative."
    state = (budget_mod.set_budget(ticket_id, amount, actor, settings=settings)
             if amount is not None else budget_mod.status(ticket_id, settings))
    if not state:
        return f"❌ No ticket #{ticket_id}."
    line = (f"💰 #{ticket_id}: ${state['spent_usd']:.2f} spent of "
            f"${state['budget_usd']:.2f} (${state['remaining_usd']:.2f} left).")
    if amount is not None:
        line += " Nothing was built."
    return line


# ── Ideation mode (grounded manager) ────────────────────────────────────────────

def accept_proposal(cfg: dict, proposal: dict) -> str:
    """File a manager proposal as a backlog ticket. Returns what to tell the channel.

    No build starts here — the ticket waits in the backlog until someone approves
    it to `ready`. If the manager left out acceptance criteria the ticket still
    exists, but the message says so, because the lifecycle will refuse to make it
    ready and a silently un-approvable ticket is how work disappears.
    """
    from . import manager

    result = manager.accept(proposal, cfg["path"])
    ticket = result["ticket"]
    lines = [
        f"📋 Filed ticket **#{ticket.get('id', result['ticket_id'])}** in the "
        f"{cfg.get('name') or 'project'} backlog: {ticket.get('title', '')}",
    ]
    if result["needs_acceptance_criteria"]:
        lines.append(f"⚠️ {result['warning']}")
    else:
        lines.append("Approve it (move it to **ready**) and the queue will build it.")
    return "\n".join(lines)


class IdeateBuildView(discord.ui.View):
    """Shown on a manager ticket proposal — file it in the backlog or keep ideating."""
    def __init__(self, cfg: dict, proposal: dict):
        super().__init__(timeout=600)
        self._cfg = cfg
        self._proposal = proposal

    @discord.ui.button(label="📋 Add to backlog", style=discord.ButtonStyle.success)
    async def backlog(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer()
            for item in self.children:
                item.disabled = True
            loop = asyncio.get_running_loop()
            message = await loop.run_in_executor(
                bot.executor, accept_proposal, self._cfg, self._proposal
            )
            await interaction.edit_original_response(content=message, view=self)
            self.stop()
        except Exception as e:
            try:
                await interaction.edit_original_response(content=f"❌ Error: {e}", view=None)
            except Exception:
                pass

    @discord.ui.button(label="✏️ Keep refining", style=discord.ButtonStyle.secondary)
    async def refine(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="Keep going — tell me more.", view=self)
        self.stop()


def _proposal_embed(prop: dict[str, Any]) -> discord.Embed:
    desc = prop.get("description") or prop["title"]
    criteria = prop.get("acceptance_criteria") or []
    if criteria:
        desc += "\n\n**Acceptance criteria**\n" + "\n".join(f"• {c}" for c in criteria)
    else:
        from .manager import MISSING_CRITERIA_WARNING

        desc += f"\n\n⚠️ {MISSING_CRITERIA_WARNING}"
    if prop.get("rationale"):
        desc += f"\n\n*{prop['rationale']}*"
    embed = discord.Embed(
        title=f"📋 Ticket: {prop['title']}"[:256],
        description=desc[:4000],
        color=discord.Color.purple(),
    )
    embed.set_footer(text="Adding it files a backlog ticket. Nothing is built until "
                          "somebody moves it to ready and runs /build, or autopilot pulls it.")
    return embed


async def _post_manager_reply(send: Any, cfg: dict[str, Any], reply: Any) -> None:
    """Post what the Manager said, and a ticket card only when it drafted one.

    ``send`` is ``channel.send`` or ``interaction.followup.send``. The card is
    :class:`IdeateBuildView`: it files a backlog ticket and builds nothing.
    """
    body = reply.reply or "(no response)"
    for chunk in [body[i:i + 1900] for i in range(0, len(body), 1900)]:
        await send(chunk)
    prop = reply.proposal
    if prop and prop.get("title"):
        await send(embed=_proposal_embed(prop), view=IdeateBuildView(cfg, prop))


async def _handle_directive(message: Any, cfg: dict[str, Any], task: str) -> None:
    """A directive goes to the Manager first. Read-only: it can only show a card."""
    from . import dispatch as _orient
    from . import manager

    loop = asyncio.get_running_loop()

    def _call() -> Any:
        return manager.assess(task, cfg["path"], _orient._orientation(cfg["path"]))

    async with message.channel.typing():
        try:
            reply = await loop.run_in_executor(bot.executor, _call)
        except Exception as e:
            await message.reply(f"❌ Manager error: {e}")
            return
    await _post_manager_reply(message.channel.send, cfg, reply)


async def _handle_discuss(message, text: str, project) -> None:
    """Answer a question. Read-only; nothing here can start a build."""
    from . import discuss as discuss_mod

    history = _chat_history.setdefault(message.channel.id, [])
    loop = asyncio.get_running_loop()

    def _call():
        return discuss_mod.discuss(
            text,
            list(history),
            project_path=(project or {}).get("path", ""),
            project_name=(project or {}).get("name", ""),
        )

    async with message.channel.typing():
        try:
            reply = await loop.run_in_executor(bot.executor, _call)
        except Exception as e:
            await message.reply(f"❌ {e}")
            return

    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply.reply})
    # Trim in place so a long-lived channel does not grow without bound.
    _chat_history[message.channel.id] = discuss_mod.trim_history(history)

    body = reply.reply or "(no response)"
    for chunk in [body[i:i + 1900] for i in range(0, len(body), 1900)]:
        await message.channel.send(chunk)


async def _handle_ideate(message: discord.Message, text: str) -> None:
    """Route a message to the grounded manager for the channel's active project."""
    cfg = _ideate_project[message.channel.id]
    history = _ideate_history.setdefault(message.channel.id, [])
    loop = asyncio.get_running_loop()

    def _call():
        from . import manager
        return manager.chat(text, list(history), cfg["path"], cfg.get("name", ""))

    async with message.channel.typing():
        try:
            reply = await loop.run_in_executor(bot.executor, _call)
        except Exception as e:
            await message.reply(f"❌ Manager error: {e}")
            return

    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply.reply})
    await _post_manager_reply(message.channel.send, cfg, reply)


# ── Tracker views (read-only) ───────────────────────────────────────────────────
# The tracker was dashboard-only: from a phone you could file a ticket through
# /ideate and never see where it went. These render the same facts the dashboard
# and `eng-crew queue` show — status, acceptance criteria, spend against budget,
# the review verdict — as text. Nothing here moves a ticket or starts a run.

STATUS_ICONS = {
    "backlog": "📥", "ready": "📋", "in_progress": "🔄", "in_review": "👀",
    "in_qa": "🧪", "done": "✅", "rejected": "❌", "shipped": "🚢",
}


def _status_icon(status: str) -> str:
    return STATUS_ICONS.get(status or "", "•")


def _money(ticket: dict) -> str:
    from . import budget as budget_mod

    spend = budget_mod.annotate(ticket)
    money = f"${spend['spent_usd']:.2f}/${spend['budget_usd']:.2f}"
    return f"{money} ⛔" if spend["budget_exhausted"] else money


def _depends(ticket: dict) -> str:
    """A one-line note of what a ticket waits on, and whether it is blocked."""
    from . import tickets as tickets_mod

    prereqs = tickets_mod.prerequisites(ticket)
    if not prereqs:
        return ""
    unmet = [p for p in prereqs if p.get("status") not in tickets_mod.MET]
    if unmet:
        return f" · ⛔ blocked by {tickets_mod.describe_prerequisites(unmet)}"
    return " · needs " + ", ".join(f"#{p['id']}" for p in prereqs) + " ✅"


def render_backlog(cfg: dict, status: str | None = None, limit: int = 20) -> tuple[str, str]:
    """(title, body) for a project's tracker. Tickets grouped in lifecycle order."""
    from . import tickets as tickets_mod

    name = cfg.get("name") or cfg.get("path") or "project"
    board = tickets_mod.board(cfg["path"], status=status, limit=limit)
    state = board["wip"]

    header = [
        f"**WIP** {state['in_flight']}/{state['limit']} in flight "
        f"({state['slots']} slot(s) free)",
    ]
    tally = " · ".join(
        f"{_status_icon(s)} {s} {n}" for s, n in board["counts"].items() if n
    )
    if tally:
        header.append(tally)

    if not board["tickets"]:
        header.append(
            f"\n*No {status} tickets.*" if status
            else "\n*No tickets yet — `/ideate` to write one.*"
        )
        return f"🗂️ Backlog — {name}", "\n".join(header)

    body = list(header)
    for group, items in board["groups"]:
        body.append(f"\n**{_status_icon(group)} {group}**")
        for ticket in items:
            flag = "" if (ticket.get("acceptance_criteria") or "").strip() else " ⚠️ no criteria"
            money = f"${ticket['spent_usd']:.2f}/${ticket['budget_usd']:.2f}"
            if ticket["budget_exhausted"]:
                money += " ⛔"
            body.append(
                f"`#{ticket['id']}` {str(ticket.get('title') or '')[:70]}"
                f"\n   p{ticket.get('priority', '?')} · {money}{flag}"
                f"{_depends(ticket)}"
            )
    if board["overflow"]:
        body.append(
            f"\n*+{board['overflow']} more — `/backlog` with a status, or the dashboard.*"
        )
    return f"🗂️ Backlog — {name}", "\n".join(body)


ROADMAP_ICONS = {
    "done": "✅", "ready_to_start": "▶️", "in_flight": "🔄", "blocked": "⛔",
}

#: Past this, a Discord embed description is rejected (the hard limit is 4096).
#: `limit` bounds the number of cards; this bounds what long titles can do with
#: them, so the message is always sendable.
ROADMAP_MAX_CHARS = 3900


def _roadmap_state(card: dict) -> str:
    """How a card's state reads on a phone, with what blocks it named."""
    from . import tickets as tickets_mod

    state = card["state"]
    text = (ROADMAP_ICONS.get(state, "•") + " "
            + tickets_mod.ROADMAP_LABELS.get(state, state))
    if state == tickets_mod.ROADMAP_BLOCKED:
        text += " by " + tickets_mod.describe_prerequisites(
            card["unmet_prerequisites"]
        )
    return text


def render_roadmap(cfg: dict, limit: int = 30) -> tuple[str, str]:
    """(title, body) for a project's roadmap — one section per area.

    The same grouping, order and states the dashboard's Roadmap tab draws:
    both read ``tickets.roadmap``, so the two surfaces cannot disagree about
    what is blocked. Bounded like ``/backlog``, because an embed has a size
    whatever the backlog's length.
    """
    from . import tickets as tickets_mod

    name = cfg.get("name") or cfg.get("path") or "project"
    board = tickets_mod.roadmap(cfg["path"], limit=limit)
    title = f"🗺️ Roadmap — {name}"

    tally = " · ".join(
        f"{ROADMAP_ICONS.get(state, '•')} "
        f"{tickets_mod.ROADMAP_LABELS[state]} {board['counts'][state]}"
        for state in tickets_mod.ROADMAP_STATES if board["counts"][state]
    )
    header = [tally] if tally else []

    if not board["cards"]:
        return title, "\n".join(
            header + ["\n*No tickets yet — `/ideate` to write one.*"]
        )

    body = list(header)
    for area, cards in board["groups"]:
        body.append(f"\n**📁 {area}**")
        for card in cards:
            body.append(
                f"`#{card['id']}` {card['title'][:60]}"
                f"\n   {card['status']} · {_roadmap_state(card)}"
            )
    if board["overflow"]:
        body.append(
            f"\n*+{board['overflow']} more ticket(s) — the dashboard's Roadmap "
            f"tab has the rest.*"
        )
    text = "\n".join(body)
    if len(text) > ROADMAP_MAX_CHARS:
        text = (text[:ROADMAP_MAX_CHARS].rsplit("\n", 1)[0]
                + "\n*… truncated — more on the dashboard.*")
    return title, text


def area_reply(ticket_id: int, area: str, actor: str) -> str:
    """Put a ticket in an area from Discord. Returns what to tell the channel."""
    from . import tickets as tickets_mod

    try:
        stored = tickets_mod.set_area(ticket_id, area, actor=actor)
    except tickets_mod.TransitionRefused as exc:
        return f"❌ {exc}"
    return (
        f"📁 `#{ticket_id}` is now in **{stored}**." if stored
        else f"📁 `#{ticket_id}` has no area — it shows under "
             f"**{tickets_mod.UNASSIGNED}** on the roadmap."
    )


# ── Approving tickets to ready ──────────────────────────────────────────────────
# Approval is what lets the queue — and autopilot — spend money on a ticket, so
# /ready never acts on the first word. It works out what it would approve, says
# so with the budgets and anything that should give pause, and waits for a click.

#: Past this many tickets, one click is not enough.
READY_CONFIRM_ABOVE = 8

READY_NOTE = "approved from Discord /ready"


@dataclass
class ReadyPlan:
    """What a `/ready` would approve and why it leaves the rest alone."""
    approve: list[dict[str, Any]] = field(default_factory=list)     # build order, with budget_usd
    skipped: list[tuple[dict[str, Any], str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    total_usd: float = 0.0
    title: str = "Approve to ready"
    error: str = ""

    @property
    def large(self) -> bool:
        return len(self.approve) > READY_CONFIRM_ABOVE


def _ticket_ids(text: str) -> list[int]:
    """The ids in "12, #14 15", in order, once each."""
    ids: list[int] = []
    for raw in re.findall(r"\d+", text or ""):
        if int(raw) > 0 and int(raw) not in ids:
            ids.append(int(raw))
    return ids


def ready_plan(projects: dict[str, Any], *, tickets: str = "", project: str = "",
               area: str = "", ticket: int | None = None, chain: bool = False,
               settings: Any = None) -> ReadyPlan:
    """Work out a `/ready` selection without moving anything.

    Three ways to choose: by ids (``tickets``), every backlog ticket in one
    ``area`` of a ``project``, or one ``ticket`` with ``chain`` — the ticket,
    what it waits on and what waits on it. Each candidate is checked by
    :func:`eng_crew.tickets.approval_skip`; what passes comes back in build
    order with its budget, and the warnings say what approving it will set off.
    """
    from . import autopilot as autopilot_mod
    from . import budget as budget_mod
    from . import tickets as tickets_mod
    from . import tracker

    plan = ReadyPlan()
    rows: list[dict[str, Any]] = []
    missing: list[int] = []

    if tickets.strip():
        ids = _ticket_ids(tickets)
        if not ids:
            plan.error = f"❓ `{tickets}` has no ticket ids in it — e.g. `12, 14`."
            return plan
    elif area.strip():
        if project not in projects:
            plan.error = _unknown_project(project, projects)
            return plan
        wanted = tickets_mod.normalize_area(area).casefold()
        in_project = tracker.list_project_tickets(projects[project]["path"])
        ids = [int(t["id"]) for t in in_project
               if tickets_mod.area_of(t).casefold() == wanted
               and (t.get("status") or tickets_mod.BACKLOG) == tickets_mod.BACKLOG]
        name = projects[project].get("name") or project
        if not ids:
            used = sorted({tickets_mod.area_of(t) for t in in_project})
            plan.error = (f"❓ **{name}** has no backlog tickets in area `{area}`."
                          + (f" Areas in use: {', '.join(used)}." if used else ""))
            return plan
        plan.title = f"Approve area {tickets_mod.area_of({'area': area})} — {name}"
    elif ticket:
        ids = tickets_mod.chain(int(ticket)) if chain else [int(ticket)]
        if not ids:
            plan.error = f"❓ No ticket #{ticket}."
            return plan
        if chain:
            plan.title = f"Approve #{ticket} and its chain"
    else:
        plan.error = ("❓ Say what to approve: `tickets:12,14`, or "
                      "`project:<alias> area:<name>`, or `ticket:<id> chain:true`.")
        return plan

    for ticket_id in ids:
        row = tracker.get_backlog_item(ticket_id)
        if not row:
            missing.append(ticket_id)
            continue
        reason = tickets_mod.approval_skip(row)
        if reason:
            plan.skipped.append((row, reason))
        else:
            rows.append(row)
    for ticket_id in missing:
        plan.skipped.append(({"id": ticket_id, "title": ""}, "no such ticket"))

    plan.approve = [
        {**t, "budget_usd": budget_mod.budget_for(t, settings)}
        for t in tickets_mod._in_build_order(rows)
    ]
    plan.total_usd = sum(t["budget_usd"] for t in plan.approve)

    by_project: dict[str, float] = {}
    for t in plan.approve:
        path = t.get("project_path") or ""
        by_project[path] = by_project.get(path, 0.0) + t["budget_usd"]
    names = {cfg.get("path"): cfg.get("name") for cfg in projects.values()}
    for path, total in by_project.items():
        state = autopilot_mod.state(path, settings)
        name = names.get(path) or state.get("name") or path
        if state["enabled"]:
            plan.warnings.append(
                f"Autopilot is on for **{name}** — these tickets will start at "
                f"once, as WIP slots free."
            )
        left = max(0.0, state["remaining_usd"])
        if total > left:
            plan.warnings.append(
                f"The total budget (${total:.2f}) is more than the ${left:.2f} "
                f"left of today's ${state['cap_usd']:.2f} autopilot cap on "
                f"**{name}** — autopilot stops at the cap."
            )
    return plan


def render_ready_plan(plan: ReadyPlan) -> str:
    """The preview a `/ready` shows above its confirm button."""
    if plan.error:
        return plan.error
    lines: list[str] = []
    if plan.approve:
        lines.append(f"**{len(plan.approve)} ticket(s) to approve**, in build order:")
        for n, t in enumerate(plan.approve, 1):
            lines.append(
                f"{n}. `#{t['id']}` {str(t.get('title') or '')[:60]} · "
                f"${t['budget_usd']:,.2f}"
            )
        lines.append(f"**Total budget: ${plan.total_usd:,.2f}**")
    else:
        lines.append("**Nothing to approve.**")
    if plan.skipped:
        lines.append("\n**Skipped**")
        for t, reason in plan.skipped:
            title = str(t.get("title") or "")[:50]
            lines.append(f"• `#{t['id']}`{' ' + title if title else ''} — {reason}")
    for warning in plan.warnings:
        lines.append(f"\n⚠️ {warning}")
    if plan.large:
        lines.append(f"\n🛑 This approves more than {READY_CONFIRM_ABOVE} tickets — "
                     f"you will be asked to confirm twice.")
    return "\n".join(lines)


def known_areas(project_path: str) -> list[str]:
    """The areas a project's tickets already use, for an offer to reuse one."""
    from . import tracker

    names = {
        (t.get("area") or "").strip()
        for t in tracker.list_project_tickets(project_path)
    }
    return sorted(n for n in names if n)


def ready_apply(plan: ReadyPlan, actor: str, settings: Any = None) -> str:
    """Approve the plan's tickets to `ready`, each move credited to ``actor``."""
    from . import autopilot as autopilot_mod
    from . import tickets as tickets_mod

    approved: list[dict[str, Any]] = []
    refused: list[str] = []
    for t in plan.approve:
        try:
            tickets_mod.move(int(t["id"]), tickets_mod.READY, actor, READY_NOTE,
                             settings=settings)
            approved.append(t)
        except tickets_mod.TransitionRefused as exc:
            refused.append(f"`#{t['id']}` not approved — {exc}")

    lines = []
    if approved:
        lines.append(f"✅ Approved {len(approved)} ticket(s) to **ready**: "
                     + ", ".join(f"`#{t['id']}`" for t in approved))
    else:
        lines.append("Nothing was approved.")
    lines.extend(f"❌ {r}" for r in refused)

    # The warning said autopilot would start them at once, so it does — one
    # pull per free slot, under the same WIP limit, budget and daily cap.
    started: list[int] = []
    for path in dict.fromkeys(t.get("project_path") or "" for t in approved):
        if not path or not autopilot_mod.enabled(path):
            continue
        for _ in range(tickets_mod.wip(path, settings)["slots"]):
            pulled = autopilot_mod.pull(path, settings=settings)
            if not pulled.started:
                break
            started.append(int(pulled.ticket_id or 0))
    if started:
        lines.append("🤖 Autopilot started " + ", ".join(f"`#{i}`" for i in started) + ".")

    homeless = [t for t in approved if not (t.get("area") or "").strip()]
    if homeless:
        areas = known_areas(homeless[0].get("project_path") or "")
        lines.append(
            "📁 " + ", ".join(f"`#{t['id']}`" for t in homeless)
            + " ha" + ("s" if len(homeless) == 1 else "ve") + " no area. Set one "
            f"with `/area ticket_id:{homeless[0]['id']} area:<name>`"
            + (f" — this project uses {', '.join(areas)}." if areas else ".")
        )
    return "\n".join(lines)


class ReadyConfirmation:
    """The click count behind `/ready`'s button: one click, or two for a big batch.

    Kept apart from the Discord view so the rule — nothing moves before the
    last confirmation — can be tested without Discord.
    """

    def __init__(self, plan: ReadyPlan, settings: Any = None):
        self.plan = plan
        self.settings = settings
        self.clicks = 0
        self.done = False

    @property
    def needed(self) -> int:
        return 2 if self.plan.large else 1

    def click(self, actor: str) -> str:
        """Count one confirmation. Applies the plan on the last one."""
        if self.done:
            return "Already done."
        self.clicks += 1
        if self.clicks < self.needed:
            return (f"🛑 **Second check:** this approves **{len(self.plan.approve)} "
                    f"tickets** with a total budget of ${self.plan.total_usd:,.2f}. "
                    f"Click again to approve all {len(self.plan.approve)}.")
        self.done = True
        return ready_apply(self.plan, actor, self.settings)


def render_ticket(ticket_id: int) -> tuple[str, str] | None:
    """(title, body) for one ticket, or None if there is no such ticket."""
    from . import review as review_mod
    from . import tickets as tickets_mod
    from . import tracker

    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        return None

    status = ticket.get("status") or tickets_mod.BACKLOG
    body = [
        f"{_status_icon(status)} **{status}** · p{ticket.get('priority', '?')} · "
        f"{_money(ticket)} · 📁 {tickets_mod.area_of(ticket)}"
    ]

    prereqs = tickets_mod.prerequisites(ticket)
    if prereqs:
        unmet = tickets_mod.unmet_prerequisites(ticket)
        body.append(
            "\n**Depends on**" + ("  ⛔ blocked" if unmet else "  ✅ all finished")
        )
        for prereq in prereqs:
            icon = "⛔" if prereq.get("status") not in tickets_mod.MET else "✅"
            body.append(
                f"  • {icon} `#{prereq['id']}` {str(prereq.get('title') or '')[:60]}"
                f" · {prereq.get('status') or ''}"
            )

    description = str(ticket.get("description") or "").strip()
    if description and description != str(ticket.get("title") or "").strip():
        body.append(f"\n{description[:900]}")

    criteria = str(ticket.get("acceptance_criteria") or "").strip()
    body.append(
        f"\n**Acceptance criteria**\n{criteria[:900]}" if criteria
        else "\n⚠️ **No acceptance criteria** — the lifecycle will refuse to make "
             "this ticket `ready`."
    )

    verdict = review_mod.latest_verdict(ticket_id)
    if verdict:
        icon = {review_mod.APPROVE: "✅", review_mod.CHANGES_REQUESTED: "🔁"}.get(
            verdict["verdict"], "⚠️"
        )
        body.append(f"\n**Review** {icon} {verdict['verdict']} — {(verdict['reasons'] or '')[:300]}")

    runs = tracker.get_ticket_runs(ticket_id)
    if runs:
        body.append("\n**Runs**")
        for run in runs[-3:]:
            branch = run.get("git_branch") or ""
            # Where it forked from, when that was not simply HEAD: a run stacked
            # on a prerequisite's branch built on different code.
            base = run.get("base_branch") or ""
            body.append(
                f"  • #{run['id']} {run.get('status', '?')}"
                + (f" · `{branch}`" if branch else "")
                + (f" · on `{base}`" if base and base != "HEAD" else "")
            )

    history = tickets_mod.events(ticket_id)
    if history:
        body.append("\n**History**")
        for event in history[-5:]:
            move = (
                f"{event.get('from_status')} → {event.get('to_status')}"
                if event.get("from_status") != event.get("to_status") else "note"
            )
            note = (event.get("note") or "").strip()
            body.append(
                f"  • {move} by {event.get('actor', '?')}"
                + (f" — {note[:120]}" if note else "")
            )

    return f"🎫 #{ticket_id} {str(ticket.get('title') or '')[:200]}", "\n".join(body)


# ── Bot ─────────────────────────────────────────────────────────────────────────
class EngCrewBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="eng-crew")

    async def setup_hook(self):
        await self.tree.sync()

    async def on_ready(self):
        # A long-lived process is the right place for autopilot's periodic
        # check: it pulls for every project whose autopilot is on, in case a
        # freed-slot signal was lost. Projects are off by default, so on a
        # machine nobody switched on this does nothing at all.
        try:
            from . import autopilot as autopilot_mod

            autopilot_mod.start_poller()
        except Exception as e:                                # pragma: no cover
            print(f"[discord_bot] autopilot poller not started: {e}", file=sys.stderr)
        print(f"[discord_bot] Logged in as {self.user} (id: {self.user.id})")
        print("[discord_bot] Slash commands synced. Ready.")
        print("[discord_bot] @mention or DM to talk. Chat never builds: use /build.")

    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        is_dm = isinstance(message.channel, discord.DMChannel)
        is_mention = self.user in message.mentions
        if not is_dm and not is_mention:
            return

        content = message.content
        for m in message.mentions:
            content = content.replace(f"<@{m.id}>", "").replace(f"<@!{m.id}>", "")
        content = content.strip()

        # A slash command typed as text is that command. It goes nowhere else —
        # not to the Manager, not to discussion, not to dispatch.
        redirect = slash_command_reply(content)
        if redirect:
            await message.reply(redirect)
            return

        # Ideation mode: route everything to the grounded manager.
        cid = message.channel.id
        if cid in _ideate_mode and cid in _ideate_project:
            if not content:
                await message.reply("Describe an idea, or use `/endideate` to exit.")
                return
            await _handle_ideate(message, content)
            return

        projects = load_projects()
        if not content:
            await message.reply(
                "Ask me anything, or name a project and describe a change, "
                "e.g. `resolvemind add a logout button`, and the Manager writes "
                "it up. Projects: "
                + (", ".join(f"`{k}`" for k in projects) or "none configured")
                + "\nChat builds nothing: `/build` builds a ticket, `/backlog` "
                  "shows a project's tickets."
            )
            return

        # Detect a project alias appearing as a word in the message.
        lowered = content.lower()
        matched = next(
            (k for k in projects if k.lower() in lowered.split()
             or projects[k].get("name", "").lower() in lowered),
            None,
        )
        # A question is a conversation, even when it names a project: "how does
        # resolvemind handle auth?" asks about the code, it does not order a
        # change. Building requires a named project AND a directive.
        from .discuss import is_question

        if is_question(content) or not matched:
            await _handle_discuss(message, content, projects.get(matched) if matched else None)
            return

        # Strip the alias token from the task text.
        task = " ".join(w for w in content.split() if w.lower() != matched.lower()).strip()
        if not task:
            await message.reply(f"What should I do on **{projects[matched]['name']}**?")
            return
        # The Manager decides what the directive needs. It can show a ticket
        # card; nothing on this path can start a build.
        await _handle_directive(message, projects[matched], task)


bot = EngCrewBot()


@bot.tree.command(name="task",
                  description="Ask the Manager to write a task up as a ticket (builds nothing)")
@app_commands.describe(project="Project alias (see /projects)", task="What to build or fix")
async def cmd_task(interaction: discord.Interaction, project: str, task: str):
    """The Manager decides what the task needs, and shows a ticket card only for code."""
    projects = load_projects()
    if project not in projects:
        await interaction.response.send_message(_unknown_project(project, projects), ephemeral=True)
        return
    cfg = projects[project]
    await interaction.response.defer()
    loop = asyncio.get_running_loop()

    def _call() -> Any:
        from . import dispatch as _orient
        from . import manager

        return manager.assess(task, cfg["path"], _orient._orientation(cfg["path"]))

    try:
        reply = await loop.run_in_executor(bot.executor, _call)
    except Exception as e:
        await interaction.followup.send(f"❌ Manager error: {e}")
        return
    await _post_manager_reply(interaction.followup.send, cfg, reply)


@bot.tree.command(name="backlog", description="Show a project's ticket tracker")
@app_commands.describe(
    project="Project alias (see /projects)",
    status="Only tickets in this status (backlog, ready, in_progress, ...)",
)
async def cmd_backlog(interaction: discord.Interaction, project: str, status: str | None = None):
    from . import tickets as tickets_mod

    projects = load_projects()
    if project not in projects:
        await interaction.response.send_message(_unknown_project(project, projects), ephemeral=True)
        return
    if status and status not in tickets_mod.STATUSES:
        await interaction.response.send_message(
            f"❓ Unknown status `{status}`. One of: "
            + ", ".join(f"`{s}`" for s in tickets_mod.STATUSES),
            ephemeral=True,
        )
        return

    await interaction.response.defer()
    loop = asyncio.get_running_loop()
    try:
        title, body = await loop.run_in_executor(
            bot.executor, render_backlog, projects[project], status
        )
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}")
        return
    await interaction.followup.send(embed=discord.Embed(
        title=title[:256], description=body[:4000], color=discord.Color.blurple(),
    ))


@cmd_backlog.autocomplete("status")
async def _backlog_status_autocomplete(interaction: discord.Interaction, current: str):
    from . import tickets as tickets_mod

    return [
        app_commands.Choice(name=s, value=s)
        for s in tickets_mod.STATUSES if current.lower() in s
    ][:25]


@bot.tree.command(name="ticket", description="Show one ticket in full")
@app_commands.describe(id="Ticket ID (see /backlog)")
async def cmd_ticket(interaction: discord.Interaction, id: int):
    await interaction.response.defer()
    loop = asyncio.get_running_loop()
    try:
        view = await loop.run_in_executor(bot.executor, render_ticket, id)
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}")
        return
    if not view:
        await interaction.followup.send(f"❓ No ticket #{id}.")
        return
    title, body = view
    await interaction.followup.send(embed=discord.Embed(
        title=title[:256], description=body[:4000], color=discord.Color.blurple(),
    ))
@bot.tree.command(name="roadmap", description="Show a project's roadmap, grouped by area")
@app_commands.describe(project="Project alias (see /projects)")
async def cmd_roadmap(interaction: discord.Interaction, project: str):
    projects = load_projects()
    if project not in projects:
        await interaction.response.send_message(_unknown_project(project, projects), ephemeral=True)
        return

    await interaction.response.defer()
    loop = asyncio.get_running_loop()
    try:
        title, body = await loop.run_in_executor(
            bot.executor, render_roadmap, projects[project]
        )
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}")
        return
    await interaction.followup.send(embed=discord.Embed(
        title=title[:256], description=body[:4000], color=discord.Color.blurple(),
    ))


@bot.tree.command(name="area", description="Put a ticket in an area (its roadmap column)")
@app_commands.describe(
    ticket_id="Ticket ID (see /backlog)",
    area="Short area name, e.g. Engine. Leave empty to clear it.",
)
async def cmd_area(interaction: discord.Interaction, ticket_id: int, area: str = ""):
    await interaction.response.defer()
    loop = asyncio.get_running_loop()
    actor = str(getattr(interaction.user, "name", None) or interaction.user)
    try:
        message = await loop.run_in_executor(
            bot.executor, area_reply, ticket_id, area, actor
        )
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}")
        return
    await interaction.followup.send(message[:2000])


def _area_choices(current: str) -> list[app_commands.Choice[str]]:
    """The areas a configured project already uses — reusing one is the point."""
    from . import tracker

    names: list[str] = []
    try:
        for cfg in load_projects().values():
            for ticket in tracker.list_project_tickets(cfg.get("path") or ""):
                name = (ticket.get("area") or "").strip()
                if name and name not in names and current.lower() in name.lower():
                    names.append(name)
    except Exception:
        return []
    return [app_commands.Choice(name=n, value=n) for n in sorted(names)][:25]


@cmd_area.autocomplete("area")
async def _area_autocomplete(
        interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return _area_choices(current)


def _actor(interaction: discord.Interaction) -> str:
    return str(getattr(interaction.user, "name", None) or interaction.user)


class ReadyView(discord.ui.View):
    """Approve / Cancel under a `/ready` preview. Only the person who asked may click."""

    def __init__(self, plan: ReadyPlan, owner_id: int):
        super().__init__(timeout=600)
        self._confirmation = ReadyConfirmation(plan)
        self._owner_id = owner_id
        self.approve.label = f"Approve {len(plan.approve)}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._owner_id:
            return True
        await interaction.response.send_message(
            "Only the person who ran this `/ready` can confirm it.", ephemeral=True
        )
        return False

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction,
                      button: discord.ui.Button[ReadyView]) -> None:
        plan = self._confirmation.plan
        if self._confirmation.clicks + 1 < self._confirmation.needed:
            message = self._confirmation.click(_actor(interaction))
            button.label = f"Yes, approve all {len(plan.approve)}"
            button.style = discord.ButtonStyle.danger
            # The preview embed stays: the second check is about what it lists.
            await interaction.response.edit_message(content=message, view=self)
            return
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await interaction.response.edit_message(content="⏳ Approving…", view=self)
        self.stop()
        loop = asyncio.get_running_loop()
        try:
            reply = await loop.run_in_executor(
                bot.executor, self._confirmation.click, _actor(interaction)
            )
        except Exception as e:
            reply = f"❌ Error: {e}"
        await interaction.edit_original_response(content="Confirmed.", view=None)
        await interaction.followup.send(reply[:2000])

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction,
                     button: discord.ui.Button[ReadyView]) -> None:
        self.stop()
        await interaction.response.edit_message(
            content="Cancelled — nothing was approved.", embed=None, view=None
        )


@bot.tree.command(name="ready",
                  description="Approve backlog tickets to ready — by ids, by area, or as a chain")
@app_commands.describe(
    tickets="Ticket ids, e.g. 12, 14",
    project="Project alias, with area (see /projects)",
    area="Approve every backlog ticket in this area of the project",
    ticket="One ticket id — with chain, also what it waits on and what waits on it",
    chain="With ticket: approve its whole dependency chain",
)
async def cmd_ready(interaction: discord.Interaction, tickets: str = "",
                    project: str = "", area: str = "", ticket: int | None = None,
                    chain: bool = False) -> None:
    """Show what would be approved, then approve it on a confirm click."""
    await interaction.response.defer()
    loop = asyncio.get_running_loop()
    try:
        plan = await loop.run_in_executor(
            bot.executor, lambda: ready_plan(
                load_projects(), tickets=tickets, project=project, area=area,
                ticket=ticket, chain=chain,
            )
        )
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}")
        return
    body = render_ready_plan(plan)
    embed = discord.Embed(
        title=f"📋 {plan.title}"[:256], description=body[:4000],
        color=discord.Color.orange() if plan.warnings or plan.large
        else discord.Color.blurple(),
    )
    if plan.error or not plan.approve:
        await interaction.followup.send(embed=embed)
        return
    embed.set_footer(text="Nothing moves until you click Approve. "
                          "Approved tickets join the build queue.")
    await interaction.followup.send(
        embed=embed, view=ReadyView(plan, interaction.user.id)
    )


@cmd_ready.autocomplete("area")
async def _ready_area_autocomplete(
        interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return _area_choices(current)


@bot.tree.command(name="queue", description="Show a project's ticket queue")
@app_commands.describe(project="Project alias (see /projects)")
async def cmd_queue(interaction: discord.Interaction, project: str):
    projects = load_projects()
    if project not in projects:
        await interaction.response.send_message(_unknown_project(project, projects), ephemeral=True)
        return
    loop = asyncio.get_running_loop()
    await interaction.response.defer()
    try:
        lines = await loop.run_in_executor(bot.executor, queue_lines, projects[project])
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    body = "\n".join(lines)
    await interaction.followup.send(body[:2000])
    for chunk in [body[i:i + 1900] for i in range(2000, len(body), 1900)]:
        await interaction.followup.send(chunk)


@bot.tree.command(name="build", description="Build a ticket that is already in the queue")
@app_commands.describe(ticket_id="Ticket ID (see /queue)")
async def cmd_build(interaction: discord.Interaction, ticket_id: int):
    loop = asyncio.get_running_loop()
    await interaction.response.defer()
    actor = str(getattr(interaction.user, "name", None) or interaction.user)
    try:
        message = await loop.run_in_executor(bot.executor, build_reply, ticket_id, actor)
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(message[:2000])


@bot.tree.command(name="retry",
                  description="Put a rejected ticket back in ready, after a check")
@app_commands.describe(
    ticket_id="Ticket ID — a rejected one",
    force="Retry even if the check refuses it. The override is recorded.",
    build="Build it now as well (default: no, it waits in ready)",
)
async def cmd_retry(interaction: discord.Interaction, ticket_id: int,
                    force: bool = False, build: bool = False) -> None:
    """Show why the ticket failed and its spend, then retry it on a button press.

    The check is :func:`eng_crew.retry.check`, the one `eng-crew retry` runs:
    it refuses a ticket whose red phase showed no code change is needed, one
    that failed the same way twice in a row, and one a person rejected — unless
    ``force`` is set. Nothing moves until the card's Retry button is pressed.
    """
    loop = asyncio.get_running_loop()
    await interaction.response.defer()
    try:
        can_confirm, text = await loop.run_in_executor(
            bot.executor, retry_preview, ticket_id, bool(force), bool(build)
        )
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    if not can_confirm:
        await interaction.followup.send(text[:2000])
        return
    await interaction.followup.send(
        text[:2000], view=RetryView(ticket_id, bool(force), bool(build)))


@bot.tree.command(name="resume",
                  description="Continue a project's autopilot after a Claude usage limit")
@app_commands.describe(project="Project alias (see /projects)")
async def cmd_resume(interaction: discord.Interaction, project: str) -> None:
    """Show the usage-limit pause; past its reset time, continue autopilot now."""
    projects = load_projects()
    if project not in projects:
        await interaction.response.send_message(
            _unknown_project(project, projects), ephemeral=True
        )
        return
    await interaction.response.defer()
    loop = asyncio.get_running_loop()
    actor = str(getattr(interaction.user, "name", None) or interaction.user)
    try:
        message = await loop.run_in_executor(
            bot.executor, resume_reply, projects[project], actor
        )
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(message[:2000])


@bot.tree.command(name="move", description="Move a ticket to backlog, ready, rejected or shipped")
@app_commands.describe(ticket_id="Ticket ID (see /backlog)", status="Where it goes")
@app_commands.choices(status=[app_commands.Choice(name=s, value=s) for s in MOVE_STATUSES])
async def cmd_move(interaction: discord.Interaction, ticket_id: int, status: str) -> None:
    loop = asyncio.get_running_loop()
    await interaction.response.defer()
    actor = str(getattr(interaction.user, "name", None) or interaction.user)
    try:
        message = await loop.run_in_executor(bot.executor, move_reply, ticket_id, status, actor)
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(message[:2000])


@bot.tree.command(name="budget", description="Show or change a ticket's budget")
@app_commands.describe(ticket_id="Ticket ID (see /backlog)",
                       amount="New budget in USD. Leave empty to see the spend.")
async def cmd_budget(interaction: discord.Interaction, ticket_id: int,
                     amount: float | None = None) -> None:
    loop = asyncio.get_running_loop()
    await interaction.response.defer()
    actor = str(getattr(interaction.user, "name", None) or interaction.user)
    try:
        message = await loop.run_in_executor(bot.executor, budget_reply, ticket_id, amount, actor)
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(message[:2000])


@bot.tree.command(name="autopilot",
                  description="Let a project's queue pull its own next ready ticket")
@app_commands.describe(
    project="Project alias (see /projects)",
    state="on or off. Leave empty to see where it stands.",
)
@app_commands.choices(state=[
    app_commands.Choice(name="on", value="on"),
    app_commands.Choice(name="off", value="off"),
])
async def cmd_autopilot(interaction: discord.Interaction, project: str,
                        state: str | None = None) -> None:
    """Switch a project's autopilot, or show it.

    On, eng-crew starts the first unblocked `ready` ticket whenever a WIP slot
    frees, and on a periodic check. It approves nothing, merges nothing, pushes
    nothing and ships nothing; a failure, a rejection, a conflict, a budget stop
    or the daily spend cap switches it off and says so here.
    """
    projects = load_projects()
    if project not in projects:
        await interaction.response.send_message(
            _unknown_project(project, projects), ephemeral=True
        )
        return
    await interaction.response.defer()
    loop = asyncio.get_running_loop()
    actor = str(getattr(interaction.user, "name", None) or interaction.user)
    try:
        message = await loop.run_in_executor(
            bot.executor, autopilot_reply, projects[project], state or "", actor
        )
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(message[:2000])


@bot.tree.command(name="resolve",
                  description="Resolve the merge conflicts that refused a ticket's build")
@app_commands.describe(ticket_id="Ticket ID — the one the conflict notification named")
async def cmd_resolve(interaction: discord.Interaction, ticket_id: int):
    """Have an agent merge a ticket's prerequisites onto HEAD and fix the conflicts.

    The same resolution `eng-crew resolve` and the dashboard's Resolve conflicts
    button run, charged to the ticket's budget and credited to whoever asked. It
    starts no build. The reply is immediate; the outcome follows it.
    """
    loop = asyncio.get_running_loop()
    await interaction.response.defer()
    actor = str(getattr(interaction.user, "name", None) or interaction.user)
    try:
        started, message = await loop.run_in_executor(
            bot.executor, resolve_start, ticket_id, actor
        )
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(message[:2000])
    if not started:
        return
    try:
        outcome = await loop.run_in_executor(
            bot.executor, resolve_outcome, ticket_id, actor
        )
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(outcome[:2000])


@bot.tree.command(name="triage",
                  description="Diagnose why a failing ticket failed")
@app_commands.describe(ticket_id="Ticket ID — one that failed, was rejected, or is stuck in review")
async def cmd_triage(interaction: discord.Interaction, ticket_id: int):
    """Have the triage model read a failing ticket and say what kind of failure it is.

    The same diagnosis the dashboard's Diagnose button runs. Advisory only: it
    moves no ticket and starts no build. The reply is immediate; the
    diagnosis follows it.
    """
    loop = asyncio.get_running_loop()
    await interaction.response.defer()
    try:
        started, message = await loop.run_in_executor(
            bot.executor, triage_start, ticket_id
        )
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(message[:2000])
    if not started:
        return
    try:
        outcome = await loop.run_in_executor(bot.executor, triage_outcome, ticket_id)
    except Exception as e:
        await interaction.followup.send(f"❌ {e}")
        return
    await interaction.followup.send(outcome[:2000])


@bot.tree.command(name="status", description="Show recent and active eng-crew runs")
async def cmd_status(interaction: discord.Interaction):
    from . import tracker
    try:
        active = tracker.get_active_runs()
        recent = tracker.get_recent_runs(limit=8)
    except Exception as e:
        await interaction.response.send_message(f"❌ Error: {e}", ephemeral=True)
        return

    lines = []
    if active:
        lines.append("**Active:**")
        for r in active:
            lines.append(f"  🔄 #{r['id']} · {(r.get('task_text') or '')[:60]}")
    if recent:
        lines.append("\n**Recent:**")
        for r in recent:
            icon = {
                "completed": "✅", "unverified": "⚠️", "failed": "❌",
                "usage_limit": "⏸️",
            }.get(r.get("status"), "•")
            lines.append(f"  {icon} #{r['id']} · {(r.get('task_text') or '')[:60]}")
    await interaction.response.send_message("\n".join(lines) or "No runs yet.")


@bot.tree.command(name="projects", description="List configured project aliases")
async def cmd_projects(interaction: discord.Interaction):
    projects = load_projects()
    if not projects:
        await interaction.response.send_message(
            "No projects configured. Register one on the dashboard, or add aliases to "
            f"`{bot_config_path()}`.", ephemeral=True
        )
        return
    lines = [f"`{k}` — {v.get('name', k)}\n    `{v['path']}`" for k, v in projects.items()]
    await interaction.response.send_message("**Projects:**\n" + "\n".join(lines))


@bot.tree.command(name="ideate", description="Start an ideation session with the AI manager on a project")
@app_commands.describe(project="Project alias (see /projects)")
async def cmd_ideate(interaction: discord.Interaction, project: str):
    projects = load_projects()
    if project not in projects:
        await interaction.response.send_message(_unknown_project(project, projects), ephemeral=True)
        return
    cfg = projects[project]
    cid = interaction.channel_id
    _ideate_project[cid] = cfg
    _ideate_history[cid] = []
    _ideate_mode.add(cid)
    await interaction.response.send_message(
        f"💡 **Ideation mode on {cfg.get('name', project)}.** Talk through an idea — I'll ground it "
        f"in the real code, ask a question or two, and write it up as a ticket for the backlog. "
        f"Approving that ticket (moving it to **ready**) is what starts a build.\n"
        f"`/task` still works for direct dispatch · `/endideate` to exit."
    )


@bot.tree.command(name="newtopic", description="Forget this channel's conversation and start fresh")
async def cmd_newtopic(interaction: discord.Interaction):
    had = len(_chat_history.pop(interaction.channel_id, []))
    if had:
        await interaction.response.send_message(f"Forgot {had // 2} exchange(s). Fresh start.")
    else:
        await interaction.response.send_message("Nothing to forget — this channel has no conversation yet.")


@bot.tree.command(name="endideate", description="Exit ideation mode in this channel")
async def cmd_endideate(interaction: discord.Interaction):
    cid = interaction.channel_id
    _ideate_mode.discard(cid)
    history = _ideate_history.pop(cid, None)
    cfg = _ideate_project.pop(cid, None)
    # Distill this session into the project's persistent vision memory (background).
    if history and cfg:
        loop = asyncio.get_running_loop()

        def _remember():
            from . import manager
            manager.remember(cfg["path"], history, cfg.get("name", ""))

        loop.run_in_executor(bot.executor, _remember)
        await interaction.response.send_message(
            "Exited ideation mode — I'll remember what we discussed. Back to chat."
        )
    else:
        await interaction.response.send_message("Exited ideation mode. Back to chat.")


def main() -> None:
    from . import discord_service

    problems = discord_service.preflight()
    if problems:
        raise SystemExit("Cannot start the Discord bot:\n  - " + "\n  - ".join(problems))
    token = os.environ["DISCORD_BOT_TOKEN"].strip()
    # Two failures account for nearly every "the bot won't come online": a token
    # that no longer matches the app, and an intent the app was never granted.
    try:
        bot.run(token)
    except discord.LoginFailure:
        raise SystemExit(discord_service.BAD_TOKEN) from None
    except discord.PrivilegedIntentsRequired:
        raise SystemExit(discord_service.INTENTS_REFUSED) from None


if __name__ == "__main__":
    main()
