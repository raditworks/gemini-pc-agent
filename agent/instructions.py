from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MAX_AGENTS_CHARS = 24_000


@dataclass
class LoadedInstructions:
    text: str
    sources: list[str]


def load_agents_instructions(
    app_dir: Path,
    work_dir: Path,
    max_chars_per_file: int = MAX_AGENTS_CHARS,
) -> LoadedInstructions:
    candidates = [
        ("app_default", Path(app_dir) / "AGENTS.md"),
        ("global_home", Path.home() / ".pc-agent" / "AGENTS.md"),
        ("workspace", Path(work_dir) / "AGENTS.md"),
    ]

    seen: set[Path] = set()
    blocks: list[str] = []
    sources: list[str] = []

    for label, path in candidates:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            continue

        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)

        content = resolved.read_text(encoding="utf-8", errors="replace").strip()
        if not content:
            continue

        if len(content) > max_chars_per_file:
            content = content[:max_chars_per_file].rstrip() + "\n... [truncated]"

        sources.append(f"{label}:{resolved}")
        blocks.append(f"[AGENTS.md - {label}]\n{content}")

    return LoadedInstructions(text="\n\n".join(blocks), sources=sources)