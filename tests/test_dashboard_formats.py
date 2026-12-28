"""Readable numbers on every dashboard page.

Money, durations, counts, percentages and dates are formatted by one module,
``eng_crew/dashboard/frontend/src/format.ts``. It is run here in Node, which
reads TypeScript directly, so the formats are tested as behaviour. That each
page uses the module, and that the committed bundle carries it, is read from
the source, like the run page's tests.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

DASHBOARD = Path(__file__).resolve().parents[1] / "eng_crew/dashboard"
SRC = DASHBOARD / "frontend/src"
FORMAT_TS = SRC / "format.ts"
STATIC = DASHBOARD / "static"

NA = "Not available"

_SCRIPT = """
const format = await import(process.argv[1])
const calls = JSON.parse(process.argv[2])
const out = calls.map(([name, args]) => format[name](...args))
process.stdout.write(JSON.stringify(out))
"""


def _run(calls: list[tuple[str, list[Any]]], tz: str = "UTC") -> list[str]:
    """Call formatters in Node, in the time zone ``tz``.

    JSON has no undefined, NaN or Infinity, so a missing value is sent as null.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is not installed")
    assert FORMAT_TS.is_file(), "the shared format module does not exist"
    done = subprocess.run(
        [node, "--experimental-strip-types", "--no-warnings", "--input-type=module",
         "-e", _SCRIPT, FORMAT_TS.as_uri(), json.dumps(calls)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "TZ": tz},
    )
    if "bad option" in done.stderr:
        pytest.skip("this Node cannot read TypeScript")
    assert done.returncode == 0, done.stderr
    # Intl puts a narrow or non-breaking space before AM and PM.
    return [re.sub(r"\s", " ", value) for value in json.loads(done.stdout)]


def _each(name: str, values: list[Any], tz: str = "UTC") -> list[str]:
    return _run([(name, [value]) for value in values], tz)


# ── Money ────────────────────────────────────────────────────────────────────

def test_a_cost_has_a_dollar_sign_separators_and_two_decimals() -> None:
    assert _each("money", [1.26, 1234.5, 20, 1234567.891]) == [
        "$1.26", "$1,234.50", "$20.00", "$1,234,567.89"]


def test_a_cost_below_one_cent_says_so() -> None:
    assert _each("money", [0.0042, 0.0000001, 0.01]) == ["<$0.01", "<$0.01", "$0.01"]


def test_zero_cost_is_zero_and_unknown_cost_is_not_available() -> None:
    assert _each("money", [0, None]) == ["$0.00", NA]
    assert _run([("money", [])]) == [NA]


# ── Durations ────────────────────────────────────────────────────────────────

def test_a_duration_shows_in_readable_units() -> None:
    assert _each("duration", [45, 276, 7500, 59.7, 3599.6, 86399]) == [
        "45s", "4m 36s", "2h 5m", "1m 0s", "1h 0m", "1d 0h"]


def test_a_duration_that_is_zero_missing_tiny_or_huge() -> None:
    assert _each("duration", [0, None, -5, 0.35, 0.0001, 90061, 86_400_000]) == [
        "0s", NA, NA, "350ms", "<1ms", "1d 1h", "1,000d 0h"]


# ── Counts, decimals and percentages ─────────────────────────────────────────

def test_a_count_has_thousands_separators() -> None:
    assert _each("count", [0, 999, 1000, 1234567, None]) == [
        "0", "999", "1,000", "1,234,567", NA]


def test_a_counted_noun_agrees_with_its_count() -> None:
    assert _run([("counted", [1, "run"]), ("counted", [0, "run"]),
                 ("counted", [1500, "run"])]) == ["1 run", "0 runs", "1,500 runs"]


def test_a_decimal_has_separators_and_at_most_two_places() -> None:
    assert _each("decimal", [0, 1.5, 1234.5678, 0.001, None]) == [
        "0", "1.5", "1,234.57", "<0.01", NA]


def test_a_percentage() -> None:
    assert _each("percent", [0, 0.004, 0.87, 0.999, 1, 25, None]) == [
        "0%", "<1%", "87%", ">99%", "100%", "2,500%", NA]


# ── Dates and times ──────────────────────────────────────────────────────────

def test_a_time_shows_in_the_local_time_of_the_user() -> None:
    stamp = "2026-12-27T21:04:05Z"
    assert _each("dateTime", [stamp]) == ["Dec 27, 2026, 9:04 PM"]
    assert _each("dateTime", [stamp], tz="America/Chicago") == ["Dec 27, 2026, 3:04 PM"]
    # A stamp stored with no zone is UTC, not the browser's own time.
    assert _each("dateTime", ["2026-12-27 21:04:05"], tz="America/Chicago") == [
        "Dec 27, 2026, 3:04 PM"]


