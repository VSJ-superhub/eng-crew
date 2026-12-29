"""Offline test: can a file map name the files a ticket will change?

Before eng-crew hands a builder a "files that matter for this ticket" map, the
map has to be right. A wrong map sends the agent to the wrong files, which is
worse than no map. This script measures that on real history, read-only.

Ground truth
    Every merged eng-crew build is a commit whose subject starts with
    "eng-crew:" and whose body carries the run's commit line
    (eng_crew/run_marker.py). The line names a run of tracking.db, which gives
    the ticket text (runs.task_text); the commit gives the files it changed.
    A commit another computer's eng-crew made is skipped, same run id or not.

No peeking
    Each method sees the repository as it was at the commit's parent, i.e.
    what the builder saw when it started. The history method sees only builds
    that landed before the one being scored.

What is scored
    Files the commit *modified* that already existed (a map can point at
    those). Test files, lock files, docs and generated files are left out.
    Files the commit added are counted and reported, never scored.

Methods
    content   BM25 over each file's text.
    symbols   BM25 over path parts plus the names a file defines
              (functions, classes, components, routes).
    history   Files changed by earlier builds whose ticket text is similar.
    hybrid    Reciprocal-rank fusion of the three.

Usage
    python scripts/eval_file_map.py                 # all projects, k=8
    python scripts/eval_file_map.py --k 5 --project x4barter --json out.json

The decision rule agreed for the file-map feature: build it only with a method
whose mean recall@k is at least 0.60.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from eng_crew import run_marker  # noqa: E402
from eng_crew.verify import is_test_path  # noqa: E402  (reuse the gate's rule)

DB = REPO / ".eng-crew" / "tracking.db"

CODE_EXTS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java",
    ".kt", ".swift", ".cpp", ".c", ".h", ".cs", ".rb", ".php", ".sh", ".ps1",
    ".sql", ".css", ".scss", ".html", ".vue", ".svelte", ".toml", ".yaml", ".yml",
}
IGNORE_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build",
    ".next", "target", ".eng-crew", ".mypy_cache", ".ruff_cache", "coverage",
    ".turbo", "vendor",
}
LOCK_NAMES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock",
    "poetry.lock", "uv.lock",
}
MAX_BYTES = 128 * 1024

STOPWORDS = set("""
the and for with that this from into when then than are was were has have had not
but all any can will each its it's our out use used make makes made add adds new
one two more most only also such them they their there here what which who how why
does should must would could may let get set via per now today stays keep keeps
true false none null self return import export const function class def let var
""".split())

_SPLIT_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*")

# Names a file defines, per language family. Loose on purpose: recall of
# names matters more here than parsing precision.
_SYMBOL_PATTERNS = [
    re.compile(r"^\s*(?:async\s+)?def\s+(\w+)", re.M),
    re.compile(r"^\s*class\s+(\w+)", re.M),
    re.compile(r"\bfunction\s+(\w+)"),
    re.compile(r"\b(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>"),
    re.compile(r"\bexport\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|interface|type|enum)\s+(\w+)"),
    re.compile(r"\b(?:interface|type|enum)\s+(\w+)"),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+(\w+)", re.M),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|mod)\s+(\w+)", re.M),
    re.compile(r"^\s*impl(?:<[^>]*>)?\s+(?:\w+\s+for\s+)?(\w+)", re.M),
    re.compile(r"""@\w+\.(?:get|post|put|patch|delete|route)\(\s*["']([^"']+)"""),
    re.compile(r"""\b(?:CREATE\s+(?:TABLE|VIEW|FUNCTION|POLICY|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?)([\w."]+)""", re.I),
]


# ---------------------------------------------------------------------------
# text
# ---------------------------------------------------------------------------

def _stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def tokens(text: str) -> list[str]:
    out = []
    for raw in _WORD.findall(text):
        for part in _SPLIT_CAMEL.split(raw):
            for p in part.split("_"):
                w = p.lower()
                if len(w) >= 3 and w not in STOPWORDS and not w.isdigit():
                    out.append(_stem(w))
    return out


def path_tokens(rel: str) -> list[str]:
    stem = rel.rsplit(".", 1)[0]
    return tokens(re.sub(r"[/\\.\-\[\]()]", " ", stem))


def symbols(text: str) -> list[str]:
    names = []
    for pat in _SYMBOL_PATTERNS:
        names.extend(pat.findall(text))
    return tokens(" ".join(n.replace("/", " ") for n in names))


class BM25:
    def __init__(self, docs: dict[str, list[str]], k1: float = 1.4, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = {d: Counter(t) for d, t in docs.items()}
        self.len = {d: len(t) for d, t in docs.items()}
        self.avg = (sum(self.len.values()) / len(self.len)) if self.len else 1.0
        df = Counter()
        for c in self.tf.values():
            df.update(c.keys())
        n = len(self.tf)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: list[str]) -> dict[str, float]:
        q = set(query)
        out = {}
        for d, tf in self.tf.items():
            s = 0.0
            dl = self.len[d] or 1
            for t in q:
                f = tf.get(t)
                if f:
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / self.avg))
            if s:
                out[d] = s
        return out


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

