"""Grounded Manager (PM) agent — ideates against the real codebase, then writes tickets.

Surface-agnostic: the dashboard, Discord, and a CLI are thin frontends. The manager
holds a conversation (history is passed in per turn), explores the *actual* code with
read-only tools while it ideates, and — when a concrete, buildable unit of work has
emerged — proposes it as a ticket: title, description, acceptance criteria. On the
human's accept, :func:`accept` files that ticket in the project's backlog.

Filing a ticket starts nothing. The manager is the product manager, not the dispatcher:
a human moving the ticket to ``ready`` is the approval, and the existing ticket queue
builds it from there. That is why there is no dispatch here any more — a free-text task
fired straight at the builder skipped both the approval and the definition of done.

A task dispatched with no acceptance criteria goes through the manager too, without
the conversation: :func:`draft_ticket` writes the definition of done from the task and
the real code. It still starts nothing — the dispatcher readies the ticket.

Before it drafts anything the manager decides whether the request needs a code change
at all (:func:`assess`). An operation an existing command already does — switch
autopilot, raise a budget, retry, build, ship or move a ticket — is answered with that
command, and behaviour that already exists is answered with where it lives. Neither
becomes a ticket: on 2026-12-11 the text ``/autopilot project:eng-crew state:on`` was
drafted into tickets #100874 and #100876, built, changed no code and was rejected.

Design invariants:
  - The manager is GROUNDED: claude_cli with Read/Grep/Glob and cwd=project, so its
    ideas reflect the real code, not a vacuum. (Contrast the old dashboard intake,
    which ran with --allowedTools none --max-turns 1.)
  - The manager NEVER writes code and never starts a run. It has read-only tools;
    building is a separate, explicit, human-approved step.
  - A proposal with no acceptance criteria still becomes a ticket, but the gap is
    handed back to the surface to show — the lifecycle will refuse to make such a
    ticket ready, and a silent un-buildable ticket is worse than a visible one.
  - Ideation runs on the Claude subscription (claude_cli) — effectively flat cost.
    Metered spend happens only when a ticket is built.
"""
from __future__ import annotations

import json
import logging
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

from . import models, prompts, tickets
from .providers import call_llm

log = logging.getLogger(__name__)

# Grounded ideation: strong reasoning, read-only tools, room to explore a few files.
MANAGER_PROVIDER = "claude_cli"
MANAGER_MODEL = models.SONNET
MANAGER_TOOLS = "Read,Grep,Glob"
# Naming a ticket nobody drafted is a small job: a cheap model, one turn.
WRITER_PROVIDER = "claude_cli"
WRITER_MODEL = models.HAIKU
WRITER_EFFORT = "low"
_WRITER_MAX_REQUEST_CHARS = 6000
# What one naming call costs beyond its prompt, for the estimate shown before a
# backfill: the Claude CLI's own context, and the reply. Both set on the high side.
_WRITER_OVERHEAD_TOKENS = 20_000
_WRITER_REPLY_TOKENS = 500
# The manager writes the acceptance criteria a build is later judged against,
# so it is worth thinking about.
MANAGER_EFFORT = models.CAREFUL_EFFORT
MANAGER_MAX_TURNS = 10

#: The decision the manager makes before it drafts a ticket.
DECISION_CODE = "code"          # the request needs a code change: a ticket
DECISION_COMMAND = "command"    # an existing command does it: name the command
DECISION_EXISTS = "exists"      # the behaviour is already in the code: say where
DECISION_NONE = "none"          # nothing to do, or a question: just answer
NO_CODE_DECISIONS = frozenset({DECISION_COMMAND, DECISION_EXISTS, DECISION_NONE})

#: Operations a person does with a command, never with a build. Each maps to the
#: Discord command that does it; the CLI equivalent is named where there is one.
OPERATIONS: dict[str, str] = {
    "autopilot": "/autopilot project:<alias> state:on|off",
    "budget": "/budget ticket_id:<id> amount:<usd>",
    "retry": "/retry ticket_id:<id> build:true",
    "build": "/build ticket_id:<id>",
    "ship": "/move ticket_id:<id> status:shipped",
    "move": "/move ticket_id:<id> status:<status>",
}

