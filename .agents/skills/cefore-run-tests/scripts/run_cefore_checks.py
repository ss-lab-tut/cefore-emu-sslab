#!/usr/bin/env python3
"""Run the full unit pytest suite and minimal disaster smoke checks."""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

PYTEST_TARGETS = ("tests",)
SMOKE_CONFIGS = (
    "min_putget",
    "min_putget_class_a",
    "min_pubsub",
    "min_pubsub_verify",
    "min_empty",
    "min_mixed",
    "min_event_putget",
    "min_event_pubsub",
    "min_failure",
    "min_event_link",
    "min_explicit_line",
    "min_prefix_routes",
    "min_monitoring",
    "min_ccninfo",
    "min_compute",
    "min_host_apps",
    "min_host_app_restart",
    "connect",
)


@dataclass(frozen=True)
class SmokeCase:
    """Single smoke test configuration.

    ``kind`` selects how the case is run and validated:
    - ``"disaster"``: ``python -m src disaster --config <config_relpath> --no-cli``
      writing a ``results.json`` that is then validated against the
      declarative ``expect`` spec (see ``validate_results``).
    - ``"connect"``: the ConnectScenario path (ceforeemu-connect), which has no
      ``--results-json`` and produces no results.json; validated by exit 0 plus
      the topology PNG that proves the configure stage completed.
    """

    name: str
    kind: str = "disaster"
    config_relpath: str | None = None
    expect: dict | None = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the full unit pytest suite and minimal disaster smoke configs."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="repository root (default: current directory)",
    )
    parser.add_argument(
        "--configs",
        nargs="+",
        choices=SMOKE_CONFIGS,
        default=list(SMOKE_CONFIGS),
        help="smoke configs to execute",
    )
    parser.add_argument(
        "--output-base",
        type=Path,
        default=None,
        help="base directory for smoke artifacts (default: /tmp/cefore-run-tests/<timestamp>)",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=180,
        help="per-config timeout for disaster smoke runs",
    )
    parser.add_argument(
        "--skip-pytest",
        action="store_true",
        help="skip pytest phase",
    )
    parser.add_argument(
        "--skip-smoke",
        action="store_true",
        help="skip config-driven smoke phase",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="remove smoke artifact directories after a fully successful run",
    )
    parser.add_argument(
        "--ceforeemu-net",
        type=Path,
        default=None,
        metavar="PATH",
        help="run every smoke case on this ceforeemu-net binary instead of Mininet",
    )
    parser.add_argument(
        "--native-content-runner",
        type=Path,
        default=None,
        metavar="PATH",
        help="run the disaster cases' content events on this ceforeemu-runner binary",
    )
    parser.add_argument(
        "--tmpdir",
        type=Path,
        default=None,
        help="temporary directory for subprocesses (default: <output-base>/_tmp)",
    )
    return parser.parse_args()


def find_repo_root(start: Path) -> Path:
    """Find the repository root by walking upward."""
    for candidate in (start.resolve(), *start.resolve().parents):
        if (
            (candidate / "pyproject.toml").is_file()
            and (candidate / "src").is_dir()
            and (candidate / "config" / "examples" / "min_putget.yaml").is_file()
        ):
            return candidate
    raise FileNotFoundError(
        f"Could not locate repo root from {start}. Pass --repo-root explicitly."
    )


def ensure_exists(path: Path, label: str) -> None:
    """Require a file or directory to exist."""
    if not path.exists():
        raise FileNotFoundError(f"Missing {label}: {path}")


def venv_python(repo_root: Path) -> Path:
    """Return the repository venv interpreter."""
    interpreter = repo_root / ".venv" / "bin" / "python3"
    ensure_exists(interpreter, "repo venv interpreter")
    return interpreter