def git(repo: Path, *args: str, input: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args], input=input, capture_output=True, check=False
    ).stdout


def eligible(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    if any(p in IGNORE_DIRS for p in parts[:-1]):
        return False
    if name in LOCK_NAMES or name.endswith((".min.js", ".map", ".d.ts")):
        return False
    if "." + name.rsplit(".", 1)[-1].lower() not in CODE_EXTS:
        return False
    return not is_test_path(rel)


def tree_files(repo: Path, commit: str) -> dict[str, str]:
    """Every eligible file at ``commit``, path -> text."""
    listing = git(repo, "ls-tree", "-r", "-l", commit).decode("utf-8", "replace")
    wanted = []
    for line in listing.splitlines():
        meta, _, path = line.partition("\t")
        bits = meta.split()
        if len(bits) < 4 or bits[1] != "blob":
            continue
        size = int(bits[3]) if bits[3].isdigit() else 0
        if size <= MAX_BYTES and eligible(path):
            wanted.append((bits[2], path))
    if not wanted:
        return {}
    raw = git(repo, "cat-file", "--batch", input="".join(f"{sha}\n" for sha, _ in wanted).encode())
    files, pos = {}, 0
    for sha, path in wanted:
        nl = raw.index(b"\n", pos)
        header = raw[pos:nl].split()
        size = int(header[2]) if len(header) == 3 else 0
        body = raw[nl + 1 : nl + 1 + size]
        pos = nl + 1 + size + 1
        files[path] = body.decode("utf-8", "replace")
    return files


@dataclass
class Sample:
    project: str
    repo: Path
    run_id: int
    commit: str
    parent: str
    when: int
    task: str
    modified: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)


def collect(project_filter: str | None) -> list[Sample]:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    tasks = dict(con.execute("SELECT id, task_text FROM runs"))
    # Opened read-only, so a database from before markers has no such column.
    columns = [r[1] for r in con.execute("PRAGMA table_info(runs)")]
    markers = (dict(con.execute("SELECT id, commit_marker FROM runs"))
               if "commit_marker" in columns else {})
    projects = sorted({p for (p,) in con.execute("SELECT DISTINCT project_path FROM runs") if p})
    con.close()

    samples, seen = [], set()
    for proj in projects:
        repo = Path(proj)
        if project_filter and project_filter.lower() not in proj.lower():
            continue
        if not (repo / ".git").exists():
            continue
        top = git(repo, "rev-parse", "--show-toplevel").decode().strip()
        if not top or Path(top).resolve() != repo.resolve():
            continue  # a sub-folder of another repo; its builds are counted there
        log = git(repo, "log", "--all", "--no-merges", "--grep=^eng-crew:",
                  "--format=%H%x00%P%x00%ct%x00%b%x01").decode("utf-8", "replace")
        for entry in log.split("\x01"):
            bits = entry.strip("\n").split("\x00")
            if len(bits) < 4:
                continue
            sha, parents, ct, body = bits
            m = re.search(r"^Run (\d+)", body, re.M)
            if not m or not parents or " " in parents.strip():
                continue
            rid = int(m.group(1))
            if rid in seen or not tasks.get(rid):
                continue
            if not run_marker.matches(body, rid, markers.get(rid) or ""):
                continue
            seen.add(rid)
            s = Sample(repo.resolve().name, repo, rid, sha, parents.strip(), int(ct), tasks[rid])
            status = git(repo, "diff-tree", "--no-commit-id", "-r", "--name-status", s.parent, sha)
            for line in status.decode("utf-8", "replace").splitlines():
                st, _, path = line.partition("\t")
                path = path.split("\t")[-1]
                if not eligible(path):
                    continue
                (s.modified if st.startswith("M") else s.added if st.startswith("A") else []).append(path)
            if s.modified:
                samples.append(s)
    samples.sort(key=lambda s: s.when)
    return samples


# ---------------------------------------------------------------------------
# methods
# ---------------------------------------------------------------------------

def rank(scores: dict[str, float], k: int) -> list[str]:
    return [p for p, _ in sorted(scores.items(), key=lambda kv: -kv[1])[:k]]


def method_history(s: Sample, past: list[Sample], existing: set[str]) -> dict[str, float]:
    prior = [p for p in past if p.repo == s.repo and p.when < s.when]
    if not prior:
        return {}
    bm = BM25({str(i): tokens(p.task) for i, p in enumerate(prior)})
    sims = bm.scores(tokens(s.task))
    out: dict[str, float] = defaultdict(float)
    for i, sim in sims.items():
        for f in prior[int(i)].modified + prior[int(i)].added:
            if f in existing:
                out[f] += sim
    return out


