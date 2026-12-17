"""Common path constants."""

import os
import shutil
from pathlib import Path
from typing import Any, cast

from .artifacts import experiment_dir_name

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
TEMPLATE_ROOT = ROOT_DIR / "config" / "templates"


def resolve_run_dir(args: Any) -> Path:
    """Resolve and create the experiment output directory.

    Args:
        args: Parsed arguments with optional num, seed, output_dir,
              and timestamp attributes.

    Returns:
        Path to the run directory. Returns current directory (".")
        when neither num nor output_dir is specified.
    """
    num = getattr(args, "num", None)
    output_dir = getattr(args, "output_dir", None)

    if num is None and not output_dir:
        return Path(".")

    base = output_dir or "logs"
    dir_name = experiment_dir_name(
        num,
        getattr(args, "seed", None),
        timestamp=getattr(args, "timestamp", False),
    )

    run_dir = Path(base) / dir_name
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def resolve_executable(value: str) -> str | None:
    """Turn a configured program into an absolute path, as the shell would find it.

    A value with a ``/`` is a path, taken relative to the directory the run
    was started from; a bare name is looked up on ``PATH``. Returns None for a
    bare name ``PATH`` does not have. Whether a path names an existing file is
    left to the first exec, which reports it.

    2026-12-08 review fix: host commands run with ``cwd`` set to the run
    directory, so a relative binary path kept as given resolved against the
    wrong directory and every daemon start failed. Resolving once, where the
    config is read, fixes every later exec.
    """
    if "/" in value:
        return os.path.abspath(value)
    found = shutil.which(value)
    return os.path.abspath(found) if found is not None else None


def ensure_within_run_dir(run_dir: Path, target: Path) -> Path:
    """Validate that target is inside run_dir and return absolute path.

    Args:
        run_dir: Root output directory.
        target: Target path to validate.

    Returns:
        Absolute resolved path.

    Raises:
        ValueError: If target is outside run_dir.
    """
    root = run_dir.resolve()
    resolved = target.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"path escapes run directory: {target}")
    return resolved


def resolve_run_path(
    run_dir: Path,
    raw_path: str | Path | None,
    default_name: str | None = None,
) -> Path:
    """Resolve a path under run_dir and create parent directories.

    Args:
        run_dir: Root output directory.
        raw_path: User-provided path.
        default_name: Fallback relative name when raw_path is empty.

    Returns:
        Absolute path under run_dir.

    Raises:
        ValueError: If path is outside run_dir or no path can be resolved.
    """
    if raw_path in (None, ""):
        if not default_name:
            raise ValueError("path is required")
        rel = Path(default_name)
    else:
        # 上の `raw_path in (None, "")` は membership 判定のため mypy の
        # narrowing が効かない。else 側は非 None が保証済みの identity cast。
        rel = Path(cast(str | Path, raw_path))

    root = run_dir.resolve()
    if rel.is_absolute():
        resolved = ensure_within_run_dir(root, rel)
    else:
        resolved = ensure_within_run_dir(root, root / rel)

    resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved
