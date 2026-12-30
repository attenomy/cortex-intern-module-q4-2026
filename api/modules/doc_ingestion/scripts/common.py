"""Shared helpers for the CTX-005 measurement scripts."""

import hashlib
import platform
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "api"))  # so `modules.doc_ingestion` imports like it does in the tests

DOC_CHARS = 8_000  # one request carries a page of text, about 2,000 tokens


def load_corpus() -> str:
    """Real English text from the repo docs. api/ is left out so the numbers do not move when this module changes."""
    names = ["README.md", "ISSUES.md", "CONTRIBUTING.md", "AGENTS.md", "ASSIGNMENTS.md"]
    paths = [REPO / n for n in names] + sorted((REPO / ".github" / "issues").glob("*.md")) + sorted((REPO / "docs").rglob("*.md"))
    return "\n\n".join(p.read_text(encoding="utf-8") for p in paths if p.is_file())


def documents(corpus: str, count: int, chars: int = DOC_CHARS) -> list[str]:
    """count documents of `chars` characters, cut at different offsets so they are not all the same."""
    step = max(1, (len(corpus) - chars) // max(count, 1))
    return [corpus[i * step : i * step + chars] for i in range(count)]


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q / 100 * (len(ordered) - 1))))]


def environment(corpus: str) -> str:
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    import os

    return (
        f"- Python {platform.python_version()} on {platform.system()} {platform.release()}, {os.cpu_count()} CPU threads visible\n"
        f"- Code under test: commit {commit} plus the working tree\n"
        f"- Corpus: {len(corpus):,} characters of repo documentation, SHA-256 {hashlib.sha256(corpus.encode()).hexdigest()[:16]}\n"
        f"- One request document: {DOC_CHARS:,} characters (about 2,000 tokens)"
    )