def default_output_base() -> Path:
    """Create a timestamped output base under $TMPDIR (fallback /tmp)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base_root = Path(os.environ.get("TMPDIR") or "/tmp")
    return base_root / "cefore-run-tests" / stamp


def command_env(tmp_dir: Path) -> dict[str, str]:
    """Build a subprocess environment with an explicit temp directory."""
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_dir)
    return env


def run_command(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    """Run a command and raise on failure."""
    print(f"$ {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=cwd, check=False, env=env)
    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed with exit code {result.returncode}: {' '.join(cmd)}"
        )


def run_pytest_phase(repo_root: Path, python_bin: Path, tmp_dir: Path) -> None:
    """Run the full unit suite (root/env-gated tests skip themselves)."""
    cmd = [
        str(python_bin),
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-ra",
        *PYTEST_TARGETS,
    ]
    run_command(cmd, repo_root, env=command_env(tmp_dir))


def require_smoke_prereqs(repo_root: Path) -> None:
    """Check prerequisites for the smoke phase."""
    ensure_exists(repo_root / "sample-putfile", "sample put file")

    sudo_check = subprocess.run(
        ["sudo", "-n", "true"],
        cwd=repo_root,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if sudo_check.returncode != 0:
        raise RuntimeError("Smoke phase requires passwordless sudo (`sudo -n`).")


def net_down(repo_root: Path, ceforeemu_net: Path) -> None:
    """Best-effort `ceforeemu-net down` after a smoke case.

    The scenario's own teardown already runs it; this covers a case that
    `timeout` killed before teardown, so the next case's `up` starts clean.
    """
    # 2026-12-08 review fix: a bare `down` names ceforeemu-net's default
    # experiment, not the one CeforeEmu builds (EXPERIMENT in
    # src/runtime/ceforeemu_net.py), so it removed nothing.
    argv = ["sudo", "-n", str(ceforeemu_net), "down", "--experiment", "ceforeemu"]
    print(f"$ {' '.join(argv)}")
    result = subprocess.run(
        argv,
        cwd=repo_root,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        print(f"[WARN] best-effort ceforeemu-net down failed with exit code {result.returncode}")


def mn_cleanup(repo_root: Path) -> None:
    """Best-effort Mininet cleanup via `sudo -n mn -c`."""
    print("$ sudo -n mn -c")
    result = subprocess.run(
        ["sudo", "-n", "mn", "-c"],
        cwd=repo_root,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        print(
            f"[WARN] best-effort Mininet cleanup failed with exit code {result.returncode}"
        )


# Verdict Factor expectations shared by several configs. Values: True means
# the Factor must be truthy on every row of that op_type; "falsy" means it
# must stay false/null; "out_file_contains" substring-matches the artifact.
GET_FACTORS = {"has_completed_log": True, "has_output_file": True}
SUB_FACTORS = {
    "has_output_file": True,
    "has_completed_log": "falsy",
    "out_file_contains": "RNP0x",
}

PUTGET_EXPECT = {
    "min_rows": 1,
    "all_success": True,
    "require_op_types": ("get",),
    "op_factors": {"get": GET_FACTORS},
}
PUBSUB_EXPECT = {
    "min_rows": 1,
    "all_success": True,
    "require_op_types": ("sub",),
    "op_factors": {"sub": SUB_FACTORS},
}


def build_smoke_cases() -> list[SmokeCase]:
    """Return the known smoke configs with their expected-outcome specs."""
    return [
        SmokeCase(
            "min_putget",
            config_relpath="config/examples/min_putget.yaml",
            expect={**PUTGET_EXPECT, "summarizer_min_rows": 2},
        ),
        SmokeCase(
            # Same as min_putget but on a Class A (10.0.0.0/16) network, where
            # get must actually receive content end-to-end. Functional
            # regression guard for the ifconfig classful-default-netmask bug
            # (bare 10.x → /8) that broke get; success here means the kernel
            # got a working per-link netmask, not asserted directly.
            "min_putget_class_a",
            config_relpath="config/examples/min_putget_class_a.yaml",
            expect=PUTGET_EXPECT,
        ),
        SmokeCase(
            "min_pubsub",
            config_relpath="config/examples/min_pubsub.yaml",
            expect=PUBSUB_EXPECT,
        ),
        SmokeCase(
            "min_pubsub_verify",
            config_relpath="config/examples/min_pubsub_verify.yaml",
            expect={**PUBSUB_EXPECT, "summarizer_min_rows": 2},
        ),
        SmokeCase(
            "min_empty",
            config_relpath="config/examples/min_empty.yaml",
            expect={"empty": True},
        ),
        SmokeCase(
            "min_mixed",
            config_relpath="config/examples/min_mixed.yaml",
            expect={
                "min_rows": 1,
                "all_success": True,
                "require_op_types": ("get", "sub"),
                "op_factors": {
                    "get": {"has_completed_log": True},
                    "sub": {"has_output_file": True, "has_completed_log": "falsy"},
                },
            },
        ),
        SmokeCase(
            "min_event_putget",
            config_relpath="config/examples/min_event_putget.yaml",
            expect=PUTGET_EXPECT,
        ),
        SmokeCase(
            "min_event_pubsub",
            config_relpath="config/examples/min_event_pubsub.yaml",
            expect=PUBSUB_EXPECT,
        ),
        SmokeCase(
            "min_failure",
            config_relpath="config/examples/min_failure.yaml",
            expect={
                # Cycle evidence only: gets during a failure window may
                # legitimately fail, so content rows are not gated here.
                "min_rows": 1,
                "require_event_types": ("host_down", "host_up"),
                "all_events_success": True,
            },
        ),
        SmokeCase(
            "min_event_link",
            config_relpath="config/examples/min_event_link.yaml",
            expect={
                "min_rows": 1,
                "all_success": True,
                "require_op_types": ("get",),
                "require_event_types": ("link_down", "link_up"),
                "op_factors": {"get": GET_FACTORS},
            },
        ),
        SmokeCase(
            # 2026-10-22 review fix: unlike min_event_link (whose down/up
            # pair is off the get path by construction), this is a 3-host
            # line where link_down [1, 2] cuts the ONLY path from h0 to h2.
            # No "all_success": True here on purpose -- the whole point is
            # that the "during" get must fail. "during" and "after" are each
            # content no get ever touches before their own eval-phase get
            # (get_outcomes below), so neither the failure nor the
            # post-restore success can be explained away by a pre-cut
            # cache; "before" is deliberately warmed up ahead of its own
            # get and IS a cache hit by the time its eval get runs (h0 is a
            # cache node in this config), so its eval get proves nothing
            # about the network path -- see the config's own comment for
            # why that's safe for "before" specifically and for the
            # autotest seed/warmup/eval ordering this case depends on.
            "min_explicit_line",
            config_relpath="config/examples/min_explicit_line.yaml",
            expect={
                "min_rows": 1,
                "require_op_types": ("put", "get"),
                "require_event_types": ("link_down", "link_up"),
                "all_events_success": True,
                # Every put must succeed -- otherwise a failed "during" put
                # would make its get fail for an unrelated reason (no
                # content was ever published, not "the link was down") and
                # get_outcomes' during=False would pass for the wrong
                # reason.
                "op_factors": {"put": {"success": True}},
                "get_outcomes": {
                    "ccnx:/test/explicitline/before": True,
                    "ccnx:/test/explicitline/during": False,
                    "ccnx:/test/explicitline/after": True,
                },
            },
        ),
        SmokeCase(
            # prefix_routes: a static ccnx:/-prefix -> host route
            # announcement independent of put/pubsub_pub publishers (see
            # core.fib.compute_fib_for_uris' prefix_routes pass). The
            # put/get pair (same h2 -> h0 shape as min_putget) exists only
            # to make self.uri_publishers non-empty too, proving
            # prefix_routes still lands in the FIB alongside it. cefroute
            # add's own script.log line only proves a command was issued,
            # not that cefnetd installed it -- debug.artifacts: [fib_dump]
            # (config) + fib_dump's require/forbid (below) is the actual
            # evidence, read from each host's own cefstatus dump.
            "min_prefix_routes",
            config_relpath="config/examples/min_prefix_routes.yaml",
            expect={
                **PUTGET_EXPECT,
                "fib_dump": {
                    "require": {
                        "h0": ["ccnx:/test/prefixroutes/to-h2"],
                        "h1": [
                            "ccnx:/test/prefixroutes/to-h2",
                            "ccnx:/test/prefixroutes/to-h0",
                        ],
                        "h2": ["ccnx:/test/prefixroutes/to-h0"],
                    },
                    # Pass-1-only (unidirectional): the host a prefix routes
                    # to never gets a FIB entry for its own prefix.
                    "forbid": {
                        "h2": ["ccnx:/test/prefixroutes/to-h2"],
                        "h0": ["ccnx:/test/prefixroutes/to-h0"],
                    },
                },
            },
        ),
        SmokeCase(
            "min_monitoring",
            config_relpath="config/examples/min_monitoring.yaml",
            expect={
                "min_rows": 1,
                "all_success": True,
                "require_op_types": ("get",),
                "monitor_json": {"min_entries": 1},
            },
        ),
        SmokeCase(
            "min_ccninfo",
            config_relpath="config/examples/min_ccninfo.yaml",
            expect={
                "min_rows": 1,
                "all_success": True,
                "require_op_types": ("put", "get", "ccninfo"),
                "op_factors": {
                    "ccninfo": {
                        "reply_received": True,
                        "responder_matched": True,
                        "route_matched": True,
                    },
                },
                "monitor_json": {
                    "min_entries": 1,
                    "require_types": ("ccninfo",),
                    "value_checks": {
                        "ccninfo": {
                            "output.parsed.reply_received": True,
                            "output.timed_out": False,
                            # 2026-09-02: outcome now also requires
                            # returncode == 0 and not cancelled; a healthy
                            # live ccninfo must still stamp "ok".
                            "outcome": "ok",
                        },
                    },
                },
            },
        ),
        SmokeCase(
            # compute_call tri-state: autotest mode forbids bridges/ext, so
            # topology isolation (no external route at all) guarantees the
            # endpoint is unreachable — TEST-NET-3 just adds safety if a
            # route ever existed. The record must be skipped-no-result
            # (environment), never a plain failure.
            #
            # Deliberately no "all_success": the compute_call row is expected to
            # carry success == false. Harmonising this with min_ccninfo's
            # all_success=True would make the case assert the opposite of its
            # own premise.
            "min_compute",
            config_relpath="config/examples/min_compute.yaml",
            expect={
                "min_rows": 1,
                "require_event_types": ("compute_call",),
                "event_outcomes": {"compute_call": "skipped-no-result"},
            },
        ),
        SmokeCase(
            # host_apps: starts a per-host long-running process after
            # cefnetd/csmgrd and stops it before teardown; it writes no
            # content, so results.json stays empty like min_empty, but the
            # host_app_markers check below is what actually proves the
            # feature ran -- each host's own marker file must exist and all
            # three must share the same t0_ms (see HostAppFleet in
            # CONTEXT.md).
            "min_host_apps",
            config_relpath="config/examples/min_host_apps.yaml",
            expect={
                "empty": True,
                "host_app_markers": {"hosts": (0, 1, 2)},
            },
        ),
        SmokeCase(
            # host_app_restart: stops and restarts ONE host's host_apps
            # process mid-experiment (ReCefore's generic "an application on
            # host N crashes/restarts at time t" primitive). It writes no
            # content, so results.json carries only the restart event's own
            # outcome row -- the host_app_restart_markers check below is
            # what actually proves HostAppFleet.restart_host started a
            # second, distinct process rather than being a no-op.
            #
            # 2026-10-22: host_app_restart_logs exercises _life_log()'s
            # ".lifeN" suffixing (host_apps.py) against a REAL
            # CommandRunner.start() log redirection -- the config's
            # host_apps entry now also carries log: "{node_dir}/{node}.log"
            # (see min_host_app_restart.yaml) so this had unit coverage
            # only, never live, before.
            "min_host_app_restart",
            config_relpath="config/examples/min_host_app_restart.yaml",
            expect={
                "min_rows": 1,
                "require_event_types": ("host_app_restart",),
                "all_events_success": True,
                "host_app_restart_markers": {"lines": {0: 1, 1: 2, 2: 1}},
                "host_app_restart_logs": {"lives": {0: 1, 1: 2, 2: 1}},
            },
        ),
        SmokeCase("connect", kind="connect"),
    ]


def find_results_json(output_dir: Path) -> Path:
    """Locate the single results.json file produced by a smoke run."""
    matches = sorted(output_dir.rglob("results.json"))
    if not matches:
        raise FileNotFoundError(f"No results.json found under {output_dir}")
    if len(matches) > 1:
        raise RuntimeError(
            f"Expected one results.json under {output_dir}, found {len(matches)}"
        )
    return matches[0]


def load_results(results_path: Path) -> list[dict]:
    """Load the scenario results JSON."""
    return json.loads(results_path.read_text(encoding="utf-8"))


def _resolve_dotpath(obj, dotpath: str):
    """Resolve a dotted path like 'output.parsed.reply_received' on a dict."""
    for key in dotpath.split("."):
        if isinstance(obj, dict):
            obj = obj.get(key)
        else:
            return None
    return obj


def _fib_section_prefixes(fib_text: str) -> set[str]:
    """Return the URI prefixes cefstatus lists under its ``FIB :`` section.

    cefstatus prints each installed prefix on its own line ("  <uri>",
    two-space indent, no trailing slash -- see
    cef_frame_conversion_name_to_uri in cefore's cef_frame.c) directly
    under a "FIB : <count>" header, up to the next top-level header
    ("PIT(App) :"). Scoping to that span -- not a substring search of the
    whole dump -- matters because "FIB(App) :" (app-registered prefixes,
    same two-space-indent format) appears earlier in the same dump and
    would otherwise produce a false match.
    """
    prefixes: set[str] = set()
    in_fib_section = False
    for line in fib_text.splitlines():
        if line.startswith("FIB :"):
            in_fib_section = True
            continue
        if in_fib_section and line.startswith("PIT(App) :"):
            break
        if in_fib_section and line.startswith("  ") and not line.startswith("    "):
            prefixes.add(line.strip())
    return prefixes


def validate_results(
    case_name: str, data: list[dict], expect: dict, case_output_dir: Path
) -> None:
    """Validate results.json against a declarative expectation spec.

    Spec keys:
    - ``empty``: results must be exactly ``[]``.
    - ``min_rows``: minimum number of result rows.
    - ``all_success``: every row must have a truthy ``success``.
    - ``require_op_types``: at least one row per listed op_type.
    - ``op_factors``: per-op_type Verdict Factor requirements; ``True`` =
      truthy, ``"falsy"`` = must stay false/null, ``out_file_contains`` =
      substring of ``out_file``.
    - ``require_event_types``: at least one ``op_type == "event"`` record per
      listed event_type (scheduler / failure-cycle outcome records).
    - ``all_events_success``: every event record must have truthy ``success``.
    - ``event_outcomes``: per-event_type required ``outcome`` value; every
      event record of that type must carry exactly that tri-state outcome.
    - ``get_outcomes``: per-uri required ``success`` value for ``op_type ==
      "get"`` rows -- unlike ``all_success``, this lets a case assert that
      ONE uri's get must fail (e.g. during a link outage) while others must
      succeed, instead of only being able to require success across every
      row. At least one matching row must exist for each uri.
    - ``monitor_json``: a monitor.json with at least ``min_entries`` entries
      must exist under the case output directory.
    - ``summarizer_min_rows``: ceforeemu-log module-form stdout must produce at
      least this many canonical-parse CSV rows.
    - ``fib_dump``: ``{"require": {host: [prefix, ...]}, "forbid": {host:
      [prefix, ...]}}`` against ``debug/fib/fib_<host>.txt`` (the
      ``debug.artifacts: [fib_dump]`` cefstatus capture -- see
      ``_fib_section_prefixes``). ``require`` asserts the prefix is
      installed in that host's FIB; ``forbid`` asserts it is not (e.g. a
      prefix_routes target must never route to itself).
    - ``host_app_markers``: not checked here -- like ``summarizer_min_rows``,
      it is read directly by ``run_single_smoke`` and dispatched to
      ``validate_host_app_markers`` (data-independent: it checks files on
      disk, not ``results.json``, so it works even when ``expect["empty"]``
      has already short-circuited the rest of this function).
    - ``host_app_restart_markers``: same dispatch pattern as
      ``host_app_markers``, to ``validate_host_app_restart_markers`` (also
      file-based, not ``results.json``-based).
    - ``host_app_restart_logs``: same dispatch pattern, to
      ``validate_host_app_restart_logs`` (also file-based; requires the
      case's host_apps entry to carry a ``log:`` key).
    """

    def fail(msg: str) -> None:
        raise RuntimeError(f"{case_name}: {msg}")

    if expect.get("empty"):
        if data != []:
            fail(f"expected [], got {data!r}")
        return
    if len(data) < expect.get("min_rows", 0):
        fail(f"expected at least {expect['min_rows']} result rows, got {len(data)}")
    if expect.get("all_success") and not all(row.get("success") for row in data):
        fail("contains an unsuccessful result row")
    for op_type in expect.get("require_op_types", ()):
        if not any(row.get("op_type") == op_type for row in data):
            fail(f"expected at least 1 {op_type} result")
    for op_type, factors in expect.get("op_factors", {}).items():
        for row in (r for r in data if r.get("op_type") == op_type):
            for key, want in factors.items():
                if key == "out_file_contains":
                    if want not in str(row.get("out_file", "")):
                        fail(f"{op_type} row out_file does not contain {want!r}")
                elif want == "falsy":
                    if row.get(key):
                        fail(f"{op_type} row should keep {key} falsy")
                elif isinstance(want, bool):
                    # Strict boolean check: True must be exactly True
                    # (isinstance bool + is True), not truthy (1, "true").
                    val = row.get(key)
                    if not (isinstance(val, bool) and val is want):
                        fail(
                            f"{op_type} row {key}={val!r} (type {type(val).__name__}), "
                            f"expected exactly {want!r}"
                        )
                elif not row.get(key):
                    fail(f"{op_type} row missing {key}")
    for uri, want_success in expect.get("get_outcomes", {}).items():
        matching = [
            r for r in data if r.get("op_type") == "get" and r.get("uri") == uri
        ]
        if not matching:
            fail(f"expected at least 1 get result for uri={uri!r}")
        for row in matching:
            val = row.get("success")
            if not (isinstance(val, bool) and val is want_success):
                fail(
                    f"get row for uri={uri!r} has success={val!r} "
                    f"(type {type(val).__name__}), expected exactly {want_success!r}"
                )
    event_rows = [r for r in data if r.get("op_type") == "event"]
    for event_type in expect.get("require_event_types", ()):
        if not any(r.get("event_type") == event_type for r in event_rows):
            fail(f"expected at least 1 {event_type} event record")
    if expect.get("all_events_success") and not all(
        r.get("success") for r in event_rows
    ):
        fail("contains a failed event record")
    for event_type, want_outcome in expect.get("event_outcomes", {}).items():
        # 2026-07-16 audit fix: zero matching rows must fail, not vacuously
        # pass — the outcome expectation implies the event happened at all.
        matching = [r for r in event_rows if r.get("event_type") == event_type]
        if not matching:
            fail(f"expected at least 1 {event_type} record to check outcome")
        for row in matching:
            if row.get("outcome") != want_outcome:
                fail(
                    f"{event_type} record outcome is {row.get('outcome')!r}, "
                    f"expected {want_outcome!r}"
                )
    fib_dump_spec = expect.get("fib_dump")
    if fib_dump_spec:

        def _read_fib_dump(host_label: str) -> set[str]:
            matches = sorted(case_output_dir.rglob(f"fib_{host_label}.txt"))
            if not matches:
                fail(
                    f"no fib_{host_label}.txt debug artifact produced "
                    "(expected debug.artifacts: [fib_dump] in the config)"
                )
            return _fib_section_prefixes(matches[0].read_text(encoding="utf-8"))

        for host_label, want_prefixes in fib_dump_spec.get("require", {}).items():
            present = _read_fib_dump(host_label)
            for prefix in want_prefixes:
                if prefix not in present:
                    fail(
                        f"fib_{host_label}.txt FIB section is missing "
                        f"prefix {prefix!r}"
                    )
        for host_label, unwanted_prefixes in fib_dump_spec.get("forbid", {}).items():
            present = _read_fib_dump(host_label)
            for prefix in unwanted_prefixes:
                if prefix in present:
                    fail(
                        f"fib_{host_label}.txt FIB section unexpectedly has "
                        f"prefix {prefix!r} (a route announcement must not "
                        "route to itself)"
                    )
    monitor_spec = expect.get("monitor_json")
    if monitor_spec:
        matches = sorted(case_output_dir.rglob("monitor.json"))
        if not matches:
            fail("no monitor.json produced")
        entries = json.loads(matches[0].read_text(encoding="utf-8"))
        min_entries = monitor_spec.get("min_entries", 1)
        if len(entries) < min_entries:
            fail(f"monitor.json has {len(entries)} entries, expected >= {min_entries}")
        for req_type in monitor_spec.get("require_types", ()):
            if not any(e.get("type") == req_type for e in entries):
                fail(f"monitor.json has no entry with type={req_type!r}")
        for check_type, checks in monitor_spec.get("value_checks", {}).items():
            typed_entries = [e for e in entries if e.get("type") == check_type]
            if not typed_entries:
                fail(f"monitor.json value_checks: no entries with type={check_type!r}")
            # At least one entry of this type must pass ALL checks.
            # Early monitor cycles can legitimately fire before content is
            # published (a pre-publish no-reply entry must not fail the
            # smoke), so only require that at least one entry passes.
            any_passed = False
            per_entry_reasons: list[str] = []
            for entry in typed_entries:
                entry_ok = True
                for dotpath, want in checks.items():
                    val = _resolve_dotpath(entry, dotpath)
                    if val != want:
                        entry_ok = False
                        per_entry_reasons.append(
                            f"{dotpath}={val!r}, expected {want!r}"
                        )
                if entry_ok:
                    any_passed = True
                    break
            if not any_passed:
                fail(
                    f"monitor.json: no {check_type} entry passes all checks; "
                    f"mismatches: {'; '.join(per_entry_reasons)}"
                )


def validate_host_app_markers(case_name: str, run_dir: Path, hosts: tuple[int, ...]) -> None:
    """Validate the host_apps marker files a min_host_apps-style config writes.

    Each configured host's marker is expected at
    ``<run_dir>/debug/node_dirs/h{idx}/host_app_marker`` (the debug.artifacts:
    node_dirs path -- see min_host_apps.yaml) and to contain exactly
    ``"h{idx} <t0_ms>"``: the node name the host app's own {node} placeholder
    expanded to, and the {t0_ms} placeholder's value. Checking the node name
    (not just that a file exists) catches a mix-up where every host wrote to
    the same marker instead of its own. Checking that every host's t0_ms is
    identical is this smoke's real assertion: it is the only external
    evidence that all host apps actually received the one shared t0 the
    scheduler's "at: 0" origin also uses, rather than each reading its own
    independent clock.
    """

    def fail(msg: str) -> None:
        raise RuntimeError(f"{case_name}: {msg}")

    t0_values: set[str] = set()
    for idx in hosts:
        marker_path = run_dir / "debug" / "node_dirs" / f"h{idx}" / "host_app_marker"
        if not marker_path.is_file():
            fail(f"host_app_marker missing for h{idx}")
        content = marker_path.read_text(encoding="utf-8").strip()
        tokens = content.split()
        if len(tokens) != 2:
            fail(f"h{idx} host_app_marker content {content!r} is not 'hN <ms>'")
        node, t0 = tokens
        if node != f"h{idx}":
            fail(f"h{idx} host_app_marker node is {node!r}, expected 'h{idx}'")
        if not t0.isdigit():
            fail(f"h{idx} host_app_marker t0 {t0!r} is not numeric")
        t0_values.add(t0)
    if len(t0_values) != 1:
        fail(f"host_app_marker t0 values differ across hosts: {sorted(t0_values)}")


def validate_host_app_restart_markers(
    case_name: str, run_dir: Path, expected_lines: dict[int, int]
) -> None:
    """Validate a min_host_app_restart-style config's host_app_marker files.

    Unlike validate_host_app_markers' single-life "hN <ms>" marker, this
    config's host_apps command *appends* ("echo ... >>") one
    "h{idx} <t0_ms> <pid>" line per life to the same
    <run_dir>/debug/node_dirs/h{idx}/host_app_marker path. ``expected_lines``
    names, per host index, exactly how many lives that host must show (1 for
    a host never restarted, 2 for one restarted once, ...). Line COUNT is
    this smoke's proof that HostAppFleet.restart_host() actually started a
    brand-new process rather than being a no-op that left the single
    first-life line alone. Every line's t0_ms must match across every host
    and every life -- the same "shared scheduler origin, never re-captured"
    assertion validate_host_app_markers makes, extended across lives. A host
    with more than one life must show that many DISTINCT pids: the only
    direct evidence that a later life is a different OS process, not a
    second echo from the same still-running shell.
    """

    def fail(msg: str) -> None:
        raise RuntimeError(f"{case_name}: {msg}")

    t0_values: set[str] = set()
    for idx, expected in sorted(expected_lines.items()):
        marker_path = run_dir / "debug" / "node_dirs" / f"h{idx}" / "host_app_marker"
        if not marker_path.is_file():
            fail(f"host_app_marker missing for h{idx}")
        lines = marker_path.read_text(encoding="utf-8").splitlines()
        if len(lines) != expected:
            fail(
                f"h{idx} host_app_marker has {len(lines)} line(s), "
                f"expected {expected}"
            )
        pids: set[str] = set()
        for line in lines:
            tokens = line.split()
            if len(tokens) != 3:
                fail(f"h{idx} host_app_marker line {line!r} is not 'hN <ms> <pid>'")
            node, t0, pid = tokens
            if node != f"h{idx}":
                fail(f"h{idx} host_app_marker node is {node!r}, expected 'h{idx}'")
            if not t0.isdigit():
                fail(f"h{idx} host_app_marker t0 {t0!r} is not numeric")
            if not pid.isdigit():
                fail(f"h{idx} host_app_marker pid {pid!r} is not numeric")
            t0_values.add(t0)
            pids.add(pid)
        if len(pids) != len(lines):
            fail(f"h{idx} host_app_marker pids are not all distinct: {sorted(pids)}")
    if len(t0_values) != 1:
        fail(f"host_app_marker t0 values differ: {sorted(t0_values)}")


def validate_host_app_restart_logs(
    case_name: str, run_dir: Path, expected_lives: dict[int, int]
) -> None:
    """Validate a min_host_app_restart-style config's per-life log files.

    validate_host_app_restart_markers proves the marker file's line count
    and distinct pids -- but only ever against the FakeCommandRunner in
    unit tests, never against a real CommandRunner.start() log
    redirection. This proves _life_log()'s ".lifeN" suffixing (host_apps.py)
    live: with the config's host_apps entry carrying a ``log:
    "{node_dir}/{node}.log"`` key, life 1 writes the bare "<node>.log" and
    each life N >= 2 writes a SEPARATE "<node>.log.lifeN" -- never
    truncating an earlier life's file (that is what CommandRunner.start()'s
    "wb" open would do if a later life reused an earlier life's exact
    path). ``expected_lives`` is the same {host_idx: life_count} mapping
    validate_host_app_restart_markers takes: a host with life_count 1 must
    show only its first-life log; one with life_count N must show every
    log from life 1 through life N, and must NOT show a life-(N+1) log --
    proof the restart count matches exactly, not merely "at least".
    """

    def fail(msg: str) -> None:
        """Abort this check with ``msg``, tagged with the case name."""
        raise RuntimeError(f"{case_name}: {msg}")

    for idx, lives in sorted(expected_lives.items()):
        node = f"h{idx}"
        node_dir = run_dir / "debug" / "node_dirs" / node
        for life in range(1, lives + 1):
            log_name = f"{node}.log" if life == 1 else f"{node}.log.life{life}"
            if not (node_dir / log_name).is_file():
                fail(f"{node} life {life} log missing: {log_name}")
        next_life = lives + 1
        extra_name = f"{node}.log.life{next_life}"
        if (node_dir / extra_name).is_file():
            fail(f"{node} has an unexpected life {next_life} log: {extra_name}")


def validate_summarizer_stdout(
    case_name: str,
    stdout: str,
    data: list[dict],
    min_rows: int,
) -> None:
    """Validate ceforeemu-log stdout sections against results.json op types."""

    def fail(msg: str) -> None:
        raise RuntimeError(f"{case_name}: summarizer {msg}")

    if not stdout.strip():
        fail("stdout is empty")

    command_to_op_type = {
        "cefputfile": "put",
        "cefgetfile": "get",
        "cefpubfile": "pub",
        "cefsubfile": "sub",
    }
    result_op_types = {
        str(row.get("op_type"))
        for row in data
        if row.get("op_type") and row.get("op_type") != "event"
    }

    total_rows = 0
    matching_rows = 0
    current_command: str | None = None
    csv_lines: list[str] = []

    def flush_section() -> None:
        nonlocal total_rows, matching_rows, csv_lines, current_command
        if current_command is None or not csv_lines:
            csv_lines = []
            return
        try:
            rows = list(csv.DictReader(io.StringIO("\n".join(csv_lines))))
        except csv.Error as exc:
            fail(f"{current_command} CSV is not parseable: {exc}")
        if not rows:
            fail(f"{current_command} section has no data rows")
        missing = {"label", "success"} - set(rows[0])
        if missing:
            fail(f"{current_command} CSV missing columns {sorted(missing)}")
        total_rows += len(rows)
        if command_to_op_type.get(current_command) in result_op_types:
            matching_rows += len(rows)
        csv_lines = []

    for line in stdout.splitlines():
        if line.startswith("# "):
            flush_section()
            current_command = line[2:].split(" ", 1)[0]
            continue
        if not line.strip():
            flush_section()
            current_command = None
            continue
        if current_command is not None:
            csv_lines.append(line)
    flush_section()

    if total_rows < min_rows:
        fail(f"expected at least {min_rows} CSV rows, got {total_rows}")
    if matching_rows == 0:
        fail(
            "no CSV data row belonged to a command section matching a results.json op_type"
        )


def validate_summarizer(
    repo_root: Path,
    python_bin: Path,
    case_name: str,
    run_dir: Path,
    data: list[dict],
    min_rows: int,
) -> None:
    """Run ceforeemu-log in module form and validate canonical CSV output."""
    cmd = [str(python_bin), "-m", "src.log.cli", str(run_dir), "--stdout"]
    print(f"$ {' '.join(cmd)}")
    result = subprocess.run(
        cmd,
        cwd=repo_root,
        check=False,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{case_name}: summarizer exited {result.returncode}: {result.stderr.strip()}"
        )
    validate_summarizer_stdout(case_name, result.stdout, data, min_rows)


def validate_connect(case_output_dir: Path) -> None:
    """Validate a ConnectScenario smoke run.

    Connect has no --results-json, so success is exit 0 (enforced by the caller)
    plus the topology PNG, which only exists if the configure stage ran to the
    visualization step (mesh built, daemons started, FIB applied). Also assert
    no results.json so a future regression that wires connect into autotest
    output is noticed here.
    """
    pngs = list(case_output_dir.rglob("*.png"))
    if not pngs:
        raise RuntimeError(
            "connect produced no topology PNG; configure stage did not complete"
        )
    if list(case_output_dir.rglob("results.json")):
        raise RuntimeError("connect unexpectedly produced results.json")


def run_single_smoke(
    repo_root: Path,
    python_bin: Path,
    case: SmokeCase,
    base_output_dir: Path,
    timeout_seconds: int,
    tmp_dir: Path,
    ceforeemu_net: Path | None = None,
    native_content_runner: Path | None = None,
) -> Path:
    """Run one smoke case (disaster or connect) and validate its output.

    With ``ceforeemu_net`` the case runs on that network backend, through
    the same ``--ceforeemu-net`` flag a user passes; validation is unchanged,
    because the backend must not change what a run records. With
    ``native_content_runner`` the disaster cases send their content events to
    that ceforeemu-runner (connect runs none), validated the same way for the
    same reason.
    """
    case_output_dir = base_output_dir / case.name
    case_output_dir.mkdir(parents=True, exist_ok=True)
    backend_args = (
        ["--ceforeemu-net", str(ceforeemu_net)] if ceforeemu_net is not None else []
    )

    try:
        if case.kind == "connect":
            cmd = [
                "timeout",
                f"{timeout_seconds}s",
                "sudo",
                "-n",
                "env",
                f"TMPDIR={tmp_dir}",
                str(python_bin),
                "-c",
                "from src.runtime.external_net import main; main()",
                "--hosts",
                "3",
                "--switches",
                "2",
                "--seed",
                "42",
                "--no-cli",
                "--no-script-log",
                "--output-dir",
                str(case_output_dir),
                *backend_args,
            ]
            run_command(cmd, repo_root)
            validate_connect(case_output_dir)
            print(f"[OK] {case.name}: ConnectScenario lifecycle exit 0 + topology PNG")
            return case_output_dir

        config_path = repo_root / case.config_relpath
        ensure_exists(config_path, f"smoke config {case.name}")
        cmd = [
            "timeout",
            f"{timeout_seconds}s",
            "sudo",
            "-n",
            "env",
            f"TMPDIR={tmp_dir}",
            str(python_bin),
            "-m",
            "src",
            "disaster",
            "--config",
            str(config_path),
            "--output-dir",
            str(case_output_dir),
            "--results-json",
            "results.json",
            "--no-cli",
            *backend_args,
            *(
                ["--native-content-runner", str(native_content_runner)]
                if native_content_runner is not None
                else []
            ),
        ]
        run_command(cmd, repo_root)

        results_path = find_results_json(case_output_dir)
        data = load_results(results_path)
        validate_results(case.name, data, case.expect or {}, case_output_dir)
        summarizer_min_rows = (case.expect or {}).get("summarizer_min_rows")
        if summarizer_min_rows is not None:
            validate_summarizer(
                repo_root,
                python_bin,
                case.name,
                results_path.parent,
                data,
                summarizer_min_rows,
            )
        host_app_markers = (case.expect or {}).get("host_app_markers")
        if host_app_markers is not None:
            validate_host_app_markers(
                case.name, results_path.parent, host_app_markers["hosts"]
            )
        host_app_restart_markers = (case.expect or {}).get("host_app_restart_markers")
        if host_app_restart_markers is not None:
            validate_host_app_restart_markers(
                case.name, results_path.parent, host_app_restart_markers["lines"]
            )
        host_app_restart_logs = (case.expect or {}).get("host_app_restart_logs")
        if host_app_restart_logs is not None:
            validate_host_app_restart_logs(
                case.name, results_path.parent, host_app_restart_logs["lives"]
            )
        print(f"[OK] {case.name}: {results_path}")
        return case_output_dir
    finally:
        if ceforeemu_net is not None:
            net_down(repo_root, ceforeemu_net)
        mn_cleanup(repo_root)


def run_smoke_phase(
    repo_root: Path,
    python_bin: Path,
    selected_configs: list[str],
    output_base: Path,
    timeout_seconds: int,
    tmp_dir: Path,
    ceforeemu_net: Path | None = None,
    native_content_runner: Path | None = None,
) -> list[Path]:
    """Run all selected smoke configs."""
    require_smoke_prereqs(repo_root)
    mn_cleanup(repo_root)
    case_map = {case.name: case for case in build_smoke_cases()}

    outputs = []
    for name in selected_configs:
        outputs.append(
            run_single_smoke(
                repo_root=repo_root,
                python_bin=python_bin,
                case=case_map[name],
                base_output_dir=output_base,
                timeout_seconds=timeout_seconds,
                tmp_dir=tmp_dir,
                ceforeemu_net=ceforeemu_net,
                native_content_runner=native_content_runner,
            )
        )
    return outputs


def cleanup_outputs(output_base: Path) -> None:
    """Delete output directories after a successful run."""
    if output_base.exists():
        shutil.rmtree(output_base)


def main() -> int:
    args = parse_args()
    repo_root = find_repo_root(args.repo_root)
    python_bin = venv_python(repo_root)

    smoke_outputs: list[Path] = []
    output_base = (
        args.output_base.resolve() if args.output_base else default_output_base()
    )
    output_base.mkdir(parents=True, exist_ok=True)
    tmp_dir = args.tmpdir.resolve() if args.tmpdir else output_base / "_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    print(f"repo_root={repo_root}")
    print(f"python_bin={python_bin}")
    print(f"output_base={output_base}")
    print(f"tmp_dir={tmp_dir}")

    if not args.skip_pytest:
        run_pytest_phase(repo_root, python_bin, tmp_dir)
        print("[OK] pytest phase passed")

    if not args.skip_smoke:
        smoke_outputs = run_smoke_phase(
            repo_root=repo_root,
            python_bin=python_bin,
            selected_configs=args.configs,
            output_base=output_base,
            timeout_seconds=args.timeout_seconds,
            tmp_dir=tmp_dir,
            ceforeemu_net=args.ceforeemu_net.resolve() if args.ceforeemu_net else None,
            native_content_runner=(
                args.native_content_runner.resolve()
                if args.native_content_runner
                else None
            ),
        )
        print("[OK] smoke phase passed")

    if args.cleanup and smoke_outputs:
        cleanup_outputs(output_base)
        print("[OK] removed smoke artifacts")

    print("[OK] all requested checks passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # pragma: no cover - CLI helper
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise SystemExit(1)
