"""Publish complete grading artifacts without treating old output as input."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


def result_directory(folder):
    base = Path("agent_results").resolve()
    path = (base / folder).resolve()
    if base not in path.parents or Path(folder).is_absolute() or ".." in Path(folder).parts:
        raise ValueError("Use a result folder under agent_results")
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def atomic_output(path):
    """Only publish a report or mart after its writer completes."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
    try:
        yield pending
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
