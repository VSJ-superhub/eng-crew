from __future__ import annotations

import getpass
import json
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table


def _stop_for_settings(problem: ValueError) -> SystemExit:
    """The exit for settings that cannot be used: one line for each, no traceback."""
    return SystemExit("\n".join(f"FAIL  settings: {line}" for line in str(problem).splitlines()))


# The settings are read at import, so a wrong value in .env stops every command
# here, before one can start.
try:
    from eng_crew import config
except ValueError as exc:
    raise _stop_for_settings(exc) from None


def load_settings(env_file: Path | None = None) -> config.Settings:
    try:
        return config.load_settings(env_file)
    except config.InvalidSettings as exc:
        raise _stop_for_settings(exc) from None


app = typer.Typer(
    name="eng-crew",
    help="Autonomous AI engineering team — decomposes, codes, reviews, and executes software tasks.",
    no_args_is_help=True,
)
console = Console()


@app.callback()
def _any_character_prints() -> None:
    # A path or a pull request holds any character, and a Windows pipe may take
    # only cp1252: a command must not stop because it cannot show one. (Not a
    # docstring: typer would show it as the help of `eng-crew`.)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")


@app.command()
def run(
    task: str = typer.Argument(..., help="Natural language description of the task to execute."),
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
    no_approval: bool = typer.Option(False, "--no-approval", help="Skip human-in-the-loop approval step."),
    budget: Optional[float] = typer.Option(None, "--budget", help="Override budget in USD."),
    log_path: Optional[Path] = typer.Option(
        None, "--log-path",
        help="Where this run's output is being captured; recorded on the run so "
             "the dashboard can serve it.",
    ),
    base: Optional[str] = typer.Option(
        None, "--base",
        help="Branch (or tag/SHA) to base this run's branch on, instead of the "
             "project checkout's current HEAD. Use it to stack a run on top of "
             "an earlier run's branch.",
    ),
) -> None:
    """Run a task on a project using the full multi-agent pipeline."""
    cfg = load_settings(env_file)
    if budget is not None:
        cfg = cfg.model_copy(update={"budget_usd": budget})
    if no_approval:
        cfg = cfg.model_copy(update={"require_approval": False})

    console.print(Panel(f"[bold green]Task:[/] {task}\n[bold blue]Project:[/] {project_path}", title="eng-crew run"))

    if base:
        from eng_crew import git_skill

        if not git_skill.branch_exists(project_path, base):
            console.print(f"[red]No such branch in {project_path}: {base}[/red]")
            raise typer.Exit(1)
        console.print(f"[bold blue]Base:[/] {base}")

    if cfg.require_approval:
        dashboard_url = f"http://{cfg.dashboard_host}:{cfg.dashboard_port}"
        console.print(f"\n[bold yellow]ℹ️  This run requires approval.[/]")
        console.print(f"[dim]Start the dashboard in another terminal:[/]")
        console.print(f"  [cyan]eng-crew dashboard[/] (or [cyan]eng-crew dashboard --port {cfg.dashboard_port}[/])")
        console.print(f"[dim]Then visit:[/] [bold cyan]{dashboard_url}[/]\n")

    try:
        from eng_crew.pipeline import run_pipeline  # type: ignore[import]

        run_pipeline(
            task=task,
            project_path=project_path,
            settings=cfg,
            log_path=str(log_path) if log_path else None,
            base_branch=base,
        )
    except ImportError:
        console.print("[red]Pipeline modules not yet installed. Run `pip install eng-crew[full]`.[/red]")
        raise typer.Exit(1)


