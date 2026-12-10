from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

_MAX_FILE_BYTES = 64 * 1024  # 64 KB cap per file


@dataclass
class ProjectContext:
    project_path: Path
    claude_md: str
    architecture_md: str
    readme_md: str
    memory_md: str
    extra: dict[str, str] = field(default_factory=dict)

    def render(self) -> str:
        """Return a single prompt-ready string with all context sections."""
        parts: list[str] = []
        if self.claude_md:
            parts.append(f"# CLAUDE.md\n{self.claude_md}")
        if self.architecture_md:
            parts.append(f"# ARCHITECTURE.md\n{self.architecture_md}")
        if self.readme_md:
            parts.append(f"# README.md\n{self.readme_md}")
        if self.memory_md:
            parts.append(f"# MEMORY.md\n{self.memory_md}")
        for name, content in self.extra.items():
            parts.append(f"# {name}\n{content}")
        return "\n\n---\n\n".join(parts)

    def __bool__(self) -> bool:
        return bool(self.claude_md or self.architecture_md or self.readme_md)


#: The context file an agent CLI discovers for itself, from the directory the
#: session runs in.
CONTEXT_MD = "CLAUDE.md"

#: Providers whose CLI loads that file itself. For them, putting it in the
#: prompt as well sends the project's instructions twice — once as memory the
#: CLI loaded, once as "orientation" — and the orientation block is the one
#: with a token budget, so the duplicate crowds out the rest of the context.
#: Every other provider is handed a prompt and nothing else, so it still needs
#: the file's content.
_CONTEXT_MD_PROVIDERS = frozenset({"claude_cli"})


def cli_loads_context_md(provider: str, work_dir: str | Path) -> bool:
    """Will the session's own CLI load the project's CLAUDE.md from ``work_dir``?

    False when the file is not there — the CLI cannot discover what is absent,
    so eng-crew must inject whatever it loaded itself (a project may have its
    CLAUDE.md configured elsewhere).
    """
    if str(provider) not in _CONTEXT_MD_PROVIDERS:
        return False
    try:
        return (Path(work_dir).expanduser() / CONTEXT_MD).is_file()
    except OSError:
        return False


def prompt_context(
    ctx: ProjectContext, work_dir: str | Path, provider: str = "claude_cli"
) -> str:
    """The context block for the prompt: everything ``ctx`` holds, minus the
    CLAUDE.md the session's CLI will load itself from ``work_dir``."""
    if cli_loads_context_md(provider, work_dir):
        ctx = replace(ctx, claude_md="")
    return ctx.render()


def _read_file(path: Path, max_bytes: int = _MAX_FILE_BYTES) -> str:
    if not path.exists():
        return ""
    try:
        return path.read_bytes()[:max_bytes].decode("utf-8", errors="replace")
    except OSError:
        return ""


def resolve_context_md_path(project_path: str | Path, claude_md_path: str | None = None) -> str:
    """Return CLAUDE.md path for a project, falling back to project_path/CLAUDE.md."""
    if claude_md_path:
        return claude_md_path
    return str(Path(project_path).expanduser().resolve() / "CLAUDE.md")


def load_project_context(
    project_path: str | Path,
    extra_files: Optional[list[str]] = None,
) -> ProjectContext:
    """Load CLAUDE.md, ARCHITECTURE.md, README.md, and MEMORY.md from project_path."""
    root = Path(project_path).expanduser().resolve()
    extra: dict[str, str] = {}
    if extra_files:
        for name in extra_files:
            content = _read_file(root / name)
            if content:
                extra[name] = content
    return ProjectContext(
        project_path=root,
        claude_md=_read_file(root / "CLAUDE.md"),
        architecture_md=_read_file(root / "ARCHITECTURE.md"),
        readme_md=_read_file(root / "README.md"),
        memory_md=_read_file(root / ".eng-crew" / "MEMORY.md"),
        extra=extra,
    )
