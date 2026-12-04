"""The one place the factory starts a command."""

import subprocess
from pathlib import Path


def run(*command: str, cwd: Path | None = None) -> str:
    """Run a command and return its output, or raise with what it printed."""
    result = subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"{' '.join(command[:3])} failed: {detail}")
    return result.stdout.strip()