@app.command()
def doctor(
    project_path: Path | None = typer.Argument(
        None, help="A project to check too. Without it, each shared project is checked.",
        resolve_path=True,
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Find setup problems and show how to correct each one.

    Changes no file, makes no paid model call and shows no secret value. Exits
    with code 1 if a necessary item is missing.
    """
    from eng_crew import doctor as setup

    checks = setup.check(load_settings(env_file), project_path, env_file)
    colours = {setup.PASS: "green", setup.WARN: "yellow", setup.FAIL: "red"}
    for check in checks:
        rest = check.line().removeprefix(check.status)
        console.print(f"[{colours[check.status]}]{check.status}[/]{escape(rest)}",
                      highlight=False, soft_wrap=True)

    failed = sum(check.status == setup.FAIL for check in checks)
    warnings = sum(check.status == setup.WARN for check in checks)
    console.print(f"\nFailed: {failed}. Warnings: {warnings}.", highlight=False)
    if failed:
        raise typer.Exit(1)


@app.command()
def dashboard(
    host: str = typer.Option("127.0.0.1", "--host", help="Host to bind the dashboard server."),
    port: int = typer.Option(0, "--port", "-p", help="Port for the dashboard (0 = use config value)."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Start the eng-crew dashboard web server."""
    cfg = load_settings(env_file)
    effective_port = port if port != 0 else cfg.dashboard_port
    effective_host = host if host != "127.0.0.1" else cfg.dashboard_host

    console.print(f"[bold]Starting dashboard at http://{effective_host}:{effective_port}[/]")

    try:
        import uvicorn  # type: ignore[import]
        from eng_crew.dashboard import create_app  # type: ignore[import]

        uvicorn.run(create_app(cfg), host=effective_host, port=effective_port)
    except ImportError as exc:
        console.print(f"[red]Dashboard dependencies missing: {exc}[/red]")
        raise typer.Exit(1)


@app.command()
def discord(
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
    check: bool = typer.Option(
        False, "--check", help="Only report whether the bot could start, then exit."
    ),
) -> None:
    """Run the Discord bot in the foreground, or check why it will not start.

    Started as a background service the bot's output goes to a log; run it here
    and whatever stops it — a missing extra, a rejected token, an intent the
    Discord app was never granted — is printed straight at you.
    """
    from eng_crew.config import load_env_into_environ
    from eng_crew import discord_service

    load_env_into_environ(env_file)
    problems = discord_service.preflight()
    if problems:
        for problem in problems:
            console.print(f"[red]x[/red] {problem}")
        tail = discord_service.log_tail()
        if tail:
            console.print(Panel(tail, title=f"last output — {discord_service.log_path()}"))
        raise typer.Exit(1)
    if check:
        console.print("[green]ok[/green] token set and discord.py installed — "
                      "run `eng-crew discord` to start the bot.")
        return

    from eng_crew.discord_bot import main as run_bot

    console.print("[bold]Starting the eng-crew Discord bot[/] (Ctrl-C to stop)")
    run_bot()


@app.command()
def project(
    project_path: Optional[Path] = typer.Argument(None, help="Project path to inspect or register."),
    list_all: bool = typer.Option(False, "--list", "-l", help="List all registered projects."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Manage projects — register, inspect, or list tracked projects."""
    cfg = load_settings(env_file)

    if list_all or project_path is None:
        _list_projects(cfg)
        return

    resolved = project_path.resolve()
    if not resolved.exists():
        console.print(f"[red]Path does not exist: {resolved}[/red]")
        raise typer.Exit(1)

    table = Table(title=f"Project: {resolved.name}", show_header=False)
    table.add_column("Key", style="bold cyan")
    table.add_column("Value")
    table.add_row("Path", str(resolved))
    table.add_row("Data dir", str(cfg.data_dir))
    table.add_row("Provider", cfg.default_provider)
    table.add_row("Branch prefix", cfg.branch_prefix)
    console.print(table)


@app.command()
def plans(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    list_plans: bool = typer.Option(False, "--list", "-l", help="List existing run plans."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """List the architect plans produced by this project's runs."""
    cfg = load_settings(env_file)

    try:
        from eng_crew.sprint import get_sprint_plans  # type: ignore[import]

        plans = get_sprint_plans(project_path=project_path, settings=cfg)
    except ImportError:
        console.print("[yellow]Plan module not available — run `pip install eng-crew[full]`.[/yellow]")
        raise typer.Exit(1)

    if not plans:
        console.print("[dim]No run plans found for this project.[/dim]")
        return

    table = Table(title=f"Run plans: {project_path.name}")
    table.add_column("ID", style="bold cyan")
    table.add_column("Title")
    table.add_column("Status")
    for plan in plans:
        table.add_row(str(plan.get("id", "")), str(plan.get("title", "")), str(plan.get("status", "")))
    console.print(table)


def _say_ticket(ticket_id: int) -> None:
    """Head a command's output with which ticket it is, in a person's words."""
    from eng_crew import tracker

    found = tracker.get_backlog_item(ticket_id)
    if found:
        console.print(f"ticket {ticket_id}: {_name_and_summary(found)}")


def _name_and_summary(ticket: dict[str, Any]) -> str:
    """A ticket's name, with its summary under it, safe to print as rich markup."""
    from eng_crew import tickets

    text = escape(tickets.display_name(ticket)[:60])
    summary = tickets.display_summary(ticket)
    if summary:
        text += f"\n[dim]{escape(summary)}[/dim]"
    return text


@app.command()
def show(
    ticket_id: int = typer.Argument(..., help="Ticket ID (see `eng-crew queue`)."),
    prompt: bool = typer.Option(False, "--prompt", help="Also show the agent prompt."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show one ticket: name, summary and checks. Builds nothing."""
    cfg = load_settings(env_file)
    from eng_crew import budget as budget_mod
    from eng_crew import tickets, tracker

    found = tracker.get_backlog_item(ticket_id)
    if not found:
        console.print(f"[red]no ticket {ticket_id}[/red]")
        raise typer.Exit(1)

    def say(text: str, style: str | None = None) -> None:
        console.print(text, style=style, markup=False, highlight=False, soft_wrap=True)

    spend = budget_mod.annotate(found, cfg)
    say(f"#{ticket_id} {tickets.display_name(found)}", "bold")
    say(f"{found.get('status') or tickets.BACKLOG} · {tickets.area_of(found)} · "
        f"${spend['spent_usd']:.2f}/${spend['budget_usd']:.2f}", "dim")
    summary = tickets.display_summary(found)
    if summary:
        say(summary)
    linked = tickets.with_dependencies(found)
    if linked["github"]:
        say(f"GitHub issue {linked['github']['issue']}: {linked['github']['url']}")
        if linked["github"]["hold"]:
            say(f"Held from autopilot: {linked['github']['hold']}", "yellow")
    if linked["pull_request"]:
        say(f"Pull request: {linked['pull_request']['url']}")
    if linked["unmet_prerequisites"]:
        say("Blocked by "
            f"{tickets.describe_prerequisites(linked['unmet_prerequisites'])}", "yellow")
    say("")
    criteria = tickets.criteria_of(found)
    say(f"{tickets.CRITERIA_HEADING}\n{criteria}" if criteria
        else "No acceptance criteria.")
    if prompt:
        say("")
        say(f"Agent prompt:\n{str(found.get('description') or '').strip() or '(none)'}")


@app.command()
def queue(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show a project's ticket queue and how much work is in flight."""
    cfg = load_settings(env_file)
    from eng_crew import budget as budget_mod
    from eng_crew import tickets, tracker

    path = str(project_path)
    state = tickets.wip(path, cfg)
    console.print(
        f"[bold]WIP[/] {state['in_flight']}/{state['limit']} in flight "
        f"({state['slots']} slot(s) free)"
    )

    rows = tracker.list_project_tickets(path)
    if not rows:
        console.print("[dim]No tickets for this project.[/dim]")
        return

    table = Table(title=f"Tickets: {project_path.name}")
    table.add_column("ID", style="bold cyan")
    table.add_column("Pri")
    table.add_column("Status")
    table.add_column("Area")
    table.add_column("Ticket")
    table.add_column("AC", justify="center")
    table.add_column("Spend")
    table.add_column("Depends on")
    for t in rows:
        spend = budget_mod.annotate(t, cfg)
        money = f"${spend['spent_usd']:.2f}/${spend['budget_usd']:.2f}"
        prereqs = tickets.prerequisites(t)
        unmet = tickets.unmet_prerequisites(t)
        deps = ", ".join(f"#{p['id']}" for p in prereqs)
        if unmet:
            deps = f"[red]blocked by {tickets.describe_prerequisites(unmet)}[/red]"
        table.add_row(
            str(t["id"]), str(t.get("priority", "")), str(t.get("status", "")),
            tickets.area_of(t), _name_and_summary(t),
            "yes" if (t.get("acceptance_criteria") or "").strip() else "[red]no[/red]",
            f"[red]{money}[/red]" if spend["budget_exhausted"] else money,
            deps,
        )
    console.print(table)


@app.command()
def shipped(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Ship the tickets whose work is already on the project's main branch.

    The same check the ticket listings run by themselves, without waiting for
    its rate limit: for a ticket somebody merged by hand, this is what frees
    the WIP slot it is holding.
    """
    cfg = load_settings(env_file)
    from eng_crew import shipping

    path = str(project_path)
    shipping.forget(path)
    landed = shipping.sweep(path, force=True, settings=cfg)
    if not landed:
        console.print(
            "[dim]No ticket's work has reached the main branch since the last "
            "check.[/dim]"
        )
        return

    table = Table(title=f"Shipped: {project_path.name}")
    table.add_column("ID", style="bold cyan")
    table.add_column("Title")
    table.add_column("Merged into")
    table.add_column("Commit")
    for item in landed:
        table.add_row(str(item["ticket_id"]), str(item["title"])[:60],
                      item["branch"], item["commit"][:12])
    console.print(table)
    console.print(
        f"[green]{len(landed)} ticket(s) shipped[/green] — their WIP slots are free."
    )


@app.command()
def roadmap(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show a project's tickets by area, prerequisites first.

    `queue` answers "what is in flight?"; this answers "what is the shape of
    this product, and what can be started next?". Same facts as the dashboard's
    Roadmap tab and Discord's `/roadmap` — all three read `tickets.roadmap`.
    """
    load_settings(env_file)
    from eng_crew import tickets

    board = tickets.roadmap(str(project_path))
    if not board["cards"]:
        console.print("[dim]No tickets for this project.[/dim]")
        return

    tally = " · ".join(
        f"{tickets.ROADMAP_LABELS[state]} {board['counts'][state]}"
        for state in tickets.ROADMAP_STATES if board["counts"][state]
    )
    console.print(f"[bold]Roadmap[/] {project_path.name} — {tally}")
    colours = {
        tickets.ROADMAP_DONE: "green", tickets.ROADMAP_READY: "cyan",
        tickets.ROADMAP_IN_FLIGHT: "blue", tickets.ROADMAP_BLOCKED: "red",
        tickets.ROADMAP_REJECTED: "magenta",
    }
    for area, cards in board["groups"]:
        console.print(f"\n[bold]{area}[/]")
        for card in cards:
            state = tickets.ROADMAP_LABELS[card["state"]]
            if card["state"] == tickets.ROADMAP_BLOCKED:
                state += " by " + tickets.describe_prerequisites(
                    card["unmet_prerequisites"]
                )
            console.print(
                f"  #{card['id']} {escape(card['display_name'][:60])} "
                f"[dim]{card['status']}[/dim] "
                f"[{colours[card['state']]}]{state}[/]"
            )
            summary = tickets.display_summary(card)
            if summary:
                console.print(f"      [dim]{escape(summary)}[/dim]")


@app.command()
def area(
    ticket_id: int = typer.Argument(..., help="Ticket ID (see `eng-crew queue`)."),
    name: str = typer.Argument("", help="Area name. Pass \"\" to clear it."),
    actor: str = typer.Option("user", "--actor", help="Who is making the change."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Put a ticket in an area — which roadmap column it belongs to."""
    load_settings(env_file)
    from eng_crew import tickets

    try:
        stored = tickets.set_area(ticket_id, name, actor)
    except tickets.TransitionRefused as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(
        f"ticket {ticket_id}: area [cyan]{stored or tickets.UNASSIGNED}[/]"
    )


@app.command()
def move(
    ticket_id: int = typer.Argument(..., help="Ticket ID (see `eng-crew queue`)."),
    status: str = typer.Argument(
        ..., help="backlog, ready, in_review, done, rejected or shipped."),
    reason: str = typer.Option(
        "", "--reason",
        help="Why. Needed for a step the normal lifecycle does not have."),
    actor: str = typer.Option("cli", "--actor", help="Who is making the change."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Change a ticket's status by hand. Starts no build."""
    cfg = load_settings(env_file)
    from eng_crew import autopilot, tickets

    _say_ticket(ticket_id)
    try:
        ticket = tickets.change_status(ticket_id, status, actor, reason, settings=cfg)
    except tickets.TransitionRefused as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1)
    console.print(
        f"ticket {ticket_id} is now [bold]{tickets.status_label(ticket['status'])}[/]"
    )
    if (ticket["status"] == tickets.READY
            and autopilot.enabled(ticket.get("project_path") or "")):
        console.print("[yellow]Autopilot is on for this project and can build it.[/yellow]")


@app.command("backfill-names")
def backfill_names(
    project: Path | None = typer.Option(
        None, "--project", help="Only this project's tickets. Default: every project."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Approve the estimate without asking."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Give a name and summary to old tickets that have no name.

    Shows how many there are and the estimated cost, and calls a cheap model
    only after you approve it. It writes only the name and summary: the title,
    agent prompt and acceptance criteria stay as they are. Safe to run again.
    """
    load_settings(env_file)
    from eng_crew import manager, tracker

    def say(text: str, style: str | None = None) -> None:
        console.print(text, style=style, markup=False, highlight=False, soft_wrap=True)

    unnamed = tracker.list_unnamed_tickets(str(project.resolve()) if project else "")
    if not unnamed:
        say("Every ticket has a name. Nothing to do.", "green")
        return

    say(f"{len(unnamed)} ticket(s) without a name. Model: {manager.WRITER_MODEL}, "
        "one call each.")
    say(f"Estimated cost: ${manager.estimate_naming_usd(unnamed):.4f}", "bold")
    if not yes and not typer.confirm("Write their names and summaries?", default=False):
        say("Nothing was changed and nothing was spent.")
        return

    done = manager.backfill_names(
        unnamed, on_named=lambda ticket_id, name: say(f"  #{ticket_id}  {name}"))
    say(f"Named {len(done.named)} of {len(unnamed)} ticket(s). "
        f"Spent ${done.spent_usd:.4f}.")
    if done.unanswered:
        ids = ", ".join(f"#{i}" for i in done.unanswered)
        say(f"No answer for {ids}. They are unchanged: run the command again.", "yellow")
        raise typer.Exit(1)


@app.command()
def budget(
    ticket_id: int = typer.Argument(..., help="Ticket ID (see `eng-crew queue`)."),
    amount: Optional[float] = typer.Argument(
        None, help="New budget in USD. Omit to just show what the ticket has spent."
    ),
    actor: str = typer.Option("user", "--actor", help="Who is authorising the change."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show or change a ticket's spend authority.

    Raising it is what releases a ticket whose work was stopped for budget: a
    review the budget stopped runs now, and the next build picks up the new
    figure. This starts no build.
    """
    if amount is not None and amount < 0:
        console.print("[red]a budget cannot be negative[/red]")
        raise typer.Exit(1)
    cfg = load_settings(env_file)
    from eng_crew import budget as budget_mod

    state = (
        budget_mod.set_budget(ticket_id, amount, actor, settings=cfg)
        if amount is not None
        else budget_mod.status(ticket_id, cfg)
    )
    if not state:
        console.print(f"[red]no ticket {ticket_id}[/red]")
        raise typer.Exit(1)
    colour = "red" if state["exhausted"] else "green"
    console.print(
        f"ticket {ticket_id}: [{colour}]${state['spent_usd']:.2f}[/] spent of "
        f"${state['budget_usd']:.2f} (${state['remaining_usd']:.2f} left)"
    )
    if amount is not None and not state["exhausted"]:
        _review_waiting(ticket_id, cfg, quiet=True)


def _review_waiting(ticket_id: int, cfg, *, quiet: bool = False) -> None:
    """Run the review a ticket is waiting on, and say what came of it."""
    from eng_crew import review as review_mod

    if not review_mod.awaiting_review(ticket_id):
        if not quiet:
            console.print(f"ticket {ticket_id} is not waiting on a review")
        return
    console.print(f"reviewing ticket {ticket_id}…")
    try:
        verdict = review_mod.review_if_waiting(ticket_id, cfg)
    except review_mod.ReviewUnavailable as exc:
        console.print(f"[yellow]review unavailable:[/yellow] {exc}")
        return
    if not verdict:
        console.print("[yellow]the review did not start — see the ticket's history[/yellow]")
        return
    colour = "green" if verdict["verdict"] == review_mod.APPROVE else "yellow"
    console.print(
        f"[{colour}]{verdict['verdict']}[/] — ticket {ticket_id} is now {verdict['status']}"
    )
    console.print(verdict["reasons"])


@app.command()
def review(
    ticket_id: int = typer.Argument(..., help="Ticket ID waiting in review."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Run the review a ticket in review is still waiting on.

    For a ticket whose review never gave a verdict — stopped for budget, or the
    reviewer was unreachable. A ticket with a verdict already is left alone:
    acting on that verdict is a person's call.
    """
    _review_waiting(ticket_id, load_settings(env_file))


@app.command()
def triage(
    ticket_id: int = typer.Argument(..., help="Ticket whose failure you want read."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Diagnose why a ticket failed, from the evidence already recorded.

    A cheap local model (Ollama by default) reads the ticket's runs, the
    verification gate's summary, the end of the run's log, the review verdict
    and the ticket's history, and answers with a failure category, a plain
    summary and one suggested next step. The diagnosis is recorded in the
    ticket's history and nothing else happens: this moves no ticket, starts no
    run and retries no build.

    This works whether or not automatic triage is switched on
    (ENG_CREW_TRIAGE_ENABLED) — asking for it is asking for it.
    """
    from eng_crew import triage as triage_mod

    diagnosis = triage_mod.diagnose(ticket_id, settings=load_settings(env_file))
    if not diagnosis:
        console.print(
            "[yellow]no diagnosis[/yellow] — the triage model gave no readable "
            "answer, or there is no such ticket. Nothing was recorded; see the log."
        )
        raise typer.Exit(1)
    console.print(
        f"ticket {ticket_id}: [bold]{diagnosis['category']}[/] "
        f"({triage_mod.LABELS.get(diagnosis['category'], diagnosis['category'])})"
    )
    console.print(diagnosis["summary"])
    console.print(
        f"[cyan]{triage_mod.NEXT_STEP_PREFIX}[/] {diagnosis['next_step']}"
    )


@app.command()
def retry(
    ticket_id: int = typer.Argument(..., help="Rejected ticket to put back in the queue."),
    force: bool = typer.Option(
        False, "--force", help="Retry even if the check refuses it; the override is recorded."
    ),
    build: bool = typer.Option(
        False, "--build", help="Also start the build now, under the WIP limit."
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Move a rejected ticket back to ready — after a check of why it failed.

    Refused when the last run's red phase found its new tests pass without the
    change (no code change may be needed), when the ticket failed the same way
    twice in a row, or when a person rejected it. --force overrides that, and
    the override is recorded on the ticket. The same check as Discord's /retry.
    """
    from eng_crew import retry as retry_mod

    cfg = load_settings(env_file)
    outcome = retry_mod.retry(ticket_id, "cli", force=force, build=build, settings=cfg)
    found = outcome.check
    _say_ticket(ticket_id)
    if found.cause:
        console.print(f"last failure: {found.cause}")
    if found.budget_usd or found.spent_usd:
        console.print(f"spend: ${found.spent_usd:.2f} of a ${found.budget_usd:.2f} budget")
    if found.warning:
        console.print(f"[yellow]{found.warning}[/yellow]")
    if not outcome.ok:
        console.print(f"[red]{outcome.detail}[/red]")
        raise typer.Exit(1)
    if outcome.forced:
        console.print(f"[yellow]forced past: {found.refusal}[/yellow]")
    console.print(f"[green]ticket {ticket_id} is ready[/green]")
    if outcome.build is not None:
        colour = "green" if outcome.build.started else "yellow"
        console.print(f"[{colour}]{outcome.build.detail}[/]")


@app.command()
def resolve(
    ticket_id: int = typer.Argument(..., help="Ticket whose build was refused for conflicts."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Resolve the conflicts that stop a ticket being built on its prerequisites.

    An agent merges the prerequisites' unmerged branches onto HEAD on a branch
    of their own and fixes the conflicts there; the next build forks from it.
    Charged to the ticket's budget. Your checkout is not touched, and this
    starts no build.
    """
    from eng_crew import budget as budget_mod
    from eng_crew import resolve as resolve_mod

    console.print(f"resolving ticket {ticket_id}'s prerequisite conflicts…")
    try:
        outcome = resolve_mod.resolve(ticket_id, load_settings(env_file))
    except (resolve_mod.ResolveRefused, resolve_mod.ResolveFailed,
            budget_mod.BudgetExhausted) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if not outcome.branch:
        console.print(outcome.summary)
        return
    console.print(f"[green]resolved[/green] on {outcome.branch} (${outcome.cost_usd:.2f}) — "
                  f"{outcome.summary}")
    console.print(f"build it with: eng-crew ticket {ticket_id}")


@app.command()
def autopilot(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    switch: str = typer.Argument(
        "", help="on | off. Omit to show the project's autopilot state."
    ),
    cap: float | None = typer.Option(
        None, "--cap", help="Daily spend cap in USD for autopilot's own builds."
    ),
    sweep: bool = typer.Option(
        False, "--sweep", help="Pull this project's next ready ticket now, if autopilot is on."
    ),
    actor: str = typer.Option("user", "--actor", help="Who is making the change."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show or set whether this project's queue pulls its own next ticket.

    Off for every project until you turn it on. Autopilot starts the first
    unblocked ticket in the `ready` queue — the same build `/build` runs — under
    the same WIP limit and ticket budgets. It never approves a backlog ticket,
    never merges, never pushes and never ships. Any failure switches it off.
    """
    cfg = load_settings(env_file)
    from eng_crew import autopilot as autopilot_mod

    path = str(project_path)
    wanted = (switch or "").strip().lower()
    if wanted and wanted not in ("on", "off"):
        console.print(f"[red]{switch!r} is not 'on' or 'off'[/red]")
        raise typer.Exit(1)

    if cap is not None:
        if cap < 0:
            console.print("[red]a daily cap cannot be negative[/red]")
            raise typer.Exit(1)
        autopilot_mod.set_cap(path, cap, actor, settings=cfg)
    if wanted:
        autopilot_mod.set_enabled(path, wanted == "on", actor, settings=cfg)

    state = autopilot_mod.state(path, cfg)
    colour = "green" if state["enabled"] else "yellow"
    console.print(
        f"autopilot is [{colour}]{'on' if state['enabled'] else 'off'}[/] for "
        f"{project_path.name} — ${state['spent_usd']:.2f} of today's "
        f"${state['cap_usd']:.2f} cap spent"
    )
    if state["at_cap"] and state["enabled"]:
        console.print("[yellow]the daily cap is reached — the next pull stops it[/yellow]")
    if state["paused_until_text"]:
        console.print(
            f"[yellow]paused by a Claude usage limit — continues by itself at "
            f"{state['paused_until_text']}[/yellow]"
        )

    if sweep:
        result = autopilot_mod.pull(path, settings=cfg)
        if result.started:
            console.print(f"[green]building ticket {result.ticket_id}[/green]")
        else:
            console.print(f"[dim]nothing started — {result.detail}[/dim]")


@app.command("shared")
def shared_switch(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    switch: str = typer.Argument("", help="on | off. Omit to show the project's state."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show or set whether other people work on this project's repository too.

    A shared project gets lessons from its own tickets only, and no other
    project ever gets its lessons. Off for every project until you turn it on.
    """
    load_settings(env_file)
    from eng_crew import tracker

    path = str(project_path)
    wanted = (switch or "").strip().lower()
    if wanted and wanted not in ("on", "off"):
        console.print(f"[red]{switch!r} is not 'on' or 'off'[/red]")
        raise typer.Exit(1)
    if wanted and not tracker.set_project_shared(path, wanted == "on"):
        console.print(f"[red]could not register {escape(path)}[/red]")
        raise typer.Exit(1)

    if tracker.is_shared_project(path):
        console.print(
            f"{escape(project_path.name)} is [green]shared[/] — its lessons stay with "
            "it, and it gets none from your other projects"
        )
        if wanted == "off":
            console.print("[yellow]It is inside a shared project. Turn that one "
                          "off too.[/yellow]")
    else:
        console.print(
            f"{escape(project_path.name)} is [yellow]not shared[/] — it exchanges "
            "lessons with your other projects that are not shared"
        )


def _registered(project_path: Path) -> str:
    """The path of a project the tracker knows, registering it if need be."""
    from eng_crew import tracker

    path = str(project_path)
    if not tracker.get_project_by_path(path):
        tracker.ensure_project(path)
    return path


@app.command("github-sync")
def github_sync_switch(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    switch: str = typer.Argument("", help="on | off. Omit to show the project's state."),
    account: str | None = typer.Option(
        None, "--account",
        help="The gh account for this project, if you have more than one. "
             "The login name, never a token. \"\" goes back to the active account.",
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show or set whether your assigned GitHub issues become backlog tickets.

    Only for a project marked shared (`eng-crew shared <path> on`). Off for
    every project until you turn it on.
    """
    load_settings(env_file)
    from eng_crew import github_sync, tracker

    path = _registered(project_path)
    wanted = (switch or "").strip().lower()
    if wanted and wanted not in ("on", "off"):
        console.print(f"[red]{escape(repr(switch))} is not 'on' or 'off'[/red]")
        raise typer.Exit(1)
    try:
        if wanted or account is not None:
            github_sync.configure(path, on=(wanted == "on") if wanted else None,
                                  account=account)
    except github_sync.SyncRefused as exc:
        console.print(f"[red]{escape(str(exc))}[/red]", soft_wrap=True)
        raise typer.Exit(1) from None

    used = (tracker.get_project_by_path(path) or {}).get("github_account")
    who = f"the gh account {used}" if used else "the active gh account"
    if github_sync.enabled(path):
        console.print(f"GitHub import is [green]on[/] for {escape(project_path.name)}, "
                      f"with {escape(who)}", soft_wrap=True)
    else:
        console.print(f"GitHub import is [yellow]off[/] for {escape(project_path.name)}")


@app.command()
def sync(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Import your assigned GitHub issues now, and fetch origin. Builds nothing."""
    load_settings(env_file)
    from eng_crew import github_sync, pull_requests

    result = github_sync.sync_project(str(project_path))
    console.print(result.detail, markup=False, soft_wrap=True)
    if not result.ok:
        raise typer.Exit(1)
    for ticket_id in pull_requests.keep_mergeable(str(project_path)):
        console.print(f"Ticket {ticket_id}: its pull request keeps both lessons now.",
                      markup=False, soft_wrap=True)
    for ticket_id in result.imported:
        _say_ticket(ticket_id)


issues_app = typer.Typer(
    help="Draft, create and change the GitHub issues of a shared project.",
    no_args_is_help=True,
)
app.add_typer(issues_app, name="issues")


@contextmanager
def _issues(env_file: Path | None) -> Iterator[Any]:
    """eng_crew.github_publish, with a refusal printed and a non-zero exit."""
    load_settings(env_file)
    from eng_crew import github_publish

    try:
        yield github_publish
    except github_publish.PublishRefused as exc:
        console.print(str(exc), style="red", markup=False, soft_wrap=True)
        raise typer.Exit(1) from None


def _say(text: str) -> None:
    console.print(text, markup=False, highlight=False, soft_wrap=True)


def _current_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "user"


@issues_app.command("draft")
def issues_draft(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    goal: str = typer.Argument(..., help="What the group wants to achieve."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Draft small tasks for a goal. Writes nothing to GitHub."""
    with _issues(env_file) as publish:
        _say(publish.render_draft(publish.draft(str(project_path), goal)["id"]))


@issues_app.command("show")
def issues_show(
    draft_id: int = typer.Argument(..., help="The draft number."),
    as_json: bool = typer.Option(False, "--json", help="The task list, to edit."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show a draft in full."""
    with _issues(env_file) as publish:
        if not as_json:
            _say(publish.render_draft(draft_id))
            return
        fields = ("id", "title", "description", "done_when", "area", "assignee",
                  "blocked_by")
        typer.echo(json.dumps(
            [{k: t[k] for k in fields} for t in publish.get_draft(draft_id)["tasks"]],
            indent=2))


@issues_app.command("edit")
def issues_edit(
    draft_id: int = typer.Argument(..., help="The draft number."),
    tasks_file: Path = typer.Option(
        ..., "--file", exists=True, dir_okay=False,
        help="The whole new task list, as `eng-crew issues show <id> --json` prints it.",
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Replace a draft's task list from a JSON file."""
    with _issues(env_file) as publish:
        try:
            tasks = json.loads(tasks_file.read_text(encoding="utf-8-sig"))
            assert isinstance(tasks, list) and all(isinstance(t, dict) for t in tasks)
        except (ValueError, AssertionError):
            raise publish.PublishRefused(
                f"{tasks_file.name} is not a JSON list of tasks") from None
        _say(publish.render_draft(publish.edit(draft_id, tasks)["id"]))


@issues_app.command("publish")
def issues_publish(
    draft_id: int = typer.Argument(..., help="The draft number."),
    approve: str | None = typer.Option(
        None, "--approve", help="The approval code of the list you saw. Omit to be asked."
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show a draft and, when you approve it, create its GitHub issues."""
    with _issues(env_file) as publish:
        if approve is None:
            shown = publish.get_draft(draft_id)
            _say(publish.render_draft(draft_id))
            if not typer.confirm("Create these issues on GitHub?", default=False):
                _say("Nothing was sent.")
                raise typer.Exit(1)
            approve = publish.approval_code(shown)
        done = publish.publish(draft_id, approve, _current_user())
        _say(done.detail)
        if not done.ok:
            raise typer.Exit(1)


@issues_app.command("update")
def issues_update(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    number: int = typer.Argument(..., help="The issue number."),
    title: str | None = typer.Option(None, "--title"),
    body_file: Path | None = typer.Option(
        None, "--body-file", exists=True, dir_okay=False, help="The whole new text."
    ),
    assignee: str | None = typer.Option(None, "--assignee", help='A login; "" unassigns.'),
    blocked_by: str | None = typer.Option(
        None, "--blocked-by", help='Every issue number that blocks it: "3,4"; "" for none.'
    ),
    close: str | None = typer.Option(None, "--close", help="completed | not_planned"),
    comment: str | None = typer.Option(None, "--comment", help="Why, with --close."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show a change to an issue and, when you approve it, write it.

    With no option, only shows the issue.
    """
    with _issues(env_file) as publish:
        from eng_crew import tickets

        change = publish.plan_update(
            str(project_path), number, title=title, assignee=assignee,
            body=body_file.read_text(encoding="utf-8-sig") if body_file else None,
            blocked_by=None if blocked_by is None else tickets.parse_dependencies(blocked_by),
            close_reason=close, comment=comment,
        )
        _say(publish.render_change(change))
        if change["id"] is None:
            return
        if not typer.confirm("Write this change to GitHub?", default=False):
            _say("Nothing was sent.")
            raise typer.Exit(1)
        _say(publish.apply_update(change["id"], _current_user()))


@issues_app.command("apply")
def issues_apply(
    change_id: int = typer.Argument(..., help="The change number you were shown."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Write a change that was shown to you."""
    with _issues(env_file) as publish:
        _say(publish.apply_update(change_id, _current_user()))


@app.command("install-skills")
def install_skills(
    target: Path | None = typer.Option(
        None, "--dir", help="Skills folder. Default: Claude Code's personal one."
    ),
) -> None:
    """Install eng-crew's skills for your own Claude Code sessions.

    A file you changed is kept as it is.
    """
    from eng_crew import skill_install

    for path, outcome in skill_install.install(target):
        note = " (you changed it — delete it to get the new one)" if outcome == "kept" else ""
        console.print(f"{outcome}: {path}{note}", markup=False, highlight=False, soft_wrap=True)


@app.command("auto-pr")
def auto_pr_switch(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    switch: str = typer.Argument("", help="on | off. Omit to show the project's state."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show or set whether a finished ticket gets a pull request by itself.

    Needs the GitHub import (`eng-crew github-sync <path> on`). Off for every
    project until you turn it on. A different person merges (`eng-crew pr-check`,
    then `eng-crew pr-merge`).
    """
    load_settings(env_file)
    from eng_crew import pull_requests

    path = _registered(project_path)
    wanted = (switch or "").strip().lower()
    if wanted and wanted not in ("on", "off"):
        console.print(f"[red]{escape(repr(switch))} is not 'on' or 'off'[/red]")
        raise typer.Exit(1)
    try:
        if wanted:
            pull_requests.configure(path, on=wanted == "on")
    except pull_requests.Refused as exc:
        console.print(f"[red]{escape(str(exc))}[/red]", soft_wrap=True)
        raise typer.Exit(1) from None
    state = "[green]on[/]" if pull_requests.enabled(path) else "[yellow]off[/]"
    console.print(f"Automatic pull requests are {state} for {escape(project_path.name)}",
                  soft_wrap=True)


@app.command("pr")
def pull_request(
    ticket_id: int = typer.Argument(..., help="A done ticket."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Open a done ticket's pull request, or show the one it has."""
    cfg = load_settings(env_file)
    from eng_crew import pull_requests

    try:
        result = pull_requests.open_pull_request(ticket_id, "user", settings=cfg)
    except pull_requests.Refused as exc:
        console.print(f"No pull request: {exc}", style="red", markup=False, soft_wrap=True)
        raise typer.Exit(1) from None
    console.print(f"{'Opened' if result.created else 'Already open'}: {result.url}",
                  markup=False, highlight=False, soft_wrap=True)
    if result.conflicts:
        console.print("It conflicts with the default branch. Merge that branch into "
                      "it before it can be merged.", style="yellow", soft_wrap=True)


@app.command("lesson")
def lesson(
    ticket_id: int = typer.Argument(..., help="A ticket with no open pull request."),
    text: str = typer.Argument(..., help="One rule for the team, 200 characters maximum."),
    actor: str = typer.Option("user", "--actor", help="Who writes it."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Write the lesson that a ticket's pull request adds to CLAUDE.md.

    It takes the place of the drafted one. Only a person can write it.
    """
    load_settings(env_file)
    from eng_crew import lessons

    try:
        stored = lessons.set_by_hand(ticket_id, text, actor)
    except lessons.Refused as exc:
        raise _refused(exc) from None
    console.print(f"Ticket {ticket_id}: its pull request will add this lesson: {stored}",
                  markup=False, highlight=False, soft_wrap=True)


def _shared_review(env_file: Path | None) -> Any:
    """The settings and module behind the pull request commands."""
    cfg = load_settings(env_file)
    from eng_crew import shared_review

    return cfg, shared_review


def _refused(exc: Exception) -> typer.Exit:
    console.print(f"Refused: {exc}", style="red", markup=False, soft_wrap=True)
    return typer.Exit(1)


_SHARED_PATH = typer.Argument(..., help="Path to the shared project.", exists=True,
                              file_okay=False, resolve_path=True)


@app.command("pr-list")
def pr_list(
    project_path: Path = _SHARED_PATH,
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """List the open pull requests of a shared project that wait for your review."""
    _, shared_review = _shared_review(env_file)
    try:
        rows = shared_review.waiting(str(project_path))
    except shared_review.Refused as exc:
        raise _refused(exc) from None
    _say(shared_review.waiting_text(rows))


@app.command("pr-check")
def pr_check(
    project_path: Path = _SHARED_PATH,
    number: int = typer.Argument(..., help="The pull request number."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Test and review one pull request. It runs its code on this computer."""
    cfg, shared_review = _shared_review(env_file)
    try:
        report = shared_review.check(str(project_path), number, "user", settings=cfg)
    except shared_review.Refused as exc:
        raise _refused(exc) from None
    _say(shared_review.report_text(report))


@app.command("pr-merge")
def pr_merge(
    project_path: Path = _SHARED_PATH,
    number: int = typer.Argument(..., help="The pull request number."),
    override: str = typer.Option(
        "", "--override",
        help="Your reason to merge although the review did not approve it."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Approve a checked pull request and merge it into the default branch."""
    _, shared_review = _shared_review(env_file)
    try:
        result = shared_review.merge(str(project_path), number, "user", override=override)
    except shared_review.Refused as exc:
        raise _refused(exc) from None
    _say(shared_review.merged_text(result))


@app.command("pr-changes")
def pr_changes(
    project_path: Path = _SHARED_PATH,
    number: int = typer.Argument(..., help="The pull request number."),
    reason: str = typer.Option(..., "--reason", help="What has to change."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Ask for changes on a pull request, with your reasons."""
    _, shared_review = _shared_review(env_file)
    try:
        url = shared_review.request_changes(str(project_path), number, reason, "user")
    except shared_review.Refused as exc:
        raise _refused(exc) from None
    _say(f"Asked for changes: {url}")


@app.command("wip-limit")
def wip_limit(
    project_path: Path = typer.Argument(
        ..., help="Path to the project root.", exists=True, file_okay=False, resolve_path=True
    ),
    limit: str = typer.Argument(
        "", help="A number, or 'default' for ENG_CREW_WIP_LIMIT. Omit to show it."
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show or set how many tickets one project may have in flight."""
    cfg = load_settings(env_file)
    from eng_crew import tickets

    path = str(project_path)
    wanted = limit.strip().lower()
    if wanted:
        try:
            value = None if wanted == "default" else int(wanted)
            saved = tickets.set_wip_limit(path, value)
        except ValueError:
            console.print("[red]give a number that is 1 or more, or 'default'[/red]")
            raise typer.Exit(1) from None
        if not saved:
            console.print(f"[red]could not register {escape(path)}[/red]")
            raise typer.Exit(1)
    state = tickets.wip(path, cfg)
    console.print(f"WIP limit for {escape(project_path.name)}: {state['limit']} "
                  f"({state['in_flight']} in flight)", soft_wrap=True)


@app.command()
def ticket(
    ticket_id: int = typer.Argument(..., help="Ticket ID to build (see `eng-crew queue`)."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
    no_approval: bool = typer.Option(False, "--no-approval", help="Skip human-in-the-loop approval step."),
    log_path: Optional[Path] = typer.Option(
        None, "--log-path", help="Where this run's output is being captured."
    ),
    base: Optional[str] = typer.Option(
        None, "--base",
        help="Branch (or tag/SHA) to base this ticket's run on, instead of the "
             "project checkout's current HEAD.",
    ),
) -> None:
    """Build one ticket — the ticket's own text, not a placeholder."""
    cfg = load_settings(env_file)
    if no_approval:
        cfg = cfg.model_copy(update={"require_approval": False})

    from eng_crew import basing as _basing
    from eng_crew import review as _review
    from eng_crew import tickets as _tickets
    from eng_crew import tracker as _tracker
    from eng_crew.run import run_ticket

    _say_ticket(ticket_id)
    try:
        run_ticket(
            ticket_id,
            actor="cli",
            log_path=str(log_path) if log_path else None,
            base_branch=base,
            settings=cfg,
        )
    except (_tickets.TransitionRefused, _basing.ConflictingPrerequisites) as exc:
        # Either the lifecycle refused the build, or its prerequisites' branches
        # do not combine. Both leave the ticket exactly where it was.
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    # What the independent reviewer said, and where that left the ticket.
    verdict = _review.latest_verdict(ticket_id)
    status = (_tracker.get_backlog_item(ticket_id) or {}).get("status", "?")
    if verdict:
        colour = "green" if verdict["verdict"] == _review.APPROVE else "yellow"
        console.print(f"[{colour}]review: {verdict['verdict']}[/] — {verdict['reasons']}")
    console.print(f"ticket {ticket_id} is now [bold]{status}[/]")


@app.command()
def resume(
    run_id: int = typer.Argument(..., help="Run ID to resume (shown in dashboard or terminal output)."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
    log_path: Path | None = typer.Option(
        None, "--log-path", help="Where this run's output is being captured."
    ),
) -> None:
    """Resume an interrupted run; a ticket's run builds its ticket."""
    cfg = load_settings(env_file)
    console.print(f"[bold]Resuming run {run_id}...[/]")
    try:
        from eng_crew.run import resume_run  # type: ignore[import]

        result = resume_run(run_id, actor="cli", settings=cfg,
                            log_path=str(log_path) if log_path else None)
        if not result:
            console.print(result.detail, style="red", markup=False)
            raise typer.Exit(1)
        console.print(result.detail, markup=False)
    except ImportError:
        console.print("[red]Pipeline modules not available. Run `pip install eng-crew`.[/red]")
        raise typer.Exit(1)


@app.command()
def status(
    limit: int = typer.Option(10, "--limit", "-n", help="Number of recent runs to show."),
    env_file: Optional[Path] = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Show recent runs and their status."""
    cfg = load_settings(env_file)
    try:
        from eng_crew.tracker import list_runs  # type: ignore[import]

        runs = list_runs(limit=limit)
    except ImportError:
        console.print("[red]Tracker module not available.[/red]")
        raise typer.Exit(1)

    if not runs:
        console.print("[dim]No runs found.[/dim]")
        return

    table = Table(title="Recent runs")
    table.add_column("ID", style="bold cyan")
    table.add_column("Status")
    table.add_column("Task")
    table.add_column("Project")
    table.add_column("Started")
    for r in runs:
        status_color = {
            "completed": "green", "unverified": "yellow",
            "failed": "red", "running": "cyan", "usage_limit": "magenta", "resumed": "dim",
        }.get(
            str(r.get("status", "")), "white"
        )
        table.add_row(
            str(r.get("id", "")),
            f"[{status_color}]{r.get('status', '')}[/{status_color}]",
            str(r.get("task_text", ""))[:60],
            str(r.get("project_path", ""))[-30:],
            str(r.get("started_at", ""))[:19],
        )
    console.print(table)


def _list_projects(cfg: object) -> None:
    try:
        from eng_crew.registry import list_projects  # type: ignore[import]

        projects = list_projects(cfg)
    except ImportError:
        console.print("[yellow]Registry module not available.[/yellow]")
        return

    if not projects:
        console.print("[dim]No projects registered.[/dim]")
        return

    table = Table(title="Registered projects")
    table.add_column("Name", style="bold")
    table.add_column("Path")
    for p in projects:
        table.add_row(p.get("name", ""), p.get("path", ""))
    console.print(table)


@app.command()
def worktrees(
    project_path: Path = typer.Argument(Path("."), help="Project to inspect."),
) -> None:
    """List run worktrees and whether each is safe to remove."""
    from eng_crew import git_skill

    if not git_skill.is_git_repo(project_path):
        console.print("[red]Not a git repository.[/red]")
        raise typer.Exit(1)

    root = git_skill.repo_root(project_path)
    entries = [w for w in git_skill.list_worktrees(root)
               if Path(w["path"]).resolve() != root.resolve()]
    if not entries:
        console.print("No run worktrees.")
        return

    for w in entries:
        st = git_skill.worktree_status(root, w["path"])
        if st["dirty"]:
            state, colour = "uncommitted changes", "yellow"
        elif st["unmerged"]:
            state, colour = f"{st['unmerged']} unmerged commit(s)", "yellow"
        else:
            state, colour = "clean", "green"
        console.print(
            f"[{colour}]{state:24}[/{colour}] {st['age_days']:5.1f}d  "
            f"{w.get('branch', '?')}" + chr(10) + f"    {w['path']}"
        )


@app.command()
def prune_worktrees(
    project_path: Path = typer.Argument(Path("."), help="Project to prune."),
    keep_last: int | None = typer.Option(
        None, "--keep", help="Prune by age instead: always keep this many newest (5)."),
    days: float | None = typer.Option(
        None, "--days", help="Prune by age instead: only worktrees older than this (7)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be removed."),
) -> None:
    """Remove the spent build worktrees that the daily job removes.

    Use --dry-run to list them with the reason and remove nothing. Use --keep or
    --days to prune by age instead.

    The command never removes a worktree that an active run uses, or one with
    uncommitted files. Those files can be the only copy of the work of a run.
    """
    from eng_crew import git_skill, worktree_cleanup

    if not git_skill.is_git_repo(project_path):
        console.print("[red]Not a git repository.[/red]")
        raise typer.Exit(1)

    verb = "Would remove" if dry_run else "Removed"
    if keep_last is None and days is None:
        spent = worktree_cleanup.cleanup_project(project_path, dry_run=dry_run)
        handled = [f"{s.path} — {s.reason}" for s in spent]
    else:
        handled = git_skill.prune_worktrees(
            project_path,
            keep_last=5 if keep_last is None else keep_last,
            max_age_days=7.0 if days is None else days,
            dry_run=dry_run,
        )
    if not handled:
        console.print("Nothing to prune.")
        return
    for line in handled:
        console.print(f"{verb}: {line}", markup=False, soft_wrap=True)
    console.print(f"[green]{verb} {len(handled)} worktree(s).[/green]")


calibrate_app = typer.Typer(
    help=("Check the model stack against what the provider offers, and compare "
          "candidate (model, effort) setups on shipped tickets. Never changes the "
          "stack or .env."),
    invoke_without_command=True,
)
app.add_typer(calibrate_app, name="calibrate")


@calibrate_app.command("replay")
def calibrate_replay(
    pair: list[str] = typer.Option(
        ..., "--pair",
        help="A <model>:<effort> pair to replay the golden set with. Repeat to compare.",
    ),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Replay every golden ticket with each pair and print them side by side.

    Each replay builds in a throwaway worktree, takes the bounded repair passes
    (ENG_CREW_CALIBRATION_MAX_REPAIR_PASSES) and records nothing on the ticket.
    Every replay is a real, paid model call.
    """
    from eng_crew import calibrate

    try:
        pairs = [calibrate.parse_pair(p) for p in pair]
    except ValueError as exc:
        console.print(str(exc), style="red", markup=False, highlight=False, soft_wrap=True)
        raise typer.Exit(1)
    settings = calibrate.load_settings(env_file)
    try:
        golden = calibrate.golden_set(settings)
    except calibrate.GoldenSetError as exc:
        console.print(f"Invalid golden set: {exc}", style="red", markup=False,
                      highlight=False, soft_wrap=True)
        raise typer.Exit(1)
    if not golden:
        console.print("The golden set is empty: nothing to replay.", style="yellow")
        raise typer.Exit(1)

    console.print(
        f"Replaying {len(golden)} golden ticket(s) with {len(pairs)} pair(s), "
        f"up to {calibrate.repair_bound(settings)} repair pass(es) each.",
        markup=False, highlight=False, soft_wrap=True,
    )

    def _checks(names: list[str]) -> str:
        return ", ".join(names) if names else "none"

    def _report(summary: Any, outcome: Any) -> None:
        head = f"  #{outcome.ticket_id}  {summary.label}  "
        result = outcome.result
        if result is None:
            console.print(f"{head}error: {outcome.error}", style="red", markup=False,
                          highlight=False, soft_wrap=True)
            return
        gate = "gate passed" if result.gate_passed else "gate failed"
        verdict = result.verdict or "no verdict"
        console.print(
            f"{head}{gate}, {result.repair_passes} repair(s), {verdict}  "
            f"before: {_checks(result.failed_before)}  "
            f"after: {_checks(result.failed_after)}  ${result.cost_usd:.2f}",
            markup=False, highlight=False, soft_wrap=True,
        )

    summaries = calibrate.compare(pairs, golden, settings=settings, on_outcome=_report)

    rows: list[tuple[str, list[str]]] = [
        ("Pair", [s.label for s in summaries]),
        ("Gate passed", [f"{s.passed}/{len(s.outcomes)}" for s in summaries]),
        ("Approved", [str(s.approved) for s in summaries]),
        ("Total cost", [f"${s.cost_usd:.2f}" for s in summaries]),
        ("Cost per pass", [f"${s.cost_per_pass:.2f}" if s.cost_per_pass is not None
                           else "-" for s in summaries]),
    ]
    if any(s.errors for s in summaries):
        rows.append(("Errors", [str(s.errors) for s in summaries]))
    label_w = max(len(label) for label, _ in rows)
    col_w = [max(len(cells[i]) for _, cells in rows) for i in range(len(summaries))]
    console.print("")
    for label, cells in rows:
        line = f"{label:<{label_w}}  " + "  ".join(
            f"{cell:>{col_w[i]}}" for i, cell in enumerate(cells))
        console.print(line.rstrip(), markup=False, highlight=False, soft_wrap=True,
                      style="bold" if label == "Pair" else None)


@calibrate_app.callback()
def calibrate_main(
    ctx: typer.Context,
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """With no subcommand: the same report as `eng-crew calibrate models`."""
    if ctx.invoked_subcommand is None:
        _print_model_report(env_file)


@calibrate_app.command("models")
def calibrate_models(
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """List the provider's models and report any newer than the active stack's.

    Read-only: it never changes the stack, its overrides or a .env.
    """
    _print_model_report(env_file)


def _print_model_report(env_file: Path | None) -> None:
    from eng_crew import calibrate

    settings = calibrate.load_settings(env_file)
    try:
        report = calibrate.calibrate_models(settings)
    except calibrate.CalibrateError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        raise typer.Exit(1)

    console.print(
        f"[bold]Models offered by {report.provider.title()}[/bold] "
        f"(active stack: {report.stack})",
        soft_wrap=True,
    )
    if not report.offered:
        console.print("[dim]The provider listed no models.[/dim]")
    width = max((len(m.id) for m in report.offered), default=0)
    for m in report.offered:
        if m.in_use:
            mark = f"[green]in use[/green]: {', '.join(m.roles)}"
        elif m.is_newer:
            mark = "[bold yellow]newer than the stack's models[/bold yellow]"
        else:
            mark = ""
        console.print(f"  {m.id:<{width}}  {mark}".rstrip(), soft_wrap=True,
                      highlight=False)

    for model_id in report.not_offered:
        console.print(
            f"[yellow]The stack uses {model_id}, which the provider did not list.[/yellow]",
            soft_wrap=True, highlight=False,
        )

    if report.newer:
        console.print(
            f"[bold yellow]{len(report.newer)} model(s) newer than the active "
            f"stack's:[/bold yellow] " + ", ".join(m.id for m in report.newer),
            soft_wrap=True, highlight=False,
        )
    else:
        console.print("[green]No model is newer than the active stack's models.[/green]")


@calibrate_app.command("run")
def calibrate_run(
    candidate: list[str] = typer.Option(
        None, "--candidate", "-c",
        help="A setup to measure, as <model>@<effort>. Repeat for more. "
             "Default: the stack's builder at medium and high effort."),
    cap: float | None = typer.Option(
        None, "--cap", help="Spend cap in USD (default: ENG_CREW_CALIBRATION_SPEND_CAP_USD)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Approve the estimate without asking."),
    env_file: Path | None = typer.Option(None, "--env", help="Path to .env file."),
) -> None:
    """Replay the golden set with each candidate setup and report how each did.

    Shows the estimated cost first and replays only after you approve it. A
    spend cap stops the run before the next replay that would pass it. The
    report is saved for the dashboard. It never changes the stack or .env.
    """
    from eng_crew import calibrate

    settings = calibrate.load_settings(env_file)
    try:
        golden = calibrate.golden_set(settings)
        candidates = ([calibrate.parse_candidate(c) for c in candidate] if candidate
                      else calibrate.default_candidates(settings))
        calibrate.estimate(golden, candidates, settings=settings, cap_usd=cap)
    except (calibrate.GoldenSetError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True, highlight=False)
        raise typer.Exit(1)

    def approve(est: calibrate.Estimate) -> bool:
        console.print(
            f"[bold]Calibration plan[/bold]: {len(est.golden)} golden ticket(s) × "
            f"{len(est.rows)} candidate(s) = {est.replays} replay(s)",
            soft_wrap=True, highlight=False)
        width = max(len(r.candidate.label) for r in est.rows)
        for r in est.rows:
            console.print(
                f"  {r.candidate.label:<{width}}  {r.replays} × ${r.per_replay_usd:.2f}"
                f" = ${r.total_usd:.2f}", soft_wrap=True, highlight=False)
        console.print(
            f"[bold]Estimated cost: ${est.total_usd:.2f}[/bold] "
            f"(spend cap ${est.cap_usd:.2f})", soft_wrap=True, highlight=False)
        if est.total_usd > est.cap_usd:
            console.print("[yellow]The estimate is above the cap: the cap will stop "
                          "the run before every replay is done.[/yellow]", soft_wrap=True)
        if yes:
            return True
        return typer.confirm("Run these replays?", default=False)

    report = calibrate.run_calibration(golden, candidates, approve=approve,
                                       settings=settings, cap_usd=cap)
    if report is None:
        console.print("Nothing was replayed and nothing was spent.")
        return

    console.print()
    console.print(calibrate.format_table(report), soft_wrap=True, highlight=False,
                  markup=False)
    console.print(f"Spent ${report.spent_usd:.2f} of the ${report.cap_usd:.2f} cap.",
                  highlight=False)
    if report.stopped:
        console.print(f"[yellow]{report.stopped}[/yellow]", soft_wrap=True, highlight=False)
    errors = [r for r in report.replays if r.get("error")]
    for r in errors:
        console.print(f"[red]#{r['ticket_id']} with {r['model']}@{r['effort']} could not "
                      f"run: {r['error']}[/red]", soft_wrap=True, highlight=False)
    console.print("The report is saved and shown on the dashboard's Calibration page. "
                  "The stack is unchanged: pick a setup and set it yourself.",
                  soft_wrap=True)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