#: Every command a person has, as the manager is told about them.
COMMANDS_TEXT = "\n".join([
    "Operations are done with commands, never with a ticket:",
    "- /autopilot project:<alias> state:on|off — switch a project's autopilot "
    "(CLI: eng-crew autopilot <path> on|off)",
    "- /budget ticket_id:<id> amount:<usd> — show or change a ticket's budget "
    "(CLI: eng-crew budget <id> <amount>)",
    "- /retry ticket_id:<id> build:true — put a rejected ticket back in ready, "
    "and build it with build:true",
    "- /build ticket_id:<id> — build a ticket that already exists",
    "- /move ticket_id:<id> status:<backlog|ready|in_review|done|rejected|shipped> "
    "reason:<text> — change a ticket's status by hand; status:shipped ships it "
    "(CLI: eng-crew move <id> <status> --reason <text>)",
    "- /resolve ticket_id:<id> — resolve the merge conflicts that refused a build "
    "(CLI: eng-crew resolve <id>)",
    "- /triage ticket_id:<id> — diagnose why a ticket failed (CLI: eng-crew triage <id>)",
    "- /area ticket_id:<id> area:<name> — put a ticket in an area "
    "(CLI: eng-crew area <id> <name>)",
    "- /backlog, /queue, /roadmap project:<alias>; /ticket id:<id>; /status — "
    "read the tracker and the runs",
])

_DECISION = "\n".join([
    "FIRST decide whether the request needs a code change. Decide this before you "
    "write any ticket:",
    "- If the request is an operation one of these commands does, it needs no code. "
    "Name the command, filled in from the request, and write no ticket.",
    COMMANDS_TEXT,
    "- If the requested behaviour already exists in the code, it needs no code. Read "
    "the code to confirm it, say where it is (file and function), and write no ticket.",
    "- If the request is a question, or asks for nothing, answer it and write no ticket.",
    "- Only when the request needs a code change, continue to the ticket.",
    "",
    "When the request needs no code change, end your reply with EXACTLY one fenced "
    "block and no ticket block:",
    "",
    "```no_ticket",
    '{"decision": "command" | "exists" | "none", '
    '"command": "<the command filled in, for command>", '
    '"where": "<file and function, for exists>", "reason": "<one sentence>"}',
    "```",
])

_SYSTEM = """You are a senior engineering program manager and tech lead. A product person (the "program manager") talks to you in natural language about what they want. Your job is to IDEATE WITH THEM and turn fuzzy intent into one concrete, buildable TICKET — grounded in the real codebase.

""" + _DECISION + """

How you work:
- Ground every idea in reality. Use Read, Grep, and Glob to inspect the actual project before you propose anything. Reference what you find ("you already have X in file Y, so this would hook in there").
- Ask at most 1-2 focused clarifying questions at a time. Do not interrogate.
- Be concise. This is a fast planning conversation on a phone or a chat panel, not a doc.
- You do NOT write code. A ticket you write goes to the project's backlog; a human approves it, and the engineering team then implements it on an isolated branch.
- Propose ONE ticket at a time — the smallest coherent slice that delivers value.

When (and only when) you and the user have converged on something concrete AND the user signals they want it written up, end your reply with EXACTLY one fenced block:

```ticket
{"title": "<short imperative title>", "name": "<6 words maximum>", "summary": "<one sentence for a person>", "description": "<what the work is, in a sentence or two, self-contained enough to act on without further questions>", "acceptance_criteria": ["<observable condition that must hold when this is done>", "..."], "rationale": "<one sentence: why this, and how it fits the code>"}
```

Rules for the ticket block:
- Emit it only when the user is ready to write the ticket up — not while still exploring options.
- ALWAYS include acceptance_criteria: concrete, checkable statements about behaviour, not restatements of the title. A ticket with no acceptance criteria cannot be approved for build, so leaving them out blocks the work.
- The title and description must be specific and intent-level (name the outcome), but must NOT invent file paths or APIs you did not verify by reading the code.
- Never emit more than one ticket block. If you are still ideating, do not emit one at all."""

