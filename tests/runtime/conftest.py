"""Fixtures that point the native runner client at the fake ceforeemu-runner.

tests/fixtures/fake_ceforeemu_runner.py speaks the runner's JSON-lines
protocol; FAKE_RUNNER_* environment variables pick its behaviour.
"""

import sys
from pathlib import Path

import pytest

FAKE_RUNNER = (
    Path(__file__).resolve().parent.parent / "fixtures" / "fake_ceforeemu_runner.py"
)


@pytest.fixture
def runner_bin(tmp_path):
    """An executable that runs the fake runner under this interpreter."""
    path = tmp_path / "ceforeemu-runner"
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_RUNNER}" "$@"\n')
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def journal(tmp_path, monkeypatch):
    """File the fake runner appends "recv/done <id> <node>" lines to."""
    path = tmp_path / "journal.txt"
    monkeypatch.setenv("FAKE_RUNNER_JOURNAL", str(path))
    return path


@pytest.fixture
def requests_file(tmp_path, monkeypatch):
    """File the fake runner appends every request line to, as received."""
    path = tmp_path / "requests.jsonl"
    monkeypatch.setenv("FAKE_RUNNER_REQUESTS", str(path))
    return path
