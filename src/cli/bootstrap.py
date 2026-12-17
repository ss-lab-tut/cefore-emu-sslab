"""Scenario bootstrap shared by CLI entry points."""

import argparse
import json
import sys
from pathlib import Path
from typing import Callable

from mininet.log import setLogLevel

from ..core.config.loader import (
    OPTION_SPECS,
    load_config,
    merge_cli_and_config,
    validate_config,
    validate_merged_args,
    warn_ccninfo_monitor_interval,
    warn_ignored_legacy_content_keys,
)
from ..core.artifacts import topo_png_default_name
from ..core.debug import build_debug_config
from ..core.paths import resolve_executable, resolve_run_dir, resolve_run_path
from ..core.tee import Tee
from ..runtime.forwarding import resolve_forwarding_config
from .args import (
    add_common_args,
    add_connect_args,
    add_debug_args,
    add_disaster_args,
    add_linear_args,
    add_mesh_args,
)

_ARG_BUILDERS = {
    "common": add_common_args,
    "mesh": add_mesh_args,
    "disaster": add_disaster_args,
    "connect": add_connect_args,
    "linear": add_linear_args,
    "debug": add_debug_args,
}


def _build_cli_precedence_parser(blocks: tuple[str, ...]) -> argparse.ArgumentParser:
    """Build the parser used only to identify explicit CLI values."""
    parser = argparse.ArgumentParser()
    for block in blocks:
        _ARG_BUILDERS[block](parser)
    return parser


def bootstrap_scenario(
    args,
    *,
    blocks: tuple[str, ...],
    run_fn: Callable,
) -> None:
    """Load config, merge CLI precedence, prepare run files, then execute.

    The disaster and connect entry points historically duplicated this
    sequence. Keeping the bootstrap in one place lets each caller choose its
    argument blocks and scenario runner without reimplementing precedence,
    metadata, tee logging, and debug-config handling.
    """
    config_data = load_config(args.config)
    warn_ignored_legacy_content_keys(config_data)
    warn_ccninfo_monitor_interval(config_data)

    # This parser is not used to parse argv; it tells the config merger which
    # values were argparse defaults so config may fill them without overriding
    # explicit user flags.
    cli_parser = _build_cli_precedence_parser(blocks)
    merge_cli_and_config(args, config_data, cli_parser)
    errors = validate_merged_args(args)
    # 2026-10-22 review fix: the explicit `links` topology
    # override is scoped to disaster only. ConnectScenario shares
    # ConfigDrivenMeshScenario.build_topology (so passing links through
    # would work mechanically), but its bridge/k-centers cache-placement
    # path and the smoke/test matrix have no coverage for an explicit-link
    # topology -- a connect config setting `links` must fail loudly here
    # instead of having it silently accepted and then ignored or exercised
    # untested. `blocks` is how the two entry points already tell this
    # function apart (disaster: ("common", "mesh", "disaster"); connect:
    # ("connect",)), so no new scenario-identity concept is needed.
    if "connect" in blocks and config_data.get("links") is not None:
        errors.append(
            "links is not supported by the connect scenario "
            "(ceforeemu-connect); it is scoped to the disaster scenario only"
        )
    # prefix_routes: only scenarios.disaster.DisasterScenario.configure reads
    # args.prefix_routes into ScenarioSetupSpec.fib_prefix_routes --
    # ConnectScenario never does, so letting it reach connect would silently
    # accept and then ignore the key (the same class of gap the `links`
    # check above was added to close).
    if "connect" in blocks and config_data.get("prefix_routes") is not None:
        errors.append(
            "prefix_routes is not supported by the connect scenario "
            "(ceforeemu-connect); it is scoped to the disaster scenario only"
        )
    # --bridge is CLI-only, so validate_merged_args never sees it; the
    # validator's ceforeemu_net check covers the config-side bridges/ext.
    if getattr(args, "ceforeemu_net", None) and getattr(args, "bridge", None):
        errors.append("bridge is not supported with ceforeemu_net yet")
    # Every host command execs this binary, some with cwd=run_dir, so it is
    # pinned to an absolute path here, before anything runs. A non-string or
    # blank value already has its own validation error above.
    binary = getattr(args, "ceforeemu_net", None)
    if isinstance(binary, str) and binary.strip():
        resolved = resolve_executable(binary)
        if resolved is None:
            errors.append(f"ceforeemu_net: {binary} not found on PATH")
        else:
            args.ceforeemu_net = resolved
    # special_config_merge entries bypass ordinary config_option_keys() so raw
    # validation owns them. That keeps unfinished blocks like
    # forwarding_config: null visible instead of disappearing during merge.
    for key, spec in OPTION_SPECS.items():
        if spec.special_config_merge and key in config_data:
            errors.extend(validate_config({key: config_data[key]}))
    if errors:
        for error in errors:
            print(f"config error: {error}", file=sys.stderr)
        sys.exit(1)

    run_dir = resolve_run_dir(args)

    if args.topo_png is None:
        args.topo_png = topo_png_default_name(
            getattr(args, "num", None), args.seed, args.hosts
        )

    if run_dir != Path("."):
        meta_data = {
            "num": getattr(args, "num", None),
            "hosts": args.hosts,
            "switches": args.switches,
            "seed": args.seed,
            "k": args.k,
            "down_interval": args.down_interval,
            "down_duration": args.down_duration,
            "down_count": args.down_count,
            "down_stagger": args.down_stagger,
            "down_exclude": args.down_exclude,
            "cache_count": args.cache_count,
            "forwarding": resolve_forwarding_config(
                getattr(args, "forwarding_config", None)
            ),
        }
        meta_path = run_dir / "meta.json"
        meta_path.write_text(json.dumps(meta_data, indent=2), encoding="utf-8")

    log_fp = None
    original_stdout = None
    original_stderr = None
    log_context = None
    if not args.no_script_log:
        log_name = args.script_log if args.script_log else "script.log"
        log_path = resolve_run_path(run_dir, log_name, "script.log")
        log_fp = open(log_path, "w")
        original_stdout = sys.stdout
        original_stderr = sys.stderr
        tee_stdout = Tee(original_stdout, log_fp)
        tee_stderr = Tee(original_stderr, log_fp)
        sys.stdout = tee_stdout
        sys.stderr = tee_stderr
        log_context = {
            "original_stdout": original_stdout,
            "original_stderr": original_stderr,
            "tee_stdout": tee_stdout,
            "tee_stderr": tee_stderr,
        }

    debug_config = build_debug_config(args, config_data.get("debug"))

    try:
        setLogLevel("info")
        run_fn(args, run_dir, log_context=log_context, debug_config=debug_config)
    finally:
        if log_fp:
            sys.stdout = original_stdout
            sys.stderr = original_stderr
            log_fp.close()