_TICKET_RE = re.compile(r"```ticket\s*(\{.*?\})\s*```", re.DOTALL)
_NO_TICKET_RE = re.compile(r"```no_ticket\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass
class ManagerReply:
    """One manager turn. `proposal` is set only when a ticket is ready to accept."""
    reply: str
    #: {"title", "name", "summary", "description",
    #:  "acceptance_criteria": list[str], "rationale"}
    proposal: Optional[dict] = None
    #: What the manager decided the request needs: one of the DECISION_* values,
    #: or "" when it is still talking and has decided nothing yet.
    decision: str = ""
    #: The command that does the request, for DECISION_COMMAND.
    command: str = ""
    #: Where the behaviour already is, for DECISION_EXISTS.
    where: str = ""


class DraftFailed(RuntimeError):
    """The manager did not return a usable ticket for a task."""


class NoCodeChange(DraftFailed):
    """The manager decided the task needs no code change, so there is no ticket.

    ``str(exc)`` is what to tell the person: the command to use, or where the
    behaviour already is.
    """

    def __init__(self, reply: ManagerReply):
        super().__init__(reply.reply)
        self.decision = reply.decision
        self.command = reply.command
        self.where = reply.where


#: What a surface tells the user when the manager wrote a ticket with no definition
#: of done. Such a ticket exists, but the lifecycle will not let it become ready.
MISSING_CRITERIA_WARNING = (
    "This ticket has no acceptance criteria, so it cannot be approved for build. "
    "Add them on the ticket (or ask the manager for them) before moving it to ready."
)


def _criteria_list(raw: Any) -> list[str]:
    """Normalise acceptance criteria to a list of non-empty lines."""
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for item in raw:
        text = str(item).strip().lstrip("-*").strip()
        if text:
            out.append(text)
    return out


def criteria_text(criteria: Any) -> str:
    """Acceptance criteria as the bulleted text a ticket stores."""
    return "\n".join(f"- {c}" for c in _criteria_list(criteria))


def _extract_proposal(text: str) -> tuple[str, Optional[dict]]:
    """Split a manager response into (conversational reply, optional ticket proposal)."""
    m = _TICKET_RE.search(text or "")
    if not m:
        return (text or "").strip(), None
    try:
        obj = json.loads(m.group(1))
    except Exception:
        return (text or "").strip(), None
    reply = ((text[: m.start()] + text[m.end():]) or "").strip()
    # "task" is what the manager used to emit, before a proposal was a ticket.
    title = str(obj.get("title") or obj.get("task") or "").strip()
    if not title:
        return reply, None
    return reply, {
        "title": title,
        "name": str(obj.get("name") or "").strip(),
        "summary": str(obj.get("summary") or "").strip(),
        "description": str(obj.get("description") or "").strip(),
        "acceptance_criteria": _criteria_list(obj.get("acceptance_criteria")),
        "rationale": str(obj.get("rationale", "")).strip(),
    }


# ── Is it an operation? ─────────────────────────────────────────────────────────
# Recognised from the text itself, before any model is asked: these requests are
# never code, and a model asked to "draft a ticket" for one will draft a ticket.
# The patterns are anchored at the start of the request (an imperative) or are a
# command written out with its options, so "add a way to switch autopilot off when
# a run fails" is still a feature to talk about.

#: Every command a person types, named the way the request may write it.
_COMMAND_NAMES = (
    "autopilot", "budget", "retry", "build", "move", "resolve", "triage", "area",
    "backlog", "ticket", "roadmap", "queue", "status", "projects", "ideate",
    "endideate", "newtopic", "task",
)
_NAMES = "|".join(_COMMAND_NAMES)
_LEADING_COMMAND_RE = re.compile(rf"^/({_NAMES})\b", re.IGNORECASE)
_WRITTEN_COMMAND_RE = re.compile(
    rf"(?<![\w/.])/({_NAMES})((?:\s+[a-z_]+:[^\s`'\"]+)+)", re.IGNORECASE
)
_PREAMBLE_RE = re.compile(
    r"^(?:(?:please|pls|can you|could you|would you|kindly|now|just)[\s,]+)+", re.IGNORECASE
)
#: A clause that makes an operation into a behaviour change ("... when a run fails").
_CONDITION_RE = re.compile(
    r"\b(?:when|whenever|if|unless|so that|instead|should|must|after|before|"
    r"automatically|every time)\b",
    re.IGNORECASE,
)
_TICKET_NO = r"(?:ticket\s*#?\s*|#)(\d+)\b"
_STATUSES = r"(backlog|ready|in[_ ]review|done|rejected|shipped)"

_AUTOPILOT_RE = re.compile(
    r"^(?:switch|turn|toggle|enable|disable|put|set)\b[^.\n]{0,60}?\bautopilot\b"
    r"|^autopilot\b[^.\n]{0,40}?\b(?:on|off)\b",
    re.IGNORECASE,
)
_BUDGET_RE = re.compile(
    r"^(?:raise|increase|set|bump|lower|reduce|change|give|top up)\b[^.\n]{0,40}?\bbudget\b",
    re.IGNORECASE,
)
_RETRY_RE = re.compile(rf"^(?:retry|re-?try|re-?run|re-?build)\s+{_TICKET_NO}", re.IGNORECASE)
_BUILD_RE = re.compile(rf"^(?:build|start|run|launch|kick off)\s+{_TICKET_NO}", re.IGNORECASE)
_SHIP_RE = re.compile(rf"^ship\s+{_TICKET_NO}", re.IGNORECASE)
_MOVE_RE = re.compile(
    rf"^(move|mark|approve|reject|send|put)\s+{_TICKET_NO}"
    rf"(?:[^.\n]{{0,20}}?\b(?:to|as|in|into|back to)\s+{_STATUSES}\b)?",
    re.IGNORECASE,
)


def _first_sentence(text: str) -> str:
    line = next((ln.strip() for ln in str(text or "").splitlines() if ln.strip()), "")
    return re.split(r"(?<=[.!?])\s", line, maxsplit=1)[0]


def _command_reply(operation: str, command: str) -> ManagerReply:
    reply = (
        f"This needs no code change, so I wrote no ticket. It is an operation an "
        f"existing command does: use `{command}`."
    )
    return ManagerReply(reply=reply, decision=DECISION_COMMAND, command=command)


def operation_command(text: str) -> ManagerReply | None:
    """The command that does ``text``, when ``text`` is an operation and not code.

    Returns a :class:`ManagerReply` with ``decision == DECISION_COMMAND`` naming
    the command, filled in from the text where the text says enough, or ``None``
    when the request may need code and is the model's to decide.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    flat = raw.replace("`", " ").strip()

    m = _LEADING_COMMAND_RE.match(flat) or _WRITTEN_COMMAND_RE.search(flat)
    if m:
        name = m.group(1).lower()
        written = _WRITTEN_COMMAND_RE.search(flat)
        if written and written.group(1).lower() == name:
            command = f"/{name}{' '.join([''] + written.group(2).split())}"
        else:
            command = OPERATIONS.get(name, f"/{name}")
        return _command_reply(name, command)

    head = _PREAMBLE_RE.sub("", _first_sentence(flat))
    if _CONDITION_RE.search(head):
        return None

    if _AUTOPILOT_RE.search(head):
        state = "off" if re.search(r"\b(?:off|disable)\b", head, re.IGNORECASE) else "on"
        return _command_reply("autopilot", f"/autopilot project:<alias> state:{state}")
    # One ticket's budget is an operation; "the default budget" is config, or code.
    number = re.search(_TICKET_NO, head, re.IGNORECASE)
    if number and _BUDGET_RE.search(head):
        amount = re.search(r"\$\s*(\d+(?:\.\d+)?)|\bto\s+(\d+(?:\.\d+)?)\b", head)
        usd = (amount.group(1) or amount.group(2)) if amount else "<usd>"
        return _command_reply("budget", f"/budget ticket_id:{number.group(1)} amount:{usd}")
    m = _RETRY_RE.search(head)
    if m:
        return _command_reply("retry", f"/retry ticket_id:{m.group(1)} build:true")
    m = _BUILD_RE.search(head)
    if m:
        return _command_reply("build", f"/build ticket_id:{m.group(1)}")
    m = _SHIP_RE.search(head)
    if m:
        return _command_reply("ship", f"/move ticket_id:{m.group(1)} status:shipped")
    m = _MOVE_RE.search(head)
    if m:
        verb, ticket, status = m.group(1).lower(), m.group(2), m.group(3)
        status = status or {"approve": "ready", "reject": "rejected"}.get(verb, "<status>")
        status = status.lower().replace(" ", "_")
        return _command_reply("move", f"/move ticket_id:{ticket} status:{status}")
    return None


def _decide(text: str) -> ManagerReply:
    """Read a manager response into its decision: no ticket, a ticket, or talk.

    A ``no_ticket`` block wins over a ``ticket`` block: a manager that says the
    request needs no code has said there is nothing to build, whatever else it
    wrote.
    """
    m = _NO_TICKET_RE.search(text or "")
    if m:
        try:
            obj = json.loads(m.group(1))
        except Exception:
            obj = None
        if isinstance(obj, dict):
            decision = str(obj.get("decision") or "").strip().lower()
            if decision not in NO_CODE_DECISIONS:
                decision = DECISION_NONE
            command = str(obj.get("command") or "").strip()
            where = str(obj.get("where") or "").strip()
            reason = str(obj.get("reason") or "").strip()
            prose = _TICKET_RE.sub("", (text[: m.start()] + text[m.end():])).strip()
            lines = [prose] if prose else []
            if decision == DECISION_COMMAND and command:
                lines.append(f"This needs no code change, so I wrote no ticket. "
                             f"Use `{command}`.")
            elif decision == DECISION_EXISTS:
                lines.append("This already exists, so I wrote no ticket"
                             + (f": see `{where}`." if where else "."))
            elif not lines:
                lines.append("This needs no code change, so I wrote no ticket.")
            if reason:
                lines.append(reason)
            return ManagerReply(reply="\n".join(lines), decision=decision,
                                command=command, where=where)

    reply, proposal = _extract_proposal(text or "")
    return ManagerReply(reply=reply or "(no response)", proposal=proposal,
                        decision=DECISION_CODE if proposal else "")


def _build_prompt(history: list[dict], message: str, project_context: str, vision: str) -> str:
    parts = [_SYSTEM, "\n" + prompts.render("ticket-writing")]
    if vision:
        parts.append(
            "\n=== REMEMBERED PRODUCT VISION (from prior conversations; your evolving "
            "understanding of what the user wants — build on it, refine it) ===\n" + vision
        )
    if project_context:
        parts.append(f"\n=== PROJECT ORIENTATION (for context; verify against the code) ===\n{project_context}")
    if history:
        parts.append("\n=== CONVERSATION SO FAR ===")
        for m in history:
            role = "USER" if m.get("role") == "user" else "MANAGER"
            parts.append(f"{role}: {m.get('content', '')}")
    parts.append(f"\n=== NEW USER MESSAGE ===\n{message}")
    parts.append("\nRespond concisely as the program manager. Explore the code with your tools when it helps ground the idea.")
    return "\n".join(parts)


def chat(
    message: str,
    history: Optional[list[dict]] = None,
    project_path: str = ".",
    project_context: str = "",
) -> ManagerReply:
    """One grounded manager turn.

    Args:
        message:         the user's new message.
        history:         prior turns as [{"role": "user"|"assistant"|"manager", "content": str}].
        project_path:    repo root — becomes claude_cli's cwd so Read/Grep/Glob hit real files.
        project_context: optional orientation text (rendered project summary).

    Returns a ManagerReply(reply, proposal).
    """
    operation = operation_command(message)
    if operation:
        return operation

    from . import vision as _vision
    remembered = _vision.get_vision(project_path)
    prompt = _build_prompt(history or [], message, project_context, remembered)
    result = call_llm(
        MANAGER_PROVIDER,
        MANAGER_MODEL,
        prompt,
        allowed_tools=MANAGER_TOOLS,
        max_turns=MANAGER_MAX_TURNS,
        effort=MANAGER_EFFORT,
        cwd=project_path,
    )
    return _decide(result.text or "")


_DRAFT_SYSTEM = """You are a senior engineering program manager and tech lead. Someone has handed the engineering team a task in free text, with no definition of done. Your job is to turn it into ONE buildable ticket, grounded in the real codebase.

""" + _DECISION + """

How you work:
- Read the actual project first with Read, Grep, and Glob. The criteria must be checkable against this code, not against a guess.
- Do not ask questions and do not converse — there is nobody to answer you. Commit to the most reasonable reading of the task.
- Do not widen the task. The ticket is the work as asked, with the finish line made explicit.
- You do NOT write code.

When the task needs a code change, reply with EXACTLY one fenced block and nothing else:

```ticket
{"title": "<short imperative title>", "name": "<6 words maximum>", "summary": "<one sentence for a person>", "description": "<what the work is, in a sentence or two, self-contained enough to act on>", "acceptance_criteria": ["<observable condition that must hold when this is done>", "..."], "rationale": "<one sentence: how this fits the code you read>"}
```

acceptance_criteria is mandatory and must be concrete, checkable statements about behaviour — not restatements of the title. A ticket with no acceptance criteria cannot be approved for build, so leaving them out blocks the work."""


def assess(task: str, project_path: str = ".", project_context: str = "") -> ManagerReply:
    """Decide what a free-text request needs, and draft its ticket only if it is code.

    One grounded, read-only shot, no conversation. The reply's ``decision`` says
    what was decided: :data:`DECISION_COMMAND` names the command that does it,
    :data:`DECISION_EXISTS` says where the behaviour already is,
    :data:`DECISION_NONE` is an answer, and :data:`DECISION_CODE` carries the
    drafted ticket in ``proposal``. Only a code decision has a proposal.
    """
    text = str(task or "").strip()
    if not text:
        return ManagerReply(reply="There is no request to look at.", decision=DECISION_NONE)

    operation = operation_command(text)
    if operation:
        return operation

    parts = [_DRAFT_SYSTEM, "\n" + prompts.render("ticket-writing")]
    if project_context:
        parts.append(
            "\n=== PROJECT ORIENTATION (for context; verify against the code) ===\n"
            + project_context
        )
    parts.append(f"\n=== THE TASK AS IT WAS HANDED TO THE TEAM ===\n{text}")
    result = call_llm(
        MANAGER_PROVIDER,
        MANAGER_MODEL,
        "\n".join(parts),
        allowed_tools=MANAGER_TOOLS,
        max_turns=MANAGER_MAX_TURNS,
        effort=MANAGER_EFFORT,
        cwd=project_path,
    )
    reply = _decide(result.text or "")
    if reply.proposal:
        # The model's description is a rewrite. The ticket keeps the request.
        reply.proposal["request"] = str(task)
    return reply


def draft_ticket(task: str, project_path: str = ".", project_context: str = "") -> dict[str, Any]:
    """Draft a ticket for a free-text task, grounded in the project's code.

    This is the manager doing its job for a caller that skipped the ideation
    conversation — `run_task` with no acceptance criteria given. Same grounded,
    read-only agent, one shot instead of a dialogue: a task dispatched with no
    definition of done cannot be reviewed against anything, and the lifecycle
    will not make such a ticket ready.

    Returns a proposal dict in the shape :func:`accept` takes. Raises
    :class:`NoCodeChange` when the task needs no code (an existing command does
    it, or the behaviour already exists), and :class:`DraftFailed` if the
    manager returned no usable ticket — the caller must then supply acceptance
    criteria itself rather than get a ticket nobody can judge.
    """
    text = str(task or "").strip()
    if not text:
        raise DraftFailed("there is no task to draft a ticket from")

    decided = assess(str(task), project_path, project_context)
    if decided.decision in NO_CODE_DECISIONS:
        raise NoCodeChange(decided)
    proposal = decided.proposal
    if not proposal:
        raise DraftFailed("the manager returned no ticket for this task")
    # A drafted ticket with no criteria is the one thing this call exists to
    # produce, so an empty list is a failure here rather than a warning.
    if not proposal["acceptance_criteria"]:
        raise DraftFailed("the manager drafted no acceptance criteria for this task")
    return proposal


def _naming_request(title: str, description: str) -> str:
    """The text a ticket is named from, without saying the title twice."""
    if description.strip().startswith(title.strip()):
        return description
    return f"{title}\n\n{description}"


def _describe_prompt(request: str) -> str:
    """The naming prompt for a request, or "" when there is nothing to describe."""
    text = str(request or "").strip()[:_WRITER_MAX_REQUEST_CHARS]
    if not text:
        return ""
    return prompts.render(
        "describe-ticket", request=text,
        ticket_writing=prompts.render("ticket-writing"),
    )


def describe_ticket(request: str,
                    on_cost: Callable[[float], None] | None = None) -> dict[str, str]:
    """The name and summary of a ticket that no drafting model wrote.

    One cheap call with no tools and no MCP servers: the request is text to
    describe, not to act on. Returns {} when no usable answer came back — the
    caller then falls back to the title, so the ticket is still filed.
    ``on_cost`` is told what the call cost.
    """
    from .agents.base import BaseAgent
    from .review import SANDBOX_KWARGS

    prompt = _describe_prompt(request)
    if not prompt:
        return {}
    try:
        result = BaseAgent().call(
            prompt, role="manager",
            override={"provider": WRITER_PROVIDER, "model": WRITER_MODEL},
            # Run outside any project, so no CLAUDE.md is loaded for this.
            extra={**SANDBOX_KWARGS, "effort": WRITER_EFFORT,
                   "cwd": tempfile.gettempdir()},
        )
        if on_cost:
            on_cost(result.cost_usd)
        match = re.search(r"\{[\s\S]*\}", result.text or "")
        obj = json.loads(match.group(0)) if match else {}
        return {key: str(obj.get(key) or "") for key in ("name", "summary")}
    except Exception as exc:
        log.warning("could not write a ticket name and summary: %s", exc)
        return {}


def name_and_summary(title: str, description: str,
                     name: str = "", summary: str = "") -> tuple[str, str]:
    """The name and summary for a new ticket: given, else written, else the title.

    For the paths where no model drafted the ticket. What the caller gave is
    kept as it is, and a model is asked only when something is missing.
    """
    if name.strip() and summary.strip():
        return name, summary
    written = describe_ticket(_naming_request(title, description))
    if not name.strip():
        name = tickets.model_name(written.get("name"), title, description)
    if not summary.strip():
        summary = tickets.model_summary(written.get("summary"), title, description)
    return name, summary


def estimate_naming_usd(unnamed: list[dict[str, Any]]) -> float:
    """What naming these tickets is expected to cost, before any call is made."""
    price = models.price_for(WRITER_MODEL)
    total = 0.0
    for ticket in unnamed:
        prompt = _describe_prompt(_naming_request(
            str(ticket.get("title") or ""), str(ticket.get("description") or "")))
        # The CLI writes what it is sent to the cache, the dearer input rate.
        total += ((len(prompt) // 4 + _WRITER_OVERHEAD_TOKENS) * price["cache_write"]
                  + _WRITER_REPLY_TOKENS * price["output"]) / 1_000_000
    return total


@dataclass
class Backfill:
    """What a backfill did: the tickets named, those left, and what it cost."""
    named: list[int]
    unanswered: list[int]
    spent_usd: float = 0.0


def backfill_names(unnamed: list[dict[str, Any]],
                   on_named: Callable[[int, str], None] | None = None) -> Backfill:
    """Write a name and summary for tickets filed before they had one.

    Nothing else on the ticket is written. Unlike a new ticket, one the model
    did not answer for gets no fallback: it stays unnamed, so the next run
    tries it again.
    """
    from . import tracker

    done = Backfill(named=[], unanswered=[])

    def spend(cost: float) -> None:
        done.spent_usd += cost

    for ticket in unnamed:
        ticket_id = int(ticket["id"])
        title = str(ticket.get("title") or "")
        description = str(ticket.get("description") or "")
        written = describe_ticket(_naming_request(title, description), on_cost=spend)
        if not any(written.values()):
            done.unanswered.append(ticket_id)
            continue
        name = tickets.model_name(written.get("name"), title, description)
        summary = (str(ticket.get("summary") or "").strip()
                   or tickets.model_summary(written.get("summary"), title, description))
        if tracker.set_ticket_names(ticket_id, name, summary):
            done.named.append(ticket_id)
            if on_named:
                on_named(ticket_id, name)
    return done


def accept(proposal: dict, project_path: str, *, actor: str = "manager",
           claude_md_path: str = "", project_id: int | None = None,
           priority: int = 50) -> dict:
    """File an accepted proposal as a ticket in the project's backlog.

    This is where the manager's job ends. No run is started: the ticket lands in
    ``backlog``, and a human moving it to ``ready`` is the approval that releases
    it into the queue. The ticket's first event names ``actor`` (the manager), so
    its history shows who wrote it.

    Returns ``{"ticket_id", "ticket", "needs_acceptance_criteria", "warning"}``.
    A proposal with no acceptance criteria is still filed — losing the write
    would lose the thinking — but ``warning`` is non-empty so the surface can say
    so rather than leaving an un-approvable ticket sitting silently in the backlog.
    """
    from . import tracker

    title = str((proposal or {}).get("title") or (proposal or {}).get("task") or "").strip()
    if not title:
        raise ValueError("a proposal needs a title before it can become a ticket")

    criteria = criteria_text((proposal or {}).get("acceptance_criteria"))
    # A proposal drafted from one request carries it, and it is the agent prompt
    # exactly as it was made. A conversation has no single request, so there the
    # manager's description is.
    description = str((proposal or {}).get("request") or "")
    if not description.strip():
        description = str((proposal or {}).get("description") or "").strip() or title
        rationale = str((proposal or {}).get("rationale") or "").strip()
        if rationale:
            description = f"{description}\n\nWhy: {rationale}"

    ticket_id = tracker.add_backlog_item(
        title=title[:200],
        description=description,
        name=tickets.model_name((proposal or {}).get("name"), title, description),
        summary=tickets.model_summary((proposal or {}).get("summary"), title, description),
        project_path=project_path,
        claude_md_path=claude_md_path,
        priority=priority,
        project_id=project_id,
        item_type="feature",
        acceptance_criteria=criteria,
        created_by=actor,
    )

    # Remember the accepted work as part of the product vision.
    try:
        from . import vision as _vision
        _vision.record_build(project_path, title)
    except Exception:
        pass

    return {
        "ticket_id": ticket_id,
        "ticket": tracker.get_backlog_item(ticket_id) or {},
        "needs_acceptance_criteria": not criteria,
        "warning": "" if criteria else MISSING_CRITERIA_WARNING,
    }


def status(run_id: int) -> Optional[dict]:
    """Current status/detail for a dispatched build."""
    from . import tracker
    return tracker.get_run_detail(run_id)


def remember(project_path: str, history: list[dict], project_name: str = "") -> str:
    """Distill an ideation conversation into the project's persistent vision memory.

    Call this at session end (e.g. Discord /endideate, dashboard reset). Blocking —
    surfaces should run it on a background thread. Returns the updated vision text.
    """
    from . import vision as _vision
    return _vision.remember(project_path, history or [], project_name)