def test_a_time_that_is_missing_unreadable_old_or_far_off() -> None:
    assert _each("dateTime", [None, "", "not a date", "1970-01-01T00:00:00Z",
                              "9999-12-31T00:00:00+00:00"]) == [
        NA, NA, NA, "Jan 1, 1970, 12:00 AM", "Dec 31, 9999, 12:00 AM"]
    assert _run([("dateTime", [None, "Not started"])]) == ["Not started"]


# ── Numbers and times inside the server's sentences ──────────────────────────

def test_amounts_and_iso_times_inside_a_sentence_are_made_readable() -> None:
    assert _each("prose", [
        "budget changed from $20.00 to $1500.00",
        "spent $1234.5678, then $0.0030.",
        "reached $1,234.50 of $2000, then stopped",
        "paused until 2026-12-12T01:10:00-06:00",
        "branch ai-team/20261227-185923, run $1 $HOME",
        None,
    ]) == [
        "budget changed from $20.00 to $1,500.00",
        "spent $1,234.57, then <$0.01.",
        "reached $1,234.50 of $2,000.00, then stopped",
        "paused until Dec 12, 2026, 7:10 AM",
        "branch ai-team/20261227-185923, run $1 $HOME",
        "",
    ]


# ── Every page uses the one module ───────────────────────────────────────────

def _sources() -> dict[str, str]:
    return {
        p.relative_to(SRC).as_posix(): p.read_text(encoding="utf-8")
        for p in SRC.rglob("*.ts*") if p != FORMAT_TS
    }


@pytest.mark.parametrize("pattern", [
    r"\.toFixed\(",
    r"\.toLocale\w*String\(",
    r"\bIntl\.",
    r"new Date\([^)]",
    r"'\$'\s*\+|>\$\{|\$\$\{",               # a dollar sign put on by hand
    r"\{(?:\w+[?!]?\.)+(?:length|size)\}",   # a count printed as it is
    r"Math\.round\([^\n]*\)\s*\+\s*'%'|Math\.round\([^\n]*\)\}%`",
])
def test_no_page_has_its_own_format(pattern: str) -> None:
    found = [
        f"{name}: {line.strip()}"
        for name, text in _sources().items()
        for line in text.splitlines()
        # A CSS width is not something a person reads.
        if re.search(pattern, re.sub(r"width: [^}]*\}", "", line))
    ]
    assert not found, "\n".join(found)


@pytest.mark.parametrize("name", [
    "components/ApprovalBanner.tsx", "components/ApprovalModal.tsx",
    "components/Layout.tsx", "components/OutputViewer.tsx",
    "components/ProjectCard.tsx", "components/RunsTable.tsx",
    "components/SubtaskReviewBanner.tsx", "components/TechnicalDetails.tsx",
    "components/WaitingOnYou.tsx", "pages/Activity.tsx", "pages/Calibration.tsx",
    "pages/Console.tsx", "pages/Dashboard.tsx", "pages/Health.tsx",
    "pages/Intake.tsx", "pages/ProjectTasks.tsx", "pages/Projects.tsx",
    "pages/Review.tsx", "pages/RunDetail.tsx",
])
def test_each_page_that_shows_a_number_uses_the_shared_module(name: str) -> None:
    assert re.search(r"from '\.\./format'", _sources()[name]), name


# ── Columns of numbers ───────────────────────────────────────────────────────

def _cells(text: str, tag: str) -> list[str]:
    return re.findall(rf"<{tag}\b[^>]*?className=(?:'[^']*'|\{{[^}}]*\}})[^>]*>", text)


@pytest.mark.parametrize("name,columns", [
    ("components/RunsTable.tsx", 3),   # number, duration, cost
    ("pages/Calibration.tsx", 3),      # pass rate, cost, mean turns
])
def test_number_columns_align_right_with_equal_width_digits(name: str, columns: int) -> None:
    text = _sources()[name]
    heads = [c for c in _cells(text, "th") if "text-right" in c]
    cells = [c for c in _cells(text, "td") if "text-right" in c]
    assert len(heads) == columns
    assert len(cells) == columns
    assert all("tabular-nums" in c for c in cells), cells


@pytest.mark.parametrize("name", ["pages/Health.tsx", "pages/RunDetail.tsx"])
def test_number_columns_in_rows_use_equal_width_digits(name: str) -> None:
    text = _sources()[name]
    aligned = re.findall(r"<span className='[^']*\btext-right\b[^']*'", text)
    assert aligned
    assert all("tabular-nums" in span for span in aligned), aligned


# ── The committed bundle ─────────────────────────────────────────────────────

def test_the_committed_bundle_contains_the_change() -> None:
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    names = re.findall(r"/assets/(index-[\w-]+\.js)", index)
    assert len(names) == 1
    bundle = (STATIC / "assets" / names[0]).read_text(encoding="utf-8")
    for marker in ("Not available", "<1ms", "<1%", ">99%"):
        assert marker in bundle, marker
    assert ".toFixed(4)" not in bundle
    assert ".toFixed(3)" not in bundle
