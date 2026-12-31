"""Shared test guards.

The suite must not reach a provider. Most tests already stub the seam they care
about, but a code path that grew a *new* model call — the ticket review after a
run lands is one — would otherwise start billing a developer's API key from
`pytest` and turn the suite flaky offline. This makes the unstubbed call an
explicit, loud failure instead. A test that wants a model call stubs
`eng_crew.agents.base.call_llm` itself, which overrides this.
"""
from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator

import pytest


def _give_this_worker_its_own_data_directory() -> None:
    """pytest-xdist workers inherit one ENG_CREW_DATA_DIR, so they would share
    one tracker database. Runs at import, before eng_crew reads the variable.

    The verification gate's scratch directory gets a sibling for each worker,
    not a child: its parent folder is what marks an agent session
    (eng_crew.hooks.in_agent_session).
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return
    shared = os.environ.get("ENG_CREW_DATA_DIR", "").rstrip("/\\")
    own = (f"{shared}-{worker}" if shared
           else tempfile.mkdtemp(prefix=f"eng-crew-test-{worker}-"))
    os.environ["ENG_CREW_DATA_DIR"] = own
    if os.environ.get("ENG_CREW_HOME"):
        os.environ["ENG_CREW_HOME"] = os.path.join(own, "home")


_give_this_worker_its_own_data_directory()


@pytest.fixture(autouse=True)
def no_real_llm_calls(monkeypatch):
    def refuse(provider, model, prompt, **kwargs):
        raise RuntimeError(
            f"a test tried to call {provider}/{model} for real — stub "
            "eng_crew.agents.base.call_llm in the test that needs it"
        )

    monkeypatch.setattr("eng_crew.agents.base.call_llm", refuse)


@pytest.fixture(autouse=True)
def no_real_discord_posts(monkeypatch):
    """The developer's `.env` webhook must never receive a test's ticket.

    Any test that moves a ticket to `done` would otherwise push to the real
    channel. The configured webhook is blanked, and the post itself refused in
    case a test builds its own settings from `.env`. A test that wants a push
    sets the webhook and stubs `eng_crew.notify.httpx.post`, which overrides
    this.
    """
    from eng_crew import config, notify

    monkeypatch.setattr(config.settings, "discord_webhook_url", "")
    monkeypatch.setattr(config.settings, "discord_notify_user_id", "")

    def refuse(url, **kwargs):
        raise RuntimeError("a test tried to post to Discord for real — stub "
                           "eng_crew.notify.httpx.post in the test that needs it")

    monkeypatch.setattr(notify.httpx, "post", refuse)


@pytest.fixture(autouse=True)
def worktree_cleanup_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that starts the dashboard must not remove real build worktrees.

    The daily cleanup deletes directories, across every registered project. A
    test that wants it switches it back on against its own database.
    """
    from eng_crew import config

    monkeypatch.setenv("ENG_CREW_WORKTREE_CLEANUP_INTERVAL_HOURS", "0")
    monkeypatch.setattr(config.settings, "worktree_cleanup_interval_hours", 0.0)


@pytest.fixture(autouse=True)
def github_labels_settled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A ticket move labels its GitHub issue on a thread of its own. That thread
    must finish while the test's database and fake `gh` are still in place:
    asking for `monkeypatch` first means it is undone after this waits."""
    yield
    from eng_crew import github_sync

    github_sync.wait_for_labels()


@pytest.fixture(autouse=True)
def triage_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Automatic failure triage is on by default; the suite pins it off.

    Any test that fails a run or gets a changes-requested review would
    otherwise start a triage thread that calls the configured model — a real
    Ollama or CLI model. ``ENG_CREW_TRIAGE_ENABLED=false`` covers settings a
    test builds itself; the live settings object is pinned too. A test that
    wants automatic triage switches it back on, and stubs
    ``eng_crew.agents.base.call_llm``.
    """
    from eng_crew import config

    monkeypatch.setenv("ENG_CREW_TRIAGE_ENABLED", "false")
    monkeypatch.setattr(config.settings, "triage_enabled", False)