def method_named(task: str, files: dict[str, str]) -> dict[str, float]:
    """Baseline: files the ticket text names outright, by path or file name.

    What the builder already knows without any map. A method is only worth
    shipping for what it finds beyond this.
    """
    text = task.replace(chr(92), "/").lower()
    out = {}
    for p in files:
        name = p.rsplit("/", 1)[-1].lower()
        if p.lower() in text:
            out[p] = 2.0
        elif len(name) >= 6 and re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w-])", text):
            out[p] = 1.0
    return out


def fuse(rankings: list[list[str]], k0: int = 60) -> dict[str, float]:
    out: dict[str, float] = defaultdict(float)
    for r in rankings:
        for i, p in enumerate(r):
            out[p] += 1.0 / (k0 + i + 1)
    return out


METHODS = ("named", "content", "symbols", "history", "hybrid")


def evaluate(samples: list[Sample], k: int) -> list[dict]:
    rows = []
    for n, s in enumerate(samples, 1):
        files = tree_files(s.repo, s.parent)
        truth = [f for f in s.modified if f in files]
        if not truth:
            continue
        q = tokens(s.task)
        content = BM25({p: tokens(t) for p, t in files.items()}).scores(q)
        sym = BM25({p: path_tokens(p) * 2 + symbols(t) for p, t in files.items()}).scores(q)
        hist = method_history(s, samples, set(files))
        deep = 50
        ranked = {
            "named": rank(method_named(s.task, files), k),
            "content": rank(content, k),
            "symbols": rank(sym, k),
            "history": rank(hist, k),
        }
        ranked["hybrid"] = rank(fuse([rank(content, deep), rank(sym, deep), rank(hist, deep)]), k)
        row = {"project": s.project, "run_id": s.run_id, "commit": s.commit[:9],
               "truth": truth, "added": len(s.added), "files_in_repo": len(files)}
        named = set(method_named(s.task, files))
        unnamed = [f for f in truth if f not in named]
        row["unnamed"] = len(unnamed)
        for m in METHODS:
            hit = len(set(ranked[m]) & set(truth))
            new = len(set(ranked[m]) & set(unnamed))
            row[m] = {"recall": hit / len(truth), "hit": hit > 0, "top": ranked[m],
                      "new_recall": (new / len(unnamed)) if unnamed else None}
        rows.append(row)
        print(f"  [{n}/{len(samples)}] {s.project} run {s.run_id}: "
              + " ".join(f"{m}={row[m]['recall']:.2f}" for m in METHODS), file=sys.stderr)
    return rows


def report(rows: list[dict], k: int) -> None:
    if not rows:
        print("no samples")
        return
    print(f"\nSamples: {len(rows)} merged builds; scored on modified existing files; k={k}")
    print(f"Files added by those builds (not scored): {sum(r['added'] for r in rows)}\n")
    groups = defaultdict(list)
    for r in rows:
        groups[r["project"]].append(r)
    header = f"{'project':24} {'n':>4} " + " ".join(f"{m + ' R@k':>12} {'hit':>5}" for m in METHODS)
    print(header)
    print("-" * len(header))
    for name, rs in sorted(groups.items()) + [("ALL", rows)]:
        cells = []
        for m in METHODS:
            rec = sum(r[m]["recall"] for r in rs) / len(rs)
            hit = sum(r[m]["hit"] for r in rs) / len(rs)
            cells.append(f"{rec:12.2f} {hit:5.0%}")
        print(f"{name:24} {len(rs):4} " + " ".join(cells))
    print("\nFiles the ticket did NOT name (what a map would add):")
    has = [r for r in rows if r["unnamed"]]
    print(f"  samples with such files: {len(has)}/{len(rows)}; such files: {sum(r['unnamed'] for r in rows)}"
          f" of {sum(len(r['truth']) for r in rows)}")
    for m in METHODS[1:]:
        if has:
            print(f"  {m:8} recall on them: {sum(r[m]['new_recall'] for r in has) / len(has):.2f}")
    best = max(METHODS, key=lambda m: sum(r[m]["recall"] for r in rows))
    best_rec = sum(r[best]["recall"] for r in rows) / len(rows)
    verdict = "PASSES" if best_rec >= 0.60 else "does NOT pass"
    print(f"\nBest method: {best} (mean recall@{k} {best_rec:.2f}) -> {verdict} the 0.60 gate.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--k", type=int, default=8, help="files in the map (default 8)")
    ap.add_argument("--project", help="only projects whose path contains this")
    ap.add_argument("--json", help="write per-sample results to this file")
    args = ap.parse_args()

    samples = collect(args.project)
    print(f"collected {len(samples)} samples", file=sys.stderr)
    rows = evaluate(samples, args.k)
    report(rows, args.k)
    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
