"""The UI quality bar reaches the builder of a project with a web frontend.

Left to defaults, builders ship UI that works and looks unfinished. The bar is
attached from what is in the repo, so a backend-only project never pays for it
and a frontend project always gets it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from eng_crew import prompts
from eng_crew.agents import single_agent
from eng_crew.agents.single_agent import SingleAgentEngineer, has_web_frontend
from eng_crew.config import Settings


def _package(path, deps):
    path.mkdir(parents=True, exist_ok=True)
    (path / "package.json").write_text(json.dumps({"dependencies": deps}), encoding="utf-8")


def test_a_react_app_in_a_subdirectory_is_a_frontend(tmp_path):
    _package(tmp_path / "apps" / "web", {"next": "16", "react": "19"})
    assert has_web_frontend(tmp_path)


def test_a_node_backend_is_not_a_frontend(tmp_path):
    _package(tmp_path, {"express": "4"})
    (tmp_path / "server.py").write_text("print()", encoding="utf-8")
    assert not has_web_frontend(tmp_path)


def test_html_templates_count(tmp_path):
    (tmp_path / "app" / "templates").mkdir(parents=True)
    (tmp_path / "app" / "templates" / "card.html").write_text("<div/>", encoding="utf-8")
    assert has_web_frontend(tmp_path)


def test_dependencies_and_build_output_are_ignored(tmp_path):
    _package(tmp_path / "node_modules" / "react", {"react": "19"})
    (tmp_path / "htmlcov").mkdir()
    (tmp_path / "htmlcov" / "index.html").write_text("", encoding="utf-8")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.html").write_text("", encoding="utf-8")
    assert not has_web_frontend(tmp_path)


def test_a_malformed_package_json_is_not_fatal(tmp_path):
    (tmp_path / "package.json").write_text("{not json", encoding="utf-8")
    assert not has_web_frontend(tmp_path)


def test_a_missing_project_has_no_frontend(tmp_path):
    assert not has_web_frontend(tmp_path / "nope")


def test_the_builder_prompt_carries_the_bar_only_for_a_frontend(tmp_path):
    agent = SingleAgentEngineer(Settings())
    backend = tmp_path / "backend"
    backend.mkdir()
    frontend = tmp_path / "frontend"
    _package(frontend, {"react": "19"})

    assert agent._ui_quality_block(str(backend)) == ""
    block = agent._ui_quality_block(str(frontend))
    assert "UI QUALITY BAR" in block

    rendered = prompts.render(
        "single-agent-implement", task="T", test_first_block="",
        ui_quality_block=block, context_block="", lessons_block="",
    )
    assert "Never show raw enum values" in rendered
    assert "{ui_quality_block}" not in rendered


PAGE = 'PAGE = """<!doctype html><html lang="en"><body>{}</body></html>"""\n'


def _write(root: Path, name: str, text: str = PAGE) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _block(project: Path, task: str = "Fix the retry loop") -> str:
    agent = SingleAgentEngineer(Settings())
    return agent._ui_quality_block(str(project), task)


def test_a_full_html_page_in_python_source_gets_the_bar(tmp_path: Path) -> None:
    # Built up line by line, the way trade-crew's ui.py writes its page.
    _write(tmp_path, "src/trade_crew/ui.py",
           "parts = [\n    '<!doctype html><html lang=\"en\"><head>',\n]\n"
           'parts.append("</body></html>")\n')
    assert has_web_frontend(tmp_path)
    assert "UI QUALITY BAR" in _block(tmp_path)


@pytest.mark.parametrize("task", [
    "Add a web page that lists the trades",
    "Build a dashboard for the daily numbers",
    "Give the tool a user interface",
    # Only the criteria ask.
    "Daily report\n\nShow the numbers.\n\nAcceptance criteria:\n"
    "- A web page shows each trade.",
])
def test_a_task_that_asks_for_ui_gets_the_bar_in_a_project_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task: str,
) -> None:
    _write(tmp_path, "app.py", "print()\n")
    seen: dict[str, str] = {}

    def fake_call_llm(provider: str, model: str, prompt: str, **kwargs: Any) -> Any:
        seen["prompt"] = prompt
        return type("R", (), {"text": "done", "session_id": "", "cost_usd": 0.0})()

    monkeypatch.setattr(single_agent, "call_llm", fake_call_llm)
    # A partial state is enough here; the builder reads only these keys.
    agent: Any = SingleAgentEngineer(Settings())
    agent.run(
        {"raw_task": task, "project_path": str(tmp_path), "run_id": 0})
    assert "UI QUALITY BAR" in seen["prompt"]


@pytest.mark.parametrize("task", [
    "Fix the retry loop",
    "Scrape the prices from the supplier's web page",
    "Improve the command-line user interface",
    "Add a JSON endpoint for the totals. No web page or dashboard is needed.",
    "Build the guide and fix the require() call",
])
def test_no_ui_and_no_ui_work_gets_no_bar(tmp_path: Path, task: str) -> None:
    _write(tmp_path, "app.py", "print()\n")
    assert _block(tmp_path, task) == ""
    # The same project does get it once the work is a page.
    assert "UI QUALITY BAR" in _block(tmp_path, "Add a dashboard")


@pytest.mark.parametrize("name", [
    "tests/test_scrape.py",
    "tests/fixtures/listing.html",
    "pkg/test_parser.py",
    "pkg/parser_test.py",
    "conftest.py",
    "docs/example.py",
    "docs/index.html",
    "README.md",
    "node_modules/lib/gen.py",
    "vendor/lib/page.html",
    "env/Lib/thing.py",
    "build/lib/ui.py",
    "dist/ui.py",
])
def test_html_outside_the_projects_own_source_is_not_a_ui(
    tmp_path: Path, name: str,
) -> None:
    _write(tmp_path, "env/pyvenv.cfg", "home = x\n")
    _write(tmp_path, name)
    assert not has_web_frontend(tmp_path)
    # The same page in the project's own source is one.
    _write(tmp_path, "src/ui.py")
    assert has_web_frontend(tmp_path)


def test_html_handled_but_not_served_is_not_a_page(tmp_path: Path) -> None:
    _write(tmp_path, "parse.py", 'if "<html" in body:\n    strip("<b></b>")\n')
    assert not has_web_frontend(tmp_path)
    _write(tmp_path, "serve.py")
    assert has_web_frontend(tmp_path)


@pytest.mark.parametrize("name, text", [
    ("apps/web/package.json", '{"dependencies": {"react": "19"}}'),
    ("templates/card.html", "<div/>"),
])
def test_frameworks_and_html_files_get_the_bar_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, text: str,
) -> None:
    # Neither needs a single source file to be read for its HTML.
    monkeypatch.setattr(single_agent, "_MAX_PYTHON_READS", 0)
    _write(tmp_path, name, text)
    assert "UI QUALITY BAR" in _block(tmp_path)


def test_the_scan_reads_a_limited_number_of_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, "a.py", "print()\n")
    _write(tmp_path, "b.py")
    monkeypatch.setattr(single_agent, "_MAX_PYTHON_READS", 1)
    assert not has_web_frontend(tmp_path)
    monkeypatch.setattr(single_agent, "_MAX_PYTHON_READS", 2)
    assert has_web_frontend(tmp_path)


def test_the_scan_reads_a_limited_size_of_each_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write(tmp_path, "ui.py", "#" * 500 + "\n" + PAGE)
    monkeypatch.setattr(single_agent, "_MAX_READ_BYTES", 200)
    assert not has_web_frontend(tmp_path)
    monkeypatch.setattr(single_agent, "_MAX_READ_BYTES", path.stat().st_size)
    assert has_web_frontend(tmp_path)


def test_a_file_that_cannot_be_read_does_not_stop_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, "a.py")
    _write(tmp_path, "b.py")
    real_open = open
    refused: list[str] = []

    def locked(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file).endswith("a.py"):
            refused.append(str(file))
            raise PermissionError("locked")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(single_agent, "open", locked, raising=False)
    assert "UI QUALITY BAR" in _block(tmp_path)
    assert refused
