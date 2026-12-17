"""Validation helpers for cefore-emu configuration dictionaries."""

import ipaddress
import math
import re
from dataclasses import dataclass
from typing import Any, Callable

from ..addressing import MAX_HOST_INDEX, MAX_LINK_SUBNET_ID
from ..artifacts import safe_uri_label
from ..events import (
    EVENT_SCHEMA,
    build_restore_event,
    content_event_types,
    event_types,
)
from ..protocols import VALID_ROUTE_PROTOCOLS, normalize_route_protocol

VALID_ALGOS = ("crc32c", "rsa-sha256")

# Event types whose ``repeat`` is an allowlist (interval/count only). The set
# constrains both the original event (its repeat may not carry a restore form)
# and the restore *target* (another event may not restore into one of these
# types). Either direction would synthesize a content event at runtime,
# possibly a publisher, that ``extract_publications`` / FIB pre-programming
# never sees; compute_call has no natural "restore" at all. Derive the content
# types from EVENT_SCHEMA so a new content operation is covered automatically.
_REPEAT_ALLOWLIST_EVENT_TYPES = content_event_types() | {"compute_call"}


def _is_int(value: Any) -> bool:
    """Return True only for integer values, excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    """Return True only for numeric values, excluding booleans."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_number_option(
    errors, prefix, options, field, *, integer=False, minimum=0
):
    if field not in options:
        return
    value = options[field]
    valid = _is_int(value) if integer else _is_number(value)
    if not valid or value < minimum:
        kind = "integer" if integer else "number"
        errors.append(f"{prefix}.{field} must be a {kind} >= {minimum}")


def _validate_algo_option(errors, prefix, options, field):
    if field in options and options[field] not in VALID_ALGOS:
        errors.append(f"{prefix}.{field} must be one of: {', '.join(VALID_ALGOS)}")


@dataclass(frozen=True)
class OptionSpec:
    """Canonical option identity shared by config validation and merge code."""

    key: str
    kind: str
    default: Any = None
    minimum: int | float | None = None
    nullable: bool = False
    message: str | None = None
    flag: str | None = None
    action: Any = None
    choices: tuple[Any, ...] | None = None
    metavar: str | None = None
    help: str | None = None
    block: tuple[str, ...] = ()
    cli_order: int = 0
    config_allowed: bool = True
    cli_allowed: bool = True
    special_config_merge: bool = False


class _Spec:
    """Field validation spec for table-driven flat-key checking."""

    __slots__ = ("key", "kind", "nullable", "minimum", "message", "choices")

    def __init__(
        self, key, kind, nullable=False, minimum=None, message=None, choices=None
    ):
        self.key = key
        self.kind = kind
        self.nullable = nullable
        self.minimum = minimum
        self.message = message
        self.choices = choices


def _flat_key_error(spec):
    """Build the error message for a flat-key spec."""
    if spec.message:
        return spec.message
    k = spec.kind
    if k == "bool":
        return f"{spec.key} must be a boolean"
    if k == "str":
        if spec.nullable:
            return f"{spec.key} must be a string or null"
        return f"{spec.key} must be a string"
    suffix = ""
    if spec.nullable:
        suffix = " or null"
    if k == "int":
        if spec.minimum is not None:
            return f"{spec.key} must be an integer >= {spec.minimum}{suffix}"
        return f"{spec.key} must be an integer{suffix}"
    if k == "number":
        if spec.minimum is not None:
            return f"{spec.key} must be a number >= {spec.minimum}{suffix}"
        return f"{spec.key} must be a number{suffix}"
    if k == "enum":
        return f"{spec.key} must be one of: {', '.join(spec.choices)}"
    if k == "structured":
        return f"{spec.key} must be a list"
    return f"{spec.key} is invalid"


OPTION_SPECS = {
    "hosts": OptionSpec(
        "hosts",
        "int",
        default=5,
        minimum=3,
        flag="--hosts",
        help="number of hosts",
        block=("common", "linear", "connect"),
        cli_order=10,
    ),
    "switches": OptionSpec(
        "switches",
        "int",
        default=10,
        minimum=2,
        flag="--switches",
        help="number of switches (>= 2)",
        block=("mesh", "connect"),
        cli_order=10,
    ),
    "seed": OptionSpec(
        "seed",
        "int",
        nullable=True,
        flag="--seed",
        help="random seed",
        block=("common", "connect"),
        cli_order=20,
    ),
    "topo_png": OptionSpec(
        "topo_png",
        "str",
        nullable=True,
        flag="--topo-png",
        help="write topology PNG to this path",
        block=("common", "connect"),
        cli_order=30,
    ),
    "topo_layout": OptionSpec(
        "topo_layout",
        "enum",
        default="spring",
        choices=("spring", "kamada_kawai", "circular"),
        metavar="TOPO_LAYOUT",
        flag="--topo-layout",
        help="topology layout: spring, kamada_kawai, or circular",
        block=("common", "connect"),
        cli_order=40,
    ),
    "k": OptionSpec(
        "k",
        "int",
        default=2,
        minimum=1,
        flag="--k",
        help="number of shortest paths per destination",
        block=("mesh", "connect"),
        cli_order=60,
    ),
    "host_degree_min": OptionSpec(
        "host_degree_min",
        "int",
        default=1,
        minimum=1,
        flag="--host-degree-min",
        help="minimum number of switches per host (>=1)",
        block=("mesh", "connect"),
        cli_order=30,
    ),
    "host_degree_max": OptionSpec(
        "host_degree_max",
        "int",
        default=2,
        flag="--host-degree-max",
        help="maximum number of switches per host",
        block=("mesh", "connect"),
        cli_order=40,
    ),
    "node_per_switch": OptionSpec(
        "node_per_switch",
        "int",
        default=2,
        minimum=0,
        flag="--node-per-switch",
        help="max hosts per switch (0=unlimited, 2=one switch per link)",
        block=("mesh", "connect"),
        cli_order=20,
    ),
    "switch_use_all": OptionSpec(
        "switch_use_all",
        "bool",
        default=False,
        flag="--switch-use-all",
        action="store_true",
        help="create switches up to --switches and distribute extra links evenly",
        block=("mesh", "connect"),
        cli_order=50,
    ),
    "num": OptionSpec(
        "num",
        "int",
        minimum=1,
        # 2026-07-09 bug fix (audit follow-up to 73ca40b): num has no argparse
        # default (parser default is None, not a real experiment number), and
        # None is num's genuine "no numbered run" state throughout the
        # codebase (see experiment_dir_name/resolve_run_dir treating num=None
        # as omission). nullable=True documents that and is required by the
        # scalar-forwarding fix below: without it, a plain run with no --num
        # flag and no "num" key in config would forward None into
        # validate_config and be flagged as invalid, breaking every default
        # run. This was the one non-nullable-looking CLI scalar whose
        # argparse default was None; every other non-nullable cli_allowed=True
        # scalar key defaults to a real value, which is the invariant
        # validate_merged_args's scalar loop relies on (nullable scalars are
        # exempt — they tolerate None; cli_allowed=False scalars like
        # cefnetd_timeout never enter a parser, so presence on args already
        # means "was in the config").
        nullable=True,
        flag="--num",
        help="experiment number (enables log directory output)",
        block=("common", "linear", "connect"),
        cli_order=50,
    ),
    "output_dir": OptionSpec(
        "output_dir",
        "str",
        default="logs",
        flag="--output-dir",
        help="base output directory (default: logs)",
        block=("common", "linear", "connect"),
        cli_order=60,
    ),
    "results_json": OptionSpec(
        "results_json",
        "str",
        nullable=True,
        default="",
        flag="--results-json",
        help="write eval get results to JSON under output directory",
        block=("disaster",),
        cli_order=150,
    ),
    "timestamp": OptionSpec(
        "timestamp",
        "bool",
        default=False,
        flag="--timestamp",
        action="store_true",
        help="add timestamp to output directory name",
        block=("common", "linear", "connect"),
        cli_order=70,
    ),
    "no_cli": OptionSpec(
        "no_cli",
        "bool",
        default=False,
        flag="--no-cli",
        action="store_true",
        help="skip interactive CLI (flap output visible on stdout)",
        block=("disaster", "connect"),
        cli_order=120,
    ),
    "no_script_log": OptionSpec(
        "no_script_log",
        "bool",
        default=False,
        flag="--no-script-log",
        action="store_true",
        help="disable script log output",
        block=("disaster", "connect"),
        cli_order=110,
    ),
    "duration": OptionSpec(
        "duration",
        "int",
        default=0,
        minimum=0,
        flag="--duration",
        help="eval phase duration in seconds for --no-cli (0: single cycle)",
        block=("disaster",),
        cli_order=130,
    ),
    "cache_default_rct_ms": OptionSpec(
        "cache_default_rct_ms",
        "int",
        nullable=True,
        minimum=1000,
        flag="--cache-default-rct-ms",
        help="override CACHE_DEFAULT_RCT(ms) for cache nodes",
        block=("disaster",),
        cli_order=160,
    ),
    "publisher_host": OptionSpec(
        "publisher_host",
        "int",
        nullable=True,
        flag="--publisher-host",
        help="explicit publisher host used for publisher-down metric",
        block=("disaster",),
        cli_order=170,
    ),
    "pubsub_sub_startup_grace": OptionSpec(
        "pubsub_sub_startup_grace",
        "number",
        default=1.0,
        minimum=0,
        message="pubsub_sub_startup_grace must be a non-negative number",
        flag="--pubsub-sub-startup-grace",
        help="seconds to wait after starting cefsubfile before launching cefpubfile (default: 1.0)",
        block=("disaster",),
        cli_order=180,
    ),
    "warmup_get_interval": OptionSpec(
        "warmup_get_interval",
        "number",
        default=0,
        minimum=0,
        message="warmup_get_interval must be a non-negative number",
        flag="--warmup-get-interval",
        help="seconds between warmup gets (0=no delay)",
        block=("disaster",),
        cli_order=190,
    ),
    "warmup_only_cache_nodes": OptionSpec(
        "warmup_only_cache_nodes",
        "bool",
        default=True,
        flag="--warmup-only-cache-nodes",
        action="BooleanOptionalAction",
        help="restrict warmup gets to cache nodes (default: true)",
        block=("disaster",),
        cli_order=200,
    ),
    "down_interval": OptionSpec(
        "down_interval",
        "int",
        default=0,
        minimum=0,
        flag="--down-interval",
        help="seconds between down events (0 to disable)",
        block=("disaster", "connect"),
        cli_order=10,
    ),
    "down_duration": OptionSpec(
        "down_duration",
        "int",
        default=0,
        minimum=0,
        flag="--down-duration",
        help="seconds to keep host down",
        block=("disaster", "connect"),
        cli_order=20,
    ),
    "down_exclude": OptionSpec(
        "down_exclude",
        "str",
        default="",
        flag="--down-exclude",
        help="comma-separated host ids to exclude from flapping",
        block=("disaster", "connect"),
        cli_order=30,
    ),
    "down_count": OptionSpec(
        "down_count",
        "int",
        default=5,
        minimum=0,
        flag="--down-count",
        help="number of hosts to keep down per cycle",
        block=("disaster", "connect"),
        cli_order=40,
    ),
    "down_stagger": OptionSpec(
        "down_stagger",
        "int",
        default=2,
        minimum=0,
        flag="--down-stagger",
        help="seconds to stagger down events within a cycle",
        block=("disaster", "connect"),
        cli_order=50,
    ),
    "cache_count": OptionSpec(
        "cache_count",
        "int",
        default=0,
        minimum=0,
        flag="--cache-count",
        help="number of cache nodes (0 = down-count + 1)",
        block=("disaster", "connect"),
        cli_order=60,
    ),
    "bw": OptionSpec(
        "bw",
        "structured",
        default=[],
        flag="--bw",
        action="append",
        help="set bandwidth: nodeA,nodeB,mbps (repeatable)",
        block=("disaster", "connect"),
        cli_order=70,
    ),
    "ext": OptionSpec(
        "ext",
        "structured",
        default=[],
        flag="--ext",
        action="append",
        help="attach external intf: host,ifname,ip[,mtu]; ip required in CIDR form (repeatable)",
        block=("disaster", "connect"),
        cli_order=80,
    ),
    "bridge": OptionSpec(
        "bridge",
        "structured",
        default=[],
        flag="--bridge",
        action="append",
        help="root ns bridge: switch,root_ip,local_routes[,ext_routes,gateway] (repeatable)",
        block=("disaster", "connect"),
        cli_order=90,
        config_allowed=False,
    ),
    "bridges": OptionSpec("bridges", "structured", default=[], cli_allowed=False),
    "failure_scenarios": OptionSpec(
        "failure_scenarios", "structured", cli_allowed=False
    ),
    "links": OptionSpec("links", "structured", cli_allowed=False),
    "prefix_routes": OptionSpec("prefix_routes", "structured", cli_allowed=False),
    "events": OptionSpec("events", "structured", cli_allowed=False),
    "monitoring": OptionSpec("monitoring", "structured", cli_allowed=False),
    "routing": OptionSpec("routing", "structured", cli_allowed=False),
    "addressing": OptionSpec("addressing", "structured", cli_allowed=False),
    "cache_config": OptionSpec(
        "cache_config", "structured", cli_allowed=False, special_config_merge=True
    ),
    "forwarding_config": OptionSpec(
        "forwarding_config",
        "structured",
        default={"default": "flooding"},
        block=("disaster", "connect"),
        cli_allowed=False,
        special_config_merge=True,
    ),
    "cefnetd_timeout": OptionSpec("cefnetd_timeout", "number", cli_allowed=False),
    "warmup_gets": OptionSpec("warmup_gets", "structured", cli_allowed=False),
    "host_apps": OptionSpec("host_apps", "structured", cli_allowed=False),
    "webui_port": OptionSpec(
        "webui_port",
        "int",
        nullable=True,
        minimum=1,
        message="webui_port must be a positive integer or null",
        flag="--webui-port",
        metavar="PORT",
        help="start live dashboard on this port (disabled by default; recommended: 5080)",
        block=("disaster",),
        cli_order=210,
    ),
    # Opt-in: null keeps every content op on the CLI worker. A path sends
    # timed content events to that ceforeemu-runner binary (ferrocef repo)
    # instead, so they start on time rather than one by one behind the CLI
    # tools' waits (cefgetfile/cefputfile's 1 s exit sleep, ccninfo's reply
    # window, a whole cefpubfile run).
    "native_content_runner": OptionSpec(
        "native_content_runner",
        "str",
        nullable=True,
        flag="--native-content-runner",
        metavar="PATH",
        help="run content events through this ceforeemu-runner binary (default: CLI tools)",
        block=("disaster",),
        cli_order=220,
    ),
    # Opt-in: null keeps Mininet. A path builds the experiment network with
    # that ceforeemu-net binary (ferrocef repo) instead: the same hN/sM/hN-ethK
    # topology in milliseconds rather than seconds, with ceforeemu-shell (from
    # the same build directory) as the interactive CLI.
    "ceforeemu_net": OptionSpec(
        "ceforeemu_net",
        "str",
        nullable=True,
        flag="--ceforeemu-net",
        metavar="PATH",
        help="build the network with this ceforeemu-net binary (default: Mininet)",
        block=("disaster", "connect"),
        cli_order=230,
    ),
    "script_log": OptionSpec(
        "script_log",
        "str",
        nullable=True,
        message="script_log must be a string",
        flag="--script-log",
        help="log script output to file",
        block=("disaster", "connect"),
        cli_order=100,
    ),
    "debug": OptionSpec(
        "debug",
        "structured",
        default=False,
        flag="--debug",
        action="store_true",
        help="enable all debug artifact collection (equivalent to all --debug-artifact choices)",
        block=("debug",),
        cli_order=10,
        special_config_merge=True,
    ),
    "debug_artifact": OptionSpec(
        "debug_artifact",
        "enum",
        default=[],
        config_allowed=False,
        flag="--debug-artifact",
        action="append",
        choices=("node_dirs", "fib_dump"),
        metavar="ARTIFACT",
        help=(
            "collect a specific debug artifact (repeatable): node_dirs, fib_dump; "
            "daemon logs are collected automatically when run_dir is specified"
        ),
        block=("debug",),
        cli_order=20,
    ),
    "config": OptionSpec(
        "config",
        "str",
        default="",
        config_allowed=False,
        flag="--config",
        help="JSON/YAML config file to override parameters",
        block=("disaster", "connect"),
        cli_order=95,
    ),
}


_FLAT_SPECS = [
    _Spec(spec.key, spec.kind, spec.nullable, spec.minimum, spec.message, spec.choices)
    for spec in OPTION_SPECS.values()
    if spec.config_allowed
    and spec.kind in ("bool", "str", "int", "number", "enum")
    and spec.key not in {"debug", "cefnetd_timeout"}
]
_FLAT_SPECS.extend(
    _Spec(spec.key, spec.kind, spec.nullable, spec.minimum, spec.message, spec.choices)
    for spec in (OPTION_SPECS["bw"], OPTION_SPECS["ext"])
)


def _validate_flat_keys(errors, config):
    """Validate flat (non-structured) config keys via the spec table."""
    for spec in _FLAT_SPECS:
        if spec.key not in config:
            continue
        value = config[spec.key]
        if spec.nullable and value is None:
            continue
        msg = _flat_key_error(spec)
        if spec.kind == "bool":
            if not isinstance(value, bool):
                errors.append(msg)
        elif spec.kind == "str":
            if not isinstance(value, str):
                errors.append(msg)
        elif spec.kind == "int":
            if not _is_int(value) or (
                spec.minimum is not None and value < spec.minimum
            ):
                errors.append(msg)
        elif spec.kind == "number":
            if not _is_number(value) or (
                spec.minimum is not None and value < spec.minimum
            ):
                errors.append(msg)
        elif spec.kind == "enum":
            if value not in spec.choices:
                errors.append(msg)
        elif spec.kind == "structured":
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                errors.append(msg)


def config_option_keys() -> tuple[str, ...]:
    """Return config-merge keys from the canonical option table."""
    return tuple(
        spec.key
        for spec in OPTION_SPECS.values()
        if spec.config_allowed and not spec.special_config_merge
    )


def nullable_option_keys() -> set[str]:
    """Return options where config null preserves parser defaults."""
    return {
        spec.key
        for spec in OPTION_SPECS.values()
        if spec.config_allowed and spec.nullable
    }


def scalar_option_keys() -> tuple[str, ...]:
    """Return scalar keys copied from argparse Namespace for merged validation."""
    return tuple(
        spec.key
        for spec in OPTION_SPECS.values()
        if spec.config_allowed
        and spec.kind in ("bool", "str", "int", "number", "enum")
        and spec.key not in {"debug", "cefnetd_timeout"}
    ) + ("cefnetd_timeout",)


def structured_option_keys() -> tuple[str, ...]:
    """Return structured keys copied from argparse Namespace for merged validation."""
    return tuple(
        spec.key
        for spec in OPTION_SPECS.values()
        if spec.config_allowed
        and spec.kind == "structured"
        and not spec.special_config_merge
    )


def _validate_cache_config(errors, config, host_count):
    _ = host_count
    if "cache_config" in config:
        cc = config["cache_config"]
        if not isinstance(cc, dict):
            errors.append("cache_config must be a dict")
        else:
            valid_strategies = ("k_centers", "manual", "degree_based", "random")
            strategy = cc.get("strategy", "k_centers")
            if strategy not in valid_strategies:
                errors.append(
                    f"cache_config.strategy must be one of: {', '.join(valid_strategies)}"
                )

            default = cc.get("default", {})
            if not isinstance(default, dict):
                errors.append("cache_config.default must be a dict")
            else:
                if "count" in default:
                    if not _is_int(default["count"]) or default["count"] < 0:
                        errors.append(
                            "cache_config.default.count must be an integer >= 0"
                        )
                if "capacity" in default:
                    if not _is_int(default["capacity"]) or default["capacity"] < 0:
                        errors.append(
                            "cache_config.default.capacity must be an integer >= 0"
                        )
                if "default_rct_ms" in default:
                    if (
                        not _is_int(default["default_rct_ms"])
                        or default["default_rct_ms"] < 1000
                    ):
                        errors.append(
                            "cache_config.default.default_rct_ms must be an integer >= 1000"
                        )
                if "algorithm" in default:
                    valid_algos = ("LRU", "LFU", "FIFO", "None")
                    if default["algorithm"] not in valid_algos:
                        errors.append(
                            f"cache_config.default.algorithm must be one of: {', '.join(valid_algos)}"
                        )
                if "type" in default:
                    valid_types = ("memory", "filesystem")
                    if default["type"] not in valid_types:
                        errors.append(
                            f"cache_config.default.type must be one of: {', '.join(valid_types)}"
                        )

            nodes = cc.get("nodes", [])
            if not isinstance(nodes, list):
                errors.append("cache_config.nodes must be a list")
            else:
                for node_idx, node_entry in enumerate(nodes):
                    if not isinstance(node_entry, dict):
                        errors.append(f"cache_config.nodes[{node_idx}] must be a dict")
                        continue
                    ids = node_entry.get("id", [])
                    if _is_int(ids):
                        ids = [ids]
                    if not isinstance(ids, list) or not all(_is_int(i) for i in ids):
                        errors.append(
                            f"cache_config.nodes[{node_idx}].id must be an integer or list of integers"
                        )
                    if "capacity" in node_entry:
                        if (
                            not _is_int(node_entry["capacity"])
                            or node_entry["capacity"] < 0
                        ):
                            errors.append(
                                f"cache_config.nodes[{node_idx}].capacity must be an integer >= 0"
                            )
                    if "default_rct_ms" in node_entry:
                        if (
                            not _is_int(node_entry["default_rct_ms"])
                            or node_entry["default_rct_ms"] < 1000
                        ):
                            errors.append(
                                f"cache_config.nodes[{node_idx}].default_rct_ms must be an integer >= 1000"
                            )
                    if "algorithm" in node_entry:
                        valid_algos = ("LRU", "LFU", "FIFO", "None")
                        if node_entry["algorithm"] not in valid_algos:
                            errors.append(
                                f"cache_config.nodes[{node_idx}].algorithm must be one of: {', '.join(valid_algos)}"
                            )
                    if "type" in node_entry:
                        valid_types = ("memory", "filesystem")
                        if node_entry["type"] not in valid_types:
                            errors.append(
                                f"cache_config.nodes[{node_idx}].type must be one of: {', '.join(valid_types)}"
                            )


FORWARDING_STRATEGY_CHOICES = ("default", "flooding", "shortest_path")


def _validate_forwarding_config(errors, config):
    if "forwarding_config" not in config:
        return

    fc = config["forwarding_config"]
    if not isinstance(fc, dict):
        errors.append("forwarding_config must be a dict")
        return
    if not fc:
        errors.append("forwarding_config must not be empty")
        return

    if "default" in fc and fc["default"] not in FORWARDING_STRATEGY_CHOICES:
        errors.append(
            "forwarding_config.default must be one of: "
            + ", ".join(FORWARDING_STRATEGY_CHOICES)
        )

    nodes = fc.get("nodes", [])
    if not isinstance(nodes, list):
        errors.append("forwarding_config.nodes must be a list")
        return
    for node_idx, node_entry in enumerate(nodes):
        if not isinstance(node_entry, dict):
            errors.append(f"forwarding_config.nodes[{node_idx}] must be a dict")
            continue
        ids = node_entry.get("id", [])
        if not isinstance(ids, list) or not all(_is_int(i) for i in ids):
            errors.append(
                f"forwarding_config.nodes[{node_idx}].id must be a list of integers"
            )
        if "strategy" not in node_entry:
            # 2026-07-08 silent-ignore fix: ForwardingConfigManager._parse_node_overrides
            # skips any node entry without "strategy" (src/runtime/forwarding.py), so an
            # override missing this key previously passed validation and then did nothing
            # at runtime with no error surfaced to the user.
            errors.append(
                f"forwarding_config.nodes[{node_idx}].strategy is required"
            )
        elif node_entry["strategy"] not in FORWARDING_STRATEGY_CHOICES:
            errors.append(
                f"forwarding_config.nodes[{node_idx}].strategy must be one of: "
                + ", ".join(FORWARDING_STRATEGY_CHOICES)
            )


def _validate_flap_descriptor(
    errors: list[str],
    prefix: str,
    descriptor: dict,
    *,
    allow_target: bool,
    allow_publishers: bool,
) -> None:
    """Validate the schema shared by simple and cyclic host-flap entries.

    Zero remains valid for the four numeric fields because tightening interval
    and duration to ``>= 1`` belongs to the deferred FailurePolicy migration.
    The allow flags preserve the current asymmetry: only cyclic entries validate
    ``target`` and ``allow_publishers``; simple entries continue to ignore them.
    """
    for field in ("interval", "duration"):
        if field in descriptor and descriptor[field] is None:
            errors.append(f"{prefix}.{field} must not be null")

    # 2026-08-24 duplicate-diagnostic fix: numeric validation has one owner so
    # one invalid count or stagger cannot emit the same error a second time.
    for field in ("interval", "duration", "count", "stagger"):
        if field not in descriptor or descriptor[field] is None:
            continue
        value = descriptor[field]
        if not _is_int(value):
            errors.append(f"{prefix}.{field} must be an integer")
        elif value < 0:
            errors.append(f"{prefix}.{field} must be an integer >= 0")

    if "exclude" in descriptor and descriptor["exclude"] is not None:
        excluded = descriptor["exclude"]
        if not isinstance(excluded, list) or not all(
            _is_int(host) for host in excluded
        ):
            errors.append(f"{prefix}.exclude must be a list of integers")

    if allow_target and "target" in descriptor and descriptor["target"] is not None:
        target = descriptor["target"]
        if not isinstance(target, list) or not all(_is_int(host) for host in target):
            errors.append(f"{prefix}.target must be a list of integers")

    if (
        allow_publishers
        and "allow_publishers" in descriptor
        and descriptor["allow_publishers"] is not None
        and not isinstance(descriptor["allow_publishers"], bool)
    ):
        errors.append(f"{prefix}.allow_publishers must be a boolean")


def _validate_failure_scenarios(errors, config):
    if "failure_scenarios" in config:
        fs = config["failure_scenarios"]
        if not isinstance(fs, dict):
            errors.append("failure_scenarios must be a dict")
        else:
            strategy = fs.get("strategy", "simple")
            valid_strategies = ("simple", "cyclic", "random", "manual")
            if strategy not in valid_strategies:
                errors.append(
                    "failure_scenarios.strategy must be one of: simple, cyclic, random, manual"
                )

            if strategy == "simple":
                simple = fs.get("simple")
                if simple is None:
                    errors.append(
                        "failure_scenarios with strategy 'simple' requires 'simple' block"
                    )
                elif not isinstance(simple, dict):
                    errors.append("failure_scenarios.simple must be a dict")
                else:
                    _validate_flap_descriptor(
                        errors,
                        "failure_scenarios.simple",
                        simple,
                        allow_target=False,
                        allow_publishers=False,
                    )
            else:
                cycles = fs.get("cycles")
                if cycles is None:
                    errors.append(
                        f"failure_scenarios with strategy '{strategy}' requires 'cycles' list"
                    )
                elif not isinstance(cycles, list):
                    errors.append("failure_scenarios.cycles must be a list")
                elif len(cycles) == 0:
                    errors.append(
                        f"failure_scenarios with strategy '{strategy}' requires at least one cycle"
                    )
                else:
                    for idx, cycle in enumerate(cycles):
                        if not isinstance(cycle, dict):
                            errors.append(
                                f"failure_scenarios.cycles[{idx}] must be a dict"
                            )
                            continue
                        _validate_flap_descriptor(
                            errors,
                            f"failure_scenarios.cycles[{idx}]",
                            cycle,
                            allow_target=True,
                            allow_publishers=True,
                        )


def _validate_bridges(errors, config):
    if "bridges" in config:
        if not isinstance(config["bridges"], list):
            errors.append("bridges must be a list")
        else:
            for idx, bridge in enumerate(config["bridges"]):
                if not isinstance(bridge, dict):
                    errors.append(f"bridges[{idx}] must be a dict")
                    continue
                if "switch" not in bridge:
                    errors.append(f"bridges[{idx}] missing required field 'switch'")
                elif not _is_int(bridge["switch"]) or bridge["switch"] < 0:
                    # 2026-07-16 review fix: a negative index would translate
                    # to a nonexistent switch name (s-1) at setup time.
                    errors.append(
                        f"bridges[{idx}].switch must be a non-negative integer"
                    )
                elif "links" in config and isinstance(config["links"], list):
                    # 2026-10-22 review fix: with explicit `links` set,
                    # ExplicitLinksTopo creates exactly len(links) switches
                    # (s0..s{len(links)-1}, one per pair) and `switches` has
                    # no effect at all (see _MESH_RANDOMIZATION_KEYS below) --
                    # bounding against the random-mesh default of 10 here
                    # would wrongly reject a bridge targeting a real switch
                    # on an 11+-link topology (e.g. s10).
                    if bridge["switch"] >= len(config["links"]):
                        errors.append(
                            f"bridges[{idx}].switch is out-of-range: "
                            f"{bridge['switch']} (links creates "
                            f"{len(config['links'])} switches)"
                        )
                elif _is_int(config.get("switches")) and bridge[
                    "switch"
                ] >= config["switches"]:
                    # Coarse bound only: switches is an upper bound on the
                    # emergent (seed-dependent) topology, so indices >= it
                    # can never exist; an in-bound index may still be
                    # missing at runtime, which bridge setup degrades to a
                    # warning.
                    errors.append(
                        f"bridges[{idx}].switch is out-of-range: "
                        f"{bridge['switch']} (switches: {config['switches']})"
                    )
                if "root_ip" not in bridge:
                    errors.append(f"bridges[{idx}] missing required field 'root_ip'")
                elif not isinstance(bridge["root_ip"], str):
                    errors.append(f"bridges[{idx}].root_ip must be a string")
                elif bridge["root_ip"] != "auto":
                    root_ip_val = bridge["root_ip"]
                    if "/" not in root_ip_val:
                        errors.append(
                            f"bridges[{idx}].root_ip must be CIDR form"
                            f" (e.g. '10.0.0.1/24') or 'auto';"
                            f" got {root_ip_val!r}"
                        )
                    else:
                        try:
                            ipaddress.ip_interface(root_ip_val)
                        except (ValueError, TypeError):
                            errors.append(
                                f"bridges[{idx}].root_ip is not a valid CIDR"
                                f" address: {root_ip_val!r}"
                            )
                if "local_routes" not in bridge:
                    errors.append(
                        f"bridges[{idx}] missing required field 'local_routes'"
                    )
                elif not isinstance(bridge["local_routes"], str):
                    errors.append(
                        f"bridges[{idx}].local_routes must be a string"
                        " (e.g. '192.168.0.0/16')"
                    )
                if "nat" in bridge and not isinstance(bridge["nat"], bool):
                    errors.append(f"bridges[{idx}].nat must be a boolean")
                if "nat_out" in bridge and not isinstance(bridge["nat_out"], str):
                    errors.append(f"bridges[{idx}].nat_out must be a string")


# Mesh-randomization knobs that MeshTopo.build consumes (see runtime/topo.py)
# and that ExplicitLinksTopo never reads. Once `links` fixes the topology
# explicitly, a non-default value for one of these can only be a leftover
# from a config that used to request the random mesh -- silently ignoring it
# would hide that mistake, so it is rejected instead. "Non-default" is
# checked against OPTION_SPECS[key].default rather than mere presence: in the
# real CLI flow (bootstrap_scenario -> validate_merged_args) every one of
# these keys is always present on the merged args (argparse gives each a real
# default), so a presence-only check would reject `links` on every ordinary
# run. Comparing against the default is what distinguishes "the author
# touched this knob" from "argparse/merge filled in its default" in both that
# merged-args dict and a raw config dict handed straight to validate_config().
_MESH_RANDOMIZATION_KEYS = (
    "switches",
    "node_per_switch",
    "host_degree_min",
    "host_degree_max",
    "switch_use_all",
)


def _validate_links(errors, config):
    """Validate the optional explicit ``links`` topology override.

    ``links: [[host_a, host_b], ...]`` lets a disaster config fix the exact
    mesh instead of the seeded random MeshTopo build (see
    ConfigDrivenMeshScenario.build_topology / runtime.scenario_setup.
    build_mesh_scenario / runtime.topo.ExplicitLinksTopo). The explicit
    `links` override is scoped to disaster only -- src/cli/bootstrap.py
    rejects a `links` key
    reaching it from the connect entry point before this function ever runs
    for it, because connect's bridge/cache-placement path has no test
    coverage for an explicit-link topology. Every downstream consumer -- FIB
    computation, addressing, cache placement, link_down/link_up, the
    topology PNG -- reads mesh_links through TopologyModel and assumes every
    declared host is reachable and in-range for the addressing scheme, so
    this is the one place that checks shape, host-index range, self-links,
    duplicates, addressing capacity, and single-component connectivity
    before any of that code ever sees the list; ExplicitLinksTopo itself
    does not re-validate.

    Connectivity is required, not merely "every host appears in some link".
    This is a deliberate choice, not a blanket "disconnected always crashes"
    claim -- the two cases a disconnected graph can produce behave
    differently, and neither is acceptable:
    - A host with zero links crashes outright, after node directories are
      already provisioned: AddressingScheme.canonical_host_ip raises
      ValueError for that host, and TopologyModel.peer_of raises
      RuntimeError for a publisher with no links.
    - A graph with two or more components, where every host still has
      degree >= 1, does not crash at all -- core.fib.compute_fib silently
      skips any (src, dest) pair with no path (`if not candidates:
      continue`), so the FIB simply has no route to the other component's
      hosts, and a get/put that needed one fails at runtime for a reason
      the operator never intended (an unreachable prefix, not the
      failure-injection scenario they configured).
    Rejecting both at config time, with a clear message naming the problem,
    is strictly better than either crashing mid-setup or silently shipping
    an incomplete FIB.

    Addressing capacity (MAX_LINK_SUBNET_ID / MAX_HOST_INDEX) is likewise
    required: ExplicitLinksTopo assigns subnet = link_index + 1 and
    AddressingScheme.host_ip encodes host_idx as "host_idx + 1" in the 4th
    octet, so a topology with too many links or too high a host index
    passes every check above yet raises ValueError inside host_ip/
    link_network mid-setup -- the same "fail at config time, not mid-setup"
    reasoning as the connectivity check, just for a different crash site
    (2026-10-22 review fix: a 24-host complete graph, 276 links, and a
    255-host line, host index 254, both used to validate clean and then blow
    up in addressing).
    """
    if "links" not in config:
        return
    links = config["links"]
    if not isinstance(links, list):
        errors.append("links must be a list")
        return

    if len(links) > MAX_LINK_SUBNET_ID:
        errors.append(
            f"links must contain at most {MAX_LINK_SUBNET_ID} entries "
            f"(got {len(links)}); each link uses one addressing subnet and "
            f"the scheme has {MAX_LINK_SUBNET_ID} available"
        )

    host_count = config.get("hosts")
    host_count_known = _is_int(host_count)

    # Pairs that passed shape/range/self-link checks, in input order
    # (duplicates included -- a duplicate is reported but still a valid edge
    # for the connectivity check below).
    valid_pairs: list[tuple[int, int]] = []
    for idx, entry in enumerate(links):
        prefix = f"links[{idx}]"
        if not isinstance(entry, list) or len(entry) != 2:
            errors.append(f"{prefix} must be a list of 2 host indices")
        elif not all(_is_int(n) for n in entry):
            errors.append(f"{prefix} must be a list of 2 host indices")
        elif entry[0] == entry[1]:
            errors.append(f"{prefix} connects host {entry[0]} to itself")
        else:
            host_a, host_b = entry
            out_of_range = False
            for n in (host_a, host_b):
                if host_count_known and (n < 0 or n >= host_count):
                    errors.append(
                        f"{prefix} contains out-of-range host index {n}"
                    )
                    out_of_range = True
                elif n > MAX_HOST_INDEX:
                    # host_count alone can't catch this: a host index can be
                    # in-range for a large `hosts` value yet still overflow
                    # AddressingScheme.host_ip's 4th octet (host_idx + 1,
                    # capped at 254), independent of how many hosts the
                    # config declares.
                    errors.append(
                        f"{prefix} contains host index {n} which exceeds "
                        f"the addressing scheme's maximum host index "
                        f"({MAX_HOST_INDEX})"
                    )
                    out_of_range = True
            if not out_of_range:
                valid_pairs.append((host_a, host_b))

    seen_pairs = set()
    for host_a, host_b in valid_pairs:
        pair = tuple(sorted((host_a, host_b)))
        if pair in seen_pairs:
            errors.append(f"links contains duplicate link [{pair[0]}, {pair[1]}]")
        else:
            seen_pairs.add(pair)

    for key in _MESH_RANDOMIZATION_KEYS:
        if key in config and config[key] != OPTION_SPECS[key].default:
            errors.append(
                f"links cannot be combined with a non-default {key} "
                "(mesh-randomization options have no effect once links is set)"
            )

    # Connectivity only means something once every entry was individually
    # well-formed; a malformed entry has already been reported above, and
    # judging the graph it would have produced adds noise, not information.
    entries_well_formed = len(valid_pairs) == len(links)
    if entries_well_formed and host_count_known and host_count > 0:
        graph: dict[int, set[int]] = {i: set() for i in range(host_count)}
        for host_a, host_b in valid_pairs:
            graph[host_a].add(host_b)
            graph[host_b].add(host_a)
        visited = {0}
        stack = [0]
        while stack:
            node = stack.pop()
            for neighbor in graph[node]:
                if neighbor not in visited:
                    visited.add(neighbor)
                    stack.append(neighbor)
        if len(visited) != host_count:
            errors.append(
                "links must connect all hosts into a single connected component"
            )


def _validate_prefix_routes(errors, config):
    """Validate the optional ``prefix_routes`` static prefix-to-host FIB override.

    ``prefix_routes: {<ccnx prefix>: <host index>}`` announces that a
    prefix belongs to a given host, independent of any put/pubsub_pub event
    (core.fib.compute_fib_for_uris' prefix_routes pass: every host other
    than the named one gets a route toward it -- see
    runtime.scenario_setup.ScenarioSetupSpec.fib_prefix_routes /
    scenarios.disaster.DisasterScenario.configure). Range checks mirror
    _validate_links: the out-of-range check only runs once ``hosts`` is
    itself a known integer, and MAX_HOST_INDEX is checked unconditionally
    because it is a hard limit of AddressingScheme.host_ip regardless of
    the declared host count.
    """
    if "prefix_routes" not in config:
        return
    prefix_routes = config["prefix_routes"]
    if not isinstance(prefix_routes, dict):
        errors.append(
            "prefix_routes must be a mapping of ccnx:/ prefix to host index"
        )
        return

    host_count = config.get("hosts")
    host_count_known = _is_int(host_count)

    for prefix, host_idx in prefix_routes.items():
        # 2026-10-22 fix: the bare root "ccnx:/" passed startswith("ccnx:/")
        # and was accepted, but it names every prefix in the namespace, not
        # one -- compute_fib_for_uris' prefix_routes pass needs a specific
        # prefix to route toward, so the bare root is not a usable value
        # here (unlike ccninfo's uri argument, where the root is valid).
        if (
            not isinstance(prefix, str)
            or not prefix.startswith("ccnx:/")
            or prefix == "ccnx:/"
        ):
            errors.append(
                f"prefix_routes key {prefix!r} must be a non-empty ccnx:/ URI string"
            )
        if not _is_int(host_idx):
            errors.append(f"prefix_routes[{prefix!r}] must be an integer host index")
            continue
        if host_count_known and (host_idx < 0 or host_idx >= host_count):
            errors.append(
                f"prefix_routes[{prefix!r}] contains out-of-range host index {host_idx}"
            )
        elif host_idx > MAX_HOST_INDEX:
            errors.append(
                f"prefix_routes[{prefix!r}] contains host index {host_idx} which "
                f"exceeds the addressing scheme's maximum host index ({MAX_HOST_INDEX})"
            )


# host_apps entries share monitoring.targets[idx].hosts's "'all' or a list
# of integers" shape (minus "cache" -- host_apps has no cache-node concept).
# See CONTEXT.md Daemon lifecycle: HostAppFleet.
_HOST_APP_KEYS = frozenset({"hosts", "argv", "cwd", "env", "log"})

# 2026-10-22 fix: an env key is prepended to argv as "env KEY=VALUE ..."
# (see host_apps.py _env_argv_prefix). GNU env parses a leading '-' in that
# first token as one of its own options -- confirmed: "env -X=1 true" exits
# 125 with "env: invalid option -- 'X'" instead of running anything -- so a
# bad key fails at the worst possible time: inside the host's netns, as
# env's own cryptic error, with no indication that a host_apps.env key is
# the actual cause. Restricting keys to POSIX shell names rules this out
# structurally (a POSIX name can never start with '-' or a digit) and turns
# that runtime failure into a validation error naming the exact bad key.
_POSIX_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _validate_host_apps(errors, config):
    """Validate host_apps: entries (see CONTEXT.md: HostAppFleet)."""
    if "host_apps" not in config:
        return
    apps = config["host_apps"]
    if not isinstance(apps, list):
        errors.append("host_apps must be a list")
        return
    host_count = config.get("hosts")
    for idx, entry in enumerate(apps):
        prefix = f"host_apps[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{prefix} must be a dict")
            continue

        unknown = sorted(str(k) for k in set(entry) - _HOST_APP_KEYS)
        if unknown:
            errors.append(
                f"{prefix} has unsupported keys: {', '.join(unknown)} "
                f"(allowed: {', '.join(sorted(_HOST_APP_KEYS))})"
            )

        # Tracks whether this entry's log file (if any) is shared by more
        # than one host, so the per-host-placeholder requirement below can
        # be judged.
        multi_host = False
        if "hosts" not in entry:
            errors.append(f"{prefix} missing required field 'hosts'")
        else:
            hosts = entry["hosts"]
            if hosts == "all":
                multi_host = True
            elif not isinstance(hosts, list) or not all(_is_int(h) for h in hosts):
                errors.append(f"{prefix}.hosts must be 'all' or a list of integers")
            else:
                multi_host = len(hosts) > 1
                if _is_int(host_count):
                    for h in hosts:
                        if h < 0 or h >= host_count:
                            errors.append(
                                f"{prefix}.hosts contains out-of-range host index {h}"
                            )

        if "argv" not in entry:
            errors.append(f"{prefix} missing required field 'argv'")
        else:
            argv = entry["argv"]
            if (
                not isinstance(argv, list)
                or not argv
                or not all(isinstance(a, str) for a in argv)
            ):
                errors.append(f"{prefix}.argv must be a non-empty list of strings")

        if "cwd" in entry and not isinstance(entry["cwd"], str):
            errors.append(f"{prefix}.cwd must be a string")

        if "log" in entry:
            log = entry["log"]
            if not isinstance(log, str):
                errors.append(f"{prefix}.log must be a string")
            elif multi_host and not any(
                placeholder in log
                for placeholder in ("{node}", "{node_dir}", "{cefore_conf_dir}")
            ):
                # CommandRunner.start() opens log_path with "wb" (truncate);
                # every host sharing this entry would overwrite the same file
                # unless the path varies per host. {node_dir} and
                # {cefore_conf_dir} vary per host exactly like {node} does
                # (see host_apps.py _placeholder_context), so any one of the
                # three is sufficient -- {t0_ms} is deliberately excluded
                # here since it is the same value for every host in one
                # experiment and so cannot disambiguate them.
                errors.append(
                    f"{prefix}.log must contain one of {{node}}, {{node_dir}}, "
                    "{cefore_conf_dir} when hosts is 'all' or more than one host"
                )

        if "env" in entry:
            env = entry["env"]
            if not isinstance(env, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in env.items()
            ):
                errors.append(
                    f"{prefix}.env must be a dict of string keys to string values"
                )
            else:
                # See _POSIX_ENV_KEY above for why a key must be a POSIX
                # name, not merely non-empty and '='-free.
                bad_keys = sorted(k for k in env if not _POSIX_ENV_KEY.fullmatch(k))
                if bad_keys:
                    errors.append(
                        f"{prefix}.env has invalid keys: {', '.join(bad_keys)} "
                        "(keys must match [A-Za-z_][A-Za-z0-9_]*)"
                    )


def _host_apps_covers_host(host_apps, host_idx) -> bool:
    """True if some host_apps: entry's ``hosts`` selector includes host_idx.

    Mirrors host_apps.py's _resolve_hosts semantics ("all" or a literal
    list of integers) without importing runtime from core (see
    core/events.py's layering note) -- it only needs to answer the same
    "all, or is it in the list" question, not actually resolve a host list.
    A malformed host_apps (not a list, or an entry with a non-"all",
    non-list hosts value) is reported by _validate_host_apps already, so
    this treats it as "covers nothing" rather than raising.
    """
    if not isinstance(host_apps, list):
        return False
    for entry in host_apps:
        if not isinstance(entry, dict):
            continue
        hosts = entry.get("hosts")
        if hosts == "all":
            return True
        if isinstance(hosts, list) and host_idx in hosts:
            return True
    return False


def _validate_put_options(errors, prefix, event):
    _validate_number_option(errors, prefix, event, "rate", minimum=0.001)
    for field in ("expiry", "cache_time"):
        _validate_number_option(errors, prefix, event, field, minimum=1)
    _validate_number_option(
        errors, prefix, event, "block_size", integer=True, minimum=60
    )
    _validate_number_option(errors, prefix, event, "port_num", integer=True, minimum=1)
    _validate_algo_option(errors, prefix, event, "valid_algo")


def _validate_get_options(errors, prefix, event):
    if "owner_only" in event and not isinstance(event["owner_only"], bool):
        errors.append(f"{prefix}.owner_only must be a boolean")
    for field in ("chunk", "pipeline", "port_num"):
        _validate_number_option(errors, prefix, event, field, integer=True, minimum=1)
    if "sg" in event and not isinstance(event["sg"], bool):
        errors.append(
            f"{prefix}.sg must be a boolean (true to send Long Life Interest)"
        )
    _validate_algo_option(errors, prefix, event, "valid_algo")


# The exact option keys cefputfile republishing forwards; anything else is
# either cefpubfile-only (lifetime/retry_limit/target) or a typo, and a key
# that would be silently dropped at runtime must fail at config time instead.
_PUTFILE_OPTION_KEYS = frozenset(
    {"rate", "block_size", "expiry", "cache_time", "valid_algo", "port_num"}
)


def _validate_putfile_options(errors, prefix, event):
    """Validate a ``pub_opts`` dict holding cefputfile options.

    The option set and its bounds are exactly the put event's cefputfile
    flags — delegated to ``_validate_put_options`` so the two can never
    diverge (e.g. block_size >= 60 is the cefputfile minimum). Unknown keys
    are rejected, and a falsy non-dict ([]/false/0/"") must not coerce to
    an empty dict and bypass the type check.
    """
    if "pub_opts" not in event:
        return
    options = event["pub_opts"]
    if not isinstance(options, dict):
        errors.append(f"{prefix}.pub_opts must be a dict")
        return
    option_prefix = f"{prefix}.pub_opts"
    # 2026-07-16 audit fix: keys may be arbitrary YAML scalars; sorting a
    # mixed-type key set raises TypeError, so normalize to str before sorting.
    unknown = sorted(str(k) for k in set(options) - _PUTFILE_OPTION_KEYS)
    if unknown:
        errors.append(
            f"{option_prefix} has unsupported keys: {', '.join(map(str, unknown))} "
            f"(allowed: {', '.join(sorted(_PUTFILE_OPTION_KEYS))})"
        )
    _validate_put_options(errors, option_prefix, options)


def _validate_pubsub_options(errors, prefix, event, op_type):
    options_key = "pub_opts" if op_type == "pubsub_pub" else "sub_opts"
    options = event.get(options_key) or {}
    if not isinstance(options, dict):
        errors.append(f"{prefix}.{options_key} must be a dict")
        return
    option_prefix = f"{prefix}.{options_key}"
    if op_type == "pubsub_pub":
        _validate_number_option(errors, option_prefix, options, "rate", minimum=0.001)
        for field in ("expiry", "cache_time"):
            _validate_number_option(errors, option_prefix, options, field, minimum=1)
        _validate_number_option(errors, option_prefix, options, "lifetime", minimum=0)
        for field in ("block_size", "port_num"):
            _validate_number_option(
                errors, option_prefix, options, field, integer=True, minimum=1
            )
        _validate_number_option(
            errors, option_prefix, options, "retry_limit", integer=True, minimum=0
        )
        if "target" in options and options["target"] not in ("trg", "ref", "both"):
            errors.append(f"{option_prefix}.target must be one of: trg, ref, both")
        for field in ("ti_valid_algo", "rd_valid_algo"):
            _validate_algo_option(errors, option_prefix, options, field)
    else:
        _validate_number_option(errors, option_prefix, options, "wait", minimum=0)
        for field in ("pipeline", "port_num"):
            _validate_number_option(
                errors, option_prefix, options, field, integer=True, minimum=1
            )
        for field in ("ri_valid_algo", "td_valid_algo"):
            _validate_algo_option(errors, option_prefix, options, field)


def _validate_ccninfo_options(errors, prefix, options):
    """Validate ccninfo option fields shared by ccninfo events and ccninfo
    monitor targets.

    Both a ccninfo event dict and a ccninfo monitor target dict carry these
    option fields flat at the top level (no pub_opts/sub_opts-style nesting,
    unlike pubsub), so one dict-shape helper covers both call sites without
    duplicating the per-field rules.
    """
    if "cache_info" in options and not isinstance(options["cache_info"], bool):
        errors.append(f"{prefix}.cache_info must be a boolean")
    if "owner_only" in options and not isinstance(options["owner_only"], bool):
        errors.append(f"{prefix}.owner_only must be a boolean")

    hop_count = options.get("hop_count")
    hop_count_valid = _is_int(hop_count) and 1 <= hop_count <= 255
    if "hop_count" in options and not hop_count_valid:
        errors.append(f"{prefix}.hop_count must be an integer 1..255")

    # 2026-07-27 characterization: the real ccninfo binary rejects an
    # explicit `-s 0` with usage text and exit 0 (the same exit code as
    # success), so a bad skip_hop cannot be caught by watching the exit
    # status at runtime -- it must be rejected here, before the binary ever
    # runs. skip_hop=0 is only valid as the *implicit* default when -s is
    # omitted entirely (the key absent from the event/target dict), never as
    # an explicit value.
    skip_hop = options.get("skip_hop")
    skip_hop_valid = _is_int(skip_hop) and 1 <= skip_hop <= 15
    if "skip_hop" in options and not skip_hop_valid:
        errors.append(f"{prefix}.skip_hop must be an integer 1..15")

    if (
        "hop_count" in options
        and "skip_hop" in options
        and _is_int(hop_count)
        and _is_int(skip_hop)
        and skip_hop >= hop_count
    ):
        # Same binary-rejection rationale as skip_hop=0: the real ccninfo
        # binary rejects skip_hop >= hop_count with usage text and exit 0.
        errors.append(f"{prefix}.skip_hop must be less than hop_count")

    _validate_algo_option(errors, prefix, options, "valid_algo")
    # 2026-07-27 external review: ccninfo's -p flag is ineffective in
    # Cefore 0.12.0 due to the client parse-order bug (cef_client_init
    # reads cefnetd.conf before -p is parsed, so the socket identity
    # always comes from the provisioned .cefore_env mirror, not from -p).
    # Reject port_num so users don't silently get a no-op.
    if "port_num" in options:
        errors.append(
            f"{prefix}.port_num is not supported for ccninfo "
            "(Cefore 0.12.0 parse-order bug: -p is parsed after "
            "cef_client_init, so socket identity always comes from "
            "the provisioned .cefore_env mirror)"
        )


@dataclass(frozen=True)
class _EventCheckContext:
    """Config values a single event's rules need but the event itself lacks.

    Kept as one frozen bundle (rather than threading ``config``/loop locals
    through every validator) so the per-type functions stay pure lookups on
    the event plus an explicit, enumerable dependency set. Adding a config
    read to a branch means adding it here — that keeps cross-event coupling
    visible in one place instead of scattered through dispatch arms.
    """

    host_count: Any
    no_cli: Any
    results_json: Any
    host_apps: Any
    # Truthy when the run builds its network with ceforeemu-net, whose `bw`
    # accepts a narrower range than Mininet's TCLink.
    ceforeemu_net: Any


def _validate_required_fields(
    event: dict, prefix: str, fields: tuple[str, ...]
) -> list[str]:
    """Emit one "missing required field" per schema-required key absent.

    Centralized so the per-type validators cannot drift on wording or on
    which keys count as handler-mandatory; the schema remains the single
    source of truth. link_down/link_up/bw_set deliberately do NOT call this
    (see CONTEXT.md EventSchema): their required keys are checked inside
    their own shape checks, with legacy wording that must not change.
    """
    return [
        f"{prefix} missing required field '{field}'"
        for field in fields
        if field not in event
    ]


def _validate_host_integer(event: dict, prefix: str) -> list[str]:
    """Check the optional ``host`` selector's type.

    Presence is the schema's concern (required-field check); this only
    rejects values that would index the host list with something non-numeric.
    """
    if "host" in event and not _is_int(event["host"]):
        return [f"{prefix}.host must be an integer"]
    return []


def _validate_host_range(event: dict, prefix: str, host_count: Any) -> list[str]:
    """Check ``host`` against the declared host count, when both are usable.

    Skipped for non-integer hosts (type error already reported) and for
    configs without an integer ``hosts``; emitting a range here would leak
    the wrong diagnosis for a malformed host list.
    """
    if not ("host" in event and _is_int(event["host"]) and _is_int(host_count)):
        return []
    if event["host"] < 0 or event["host"] >= host_count:
        return [f"{prefix}.host is out of range (0..{host_count - 1})"]
    return []


def _validate_link_event(
    event: dict, prefix: str, ctx: _EventCheckContext
) -> list[str]:
    """Validate link_down/link_up: exactly two host indices, in range.

    They predate the schema's required_fields binding. The wording matches
    bw_set's node errors so that "list of 2 elements" identifies a wrong-shape
    list and "2 host indices" identifies non-integer elements, regardless of
    which of these event types produced the message.
    """
    errors: list[str] = []
    nodes = event.get("nodes")
    if not isinstance(nodes, list) or len(nodes) != 2:
        errors.append(f"{prefix}.nodes must be a list of 2 elements")
    elif not all(_is_int(n) for n in nodes):
        errors.append(f"{prefix}.nodes must be a list of 2 host indices")
    elif _is_int(ctx.host_count):
        for n in nodes:
            if n < 0 or n >= ctx.host_count:
                errors.append(f"{prefix}.nodes contains out-of-range host index {n}")
    return errors


def _validate_bw_set_event(
    event: dict, prefix: str, ctx: _EventCheckContext
) -> list[str]:
    """Validate bw_set's endpoints and bandwidth.

    Deliberately keeps its own node shape check instead of the schema-driven
    required-field loop. Its node errors use the same wording as link_down and
    link_up: "list of 2 elements" for a wrong-shape list versus "2 host
    indices" for non-integer elements. Thus the message alone distinguishes the
    two failures without needing to know the event type.
    """
    errors: list[str] = []
    nodes = event.get("nodes")
    if not isinstance(nodes, list) or len(nodes) != 2:
        errors.append(f"{prefix}.nodes must be a list of 2 elements")
    elif not all(_is_int(n) for n in nodes):
        errors.append(f"{prefix}.nodes must be a list of 2 host indices")
    elif _is_int(ctx.host_count):
        for n in nodes:
            if n < 0 or n >= ctx.host_count:
                errors.append(f"{prefix}.nodes contains out-of-range host index {n}")
    if "bandwidth" not in event:
        errors.append(f"{prefix} missing required field 'bandwidth'")
    elif not _is_number(event["bandwidth"]) or event["bandwidth"] < 0:
        errors.append(f"{prefix}.bandwidth must be a non-negative number")
    elif ctx.ceforeemu_net and not _in_ceforeemu_net_bw_range(event["bandwidth"]):
        errors.append(f"{prefix}.bandwidth {_CEFOREEMU_NET_BW_RANGE}")
    return errors


def _validate_repeat_allowlist(event: dict, prefix: str) -> list[str]:
    """Reject repeat keys other than interval/count for allowlisted events.

    2026-07-16 audit fix: repeat restore forms merge a synthesized event at
    runtime, bypassing this validator and the pre-run conditional-publication
    (FIB) extraction — a restored publish_uri would publish content no
    consumer can reach. For content events the synthesized event may also be
    a publisher that ``extract_publications`` never saw. compute_call has no
    natural "restore", so for both families repeat is an allowlist: anything
    but interval/count (restore forms, typos) is rejected rather than
    silently ignored.
    """
    repeat = event.get("repeat")
    if not isinstance(repeat, dict):
        return []
    extra = sorted(str(k) for k in set(repeat) - {"interval", "count"})
    if not extra:
        return []
    return [
        f"{prefix}.repeat for {event['type']} allows only interval/count; "
        f"got: {', '.join(extra)}"
    ]


def _validate_compute_call_event(
    event: dict, prefix: str, ctx: _EventCheckContext
) -> list[str]:
    """Validate a compute_call request and its repeat allowlist.

    compute_call shares the repeat allowlist with the content events; see
    ``_validate_repeat_allowlist``.
    """
    errors = _validate_required_fields(
        event, prefix, EVENT_SCHEMA["compute_call"].required_fields
    )
    errors.extend(_validate_host_integer(event, prefix))
    if "endpoint" in event and not isinstance(event["endpoint"], str):
        errors.append(f"{prefix}.endpoint must be a string")
    if "method" in event and event["method"] not in ("GET", "POST"):
        errors.append(f"{prefix}.method must be 'GET' or 'POST'")
    if "timeout" in event:
        if not _is_number(event["timeout"]) or event["timeout"] <= 0:
            errors.append(f"{prefix}.timeout must be a positive number")
    for field in ("payload", "output_file", "publish_uri"):
        if field in event and not isinstance(event[field], str):
            errors.append(f"{prefix}.{field} must be a string")
    if "headers" in event:
        headers = event["headers"]
        if not isinstance(headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
        ):
            errors.append(
                f"{prefix}.headers must be a dict of string keys to string values"
            )
    # cefputfile needs a saved response body to publish; publish_uri without
    # output_file can never publish.
    if event.get("publish_uri") and not event.get("output_file"):
        errors.append(f"{prefix}.publish_uri requires output_file to be set")
    errors.extend(_validate_repeat_allowlist(event, prefix))
    # 2026-07-16 audit fix: publishing speed is governed by pub_opts rate,
    # not the HTTP request, so the cefputfile deadline is its own field.
    if "publish_timeout" in event:
        if not _is_number(event["publish_timeout"]) or event["publish_timeout"] <= 0:
            errors.append(f"{prefix}.publish_timeout must be a positive number")
    _validate_putfile_options(errors, prefix, event)
    return errors


def _validate_fib_event(
    event: dict, prefix: str, ctx: _EventCheckContext
) -> list[str]:
    """Validate fib_add/fib_del/fib_enable's shared route-programming shape.

    The three types differ only in the operation the handler performs, so
    they share one rule set; the protocol normalization is the same one the
    runtime route writer uses, keeping config-time and runtime acceptance
    aligned.
    """
    etype = event["type"]
    errors = _validate_required_fields(
        event, prefix, EVENT_SCHEMA[etype].required_fields
    )
    if "protocol" in event:
        try:
            normalize_route_protocol(event["protocol"])
        except (TypeError, ValueError):
            errors.append(
                f"{prefix}.protocol must be one of: "
                f"{', '.join(VALID_ROUTE_PROTOCOLS)}"
            )
    errors.extend(_validate_host_integer(event, prefix))
    return errors


def _validate_publication_event(
    event: dict, prefix: str, ctx: _EventCheckContext
) -> list[str]:
    """Validate put/pubsub_pub: required fields, then op-specific options.

    put's autotest guard is a config-level interaction (no_cli + results_json),
    which is why it needs ctx instead of only the event; that coupling is the
    reason the check lives here rather than inside _validate_put_options.
    """
    etype = event["type"]
    errors = _validate_required_fields(
        event, prefix, EVENT_SCHEMA[etype].required_fields
    )
    errors.extend(_validate_host_integer(event, prefix))
    if "uri" in event and not isinstance(event["uri"], str):
        errors.append(f"{prefix}.uri must be a string")
    if "file" in event and not isinstance(event["file"], str):
        errors.append(f"{prefix}.file must be a string")
    if etype == "put":
        _validate_put_options(errors, prefix, event)
        if event.get("repeat") and ctx.no_cli is True and ctx.results_json:
            errors.append(f"{prefix}.repeat is not supported for autotest put events")
    else:
        _validate_pubsub_options(errors, prefix, event, etype)
    errors.extend(_validate_repeat_allowlist(event, prefix))
    return errors


def _validate_ccninfo_event(
    event: dict, prefix: str, ctx: _EventCheckContext
) -> list[str]:
    """Validate a ccninfo event, including log-label and assert targets.

    The uri rule is stricter than other content ops because
    content_log_name/parse_content_log_name round-trip through
    safe_uri_label(); a URI that collapses to an empty label would make the
    event's own log unrecoverable.
    """
    errors = _validate_required_fields(
        event, prefix, EVENT_SCHEMA["ccninfo"].required_fields
    )
    errors.extend(_validate_host_integer(event, prefix))
    # timeout is not a supported ccninfo event option (ccninfo self-terminates
    # via CCNINFO_REPLY_TIMEOUT).
    if "timeout" in event:
        errors.append(
            f"{prefix}.timeout is not a supported ccninfo event option "
            "(ccninfo self-terminates via CCNINFO_REPLY_TIMEOUT)"
        )
    if "uri" in event:
        if not isinstance(event["uri"], str):
            errors.append(f"{prefix}.uri must be a string")
        elif not safe_uri_label(event["uri"]):
            # A root-only "ccnx:/" URI resolves to an empty safe_uri_label(),
            # which would break the per-command log-name round-trip
            # (content_log_name/parse_content_log_name) content_ops.py relies
            # on to find this event's own log file.
            errors.append(
                f"{prefix}.uri must not resolve to an empty log label "
                "(e.g. bare 'ccnx:/' root)"
            )
    _validate_ccninfo_options(errors, prefix, event)
    if "expected_responder" in event:
        er = event["expected_responder"]
        # Empty/whitespace-only would never match any responder name (exact
        # equality), making the opt-in assert always-fail — reject up front.
        if not isinstance(er, str) or not er.strip():
            errors.append(f"{prefix}.expected_responder must be a non-empty string")
    if "expected_route" in event:
        route = event["expected_route"]
        if (
            not isinstance(route, list)
            or not route
            or not all(isinstance(h, str) and h.strip() for h in route)
        ):
            errors.append(
                f"{prefix}.expected_route must be a non-empty list of "
                "non-empty strings"
            )
    errors.extend(_validate_repeat_allowlist(event, prefix))
    return errors


def _validate_get_event(
    event: dict, prefix: str, ctx: _EventCheckContext
) -> list[str]:
    """Validate get/pubsub_sub: the two consumer-side content ops.

    They share the host/uri shape but diverge on their option dicts
    (``get`` flags vs ``sub_opts``), which is why the option call is the only
    place these otherwise-identical rules split.
    """
    etype = event["type"]
    errors = _validate_required_fields(
        event, prefix, EVENT_SCHEMA[etype].required_fields
    )
    errors.extend(_validate_host_integer(event, prefix))
    if "uri" in event and not isinstance(event["uri"], str):
        errors.append(f"{prefix}.uri must be a string")
    if etype == "get":
        _validate_get_options(errors, prefix, event)
    else:
        _validate_pubsub_options(errors, prefix, event, etype)
    errors.extend(_validate_repeat_allowlist(event, prefix))
    return errors


def _validate_host_app_restart_event(
    event: dict, prefix: str, ctx: _EventCheckContext
) -> list[str]:
    """Validate host_app_restart: host selector, downtime_s, host_apps coverage.

    ``host`` is required (schema) and must name an existing host_apps: entry
    -- a host_app_restart with no configured host app would be a scheduler
    event that can never do anything (HostAppFleet.restart_host has nothing
    to stop/start), so that is rejected here rather than becoming a silent
    runtime no-op. ``host`` range (0..hosts-1) is NOT re-checked here: the
    generic _validate_host_range call in _validate_events already covers it
    for every typed event, same as every other per-type validator.

    2026-10-22: downtime_s must be finite, not merely >= 0 -- the handler's
    wait is a plain Event.wait(downtime_s); `_is_number(inf)` is True and
    `inf < 0` is False, so without this check an `.inf` downtime_s would
    pass _validate_number_option's bound check and then park the scheduler
    thread forever (same failure class monitoring.interval's isfinite guard
    exists to prevent).
    """
    errors = _validate_required_fields(
        event, prefix, EVENT_SCHEMA["host_app_restart"].required_fields
    )
    errors.extend(_validate_host_integer(event, prefix))
    if "downtime_s" in event:
        value = event["downtime_s"]
        try:
            is_finite = _is_number(value) and math.isfinite(value)
        except OverflowError:
            is_finite = False
        if not is_finite:
            errors.append(f"{prefix}.downtime_s must be a finite number")
        else:
            _validate_number_option(errors, prefix, event, "downtime_s")
    if (
        "host" in event
        and _is_int(event["host"])
        and not _host_apps_covers_host(ctx.host_apps, event["host"])
    ):
        errors.append(
            f"{prefix}.host has no host_apps entry covering it "
            "(host_app_restart requires a host_apps: entry whose hosts "
            "includes this host)"
        )
    return errors


# Dispatch table keyed by EventSchema type name. Drift between EventSchema and
# the validator is caught at import (same pattern as content_ops' _HANDLERS):
# a new event type must either get a validator or be mapped to a shared one
# before the module can load, instead of silently skipping all per-type rules.
_EVENT_VALIDATORS: dict[str, Callable[[dict, str, _EventCheckContext], list[str]]] = {
    "link_down": _validate_link_event,
    "link_up": _validate_link_event,
    "fib_add": _validate_fib_event,
    "fib_del": _validate_fib_event,
    "fib_enable": _validate_fib_event,
    "bw_set": _validate_bw_set_event,
    "compute_call": _validate_compute_call_event,
    "put": _validate_publication_event,
    "get": _validate_get_event,
    "pubsub_pub": _validate_publication_event,
    "pubsub_sub": _validate_get_event,
    "ccninfo": _validate_ccninfo_event,
    "host_app_restart": _validate_host_app_restart_event,
}

assert set(_EVENT_VALIDATORS) == set(event_types())


def _validate_restore_event(
    event: dict,
    idx: int,
    valid_event_types: tuple[str, ...],
    ctx: _EventCheckContext,
    host_count: Any,
) -> list[str]:
    """Validate the event a repeat form synthesizes at runtime.

    The scheduler builds this event with ``build_restore_event`` and fires it
    directly, so it never passes through the top-level loop in
    ``_validate_events``. Without
    this check an authoring mistake (for example restoring a link_down into a
    fib_add without the route fields) is accepted at config time and only
    surfaces as a handler KeyError mid-experiment. The restored event is
    therefore judged by exactly the rules a top-level typed event gets, with
    the restore path as its prefix; ``at`` is not re-checked because it is
    inherited from the original event and already validated there.

    The restored type is also held to the repeat allowlist that
    ``_REPEAT_ALLOWLIST_EVENT_TYPES`` defines: that set constrains the restore
    target as well as the original event, so an event such as link_down cannot
    restore into a publisher that FIB pre-programming never saw.

    2026-10-20: restore events were synthesized by the scheduler without
    validation (a link_down restored into fib_add passed validate_config and
    raised KeyError at runtime).

    The caller only invokes this for well-shaped restore forms; the existing
    repeat checks have already reported malformed ``restore``/``restore_type``
    values, so returning early here avoids duplicate messages.
    """
    repeat = event.get("repeat")
    if not isinstance(repeat, dict):
        return []
    if "restore" in repeat and not isinstance(repeat["restore"], dict):
        return []
    if (
        "restore_type" in repeat
        and repeat["restore_type"] not in valid_event_types
    ):
        return []

    restored = build_restore_event(event)
    if restored is None:
        return []

    prefix = f"events[{idx}].repeat.restore"
    restored_type = restored.get("type")
    if restored_type not in valid_event_types:
        return [f"{prefix}.type must be one of: {', '.join(valid_event_types)}"]
    # 2026-10-20 review fix: the allowlist gated only the original event's
    # type; the restore target must be gated too, or a link_down can restore
    # into a publisher FIB pre-programming never saw.
    if restored_type in _REPEAT_ALLOWLIST_EVENT_TYPES:
        return [f"{prefix}.type must not be a content event type or compute_call"]
    errors = _EVENT_VALIDATORS[restored_type](restored, prefix, ctx)
    errors.extend(_validate_host_range(restored, prefix, host_count))
    return errors


def _validate_events(errors, config):
    """Validate the ``events`` list: per-type rules plus cross-type repeat rules.

    Per-type field-shape and cross-field rules live in ``_EVENT_VALIDATORS``
    (see CONTEXT.md EventSchema for why link/bw_set do not use the schema's
    required_fields loop). The ``at``/``type`` envelope checks and the repeat
    checks that apply regardless of type stay here, in their original order.
    Appends messages to ``errors``; never raises on config data.
    """
    if "events" in config:
        if not isinstance(config["events"], list):
            errors.append("events must be a list")
        else:
            valid_event_types = event_types()
            host_count = config.get("hosts")
            ctx = _EventCheckContext(
                host_count=host_count,
                no_cli=config.get("no_cli"),
                results_json=config.get("results_json"),
                host_apps=config.get("host_apps"),
                ceforeemu_net=config.get("ceforeemu_net"),
            )
            for idx, event in enumerate(config["events"]):
                if not isinstance(event, dict):
                    errors.append(f"events[{idx}] must be a dict")
                    continue
                if "at" not in event:
                    errors.append(f"events[{idx}] missing required field 'at'")
                elif not _is_number(event["at"]) or event["at"] < 0:
                    errors.append(f"events[{idx}].at must be a non-negative number")
                if "type" not in event:
                    errors.append(f"events[{idx}] missing required field 'type'")
                elif event["type"] not in valid_event_types:
                    errors.append(
                        f"events[{idx}].type must be one of: {', '.join(valid_event_types)}"
                    )
                else:
                    prefix = f"events[{idx}]"
                    errors.extend(_EVENT_VALIDATORS[event["type"]](event, prefix, ctx))
                    # host range check applies across all typed events, after
                    # that type's own messages (order is part of the contract).
                    errors.extend(_validate_host_range(event, prefix, host_count))

                # Set when both restore forms are present on an event that
                # supports them; the restored event cannot be validated
                # because either form may be the author's intent.
                ambiguous_restore = False

                # repeat validation (all event types)
                if "repeat" in event:
                    rep = event["repeat"]
                    if not isinstance(rep, dict):
                        errors.append(f"events[{idx}].repeat must be a dict")
                    else:
                        if "interval" in rep:
                            if not _is_number(rep["interval"]) or rep["interval"] <= 0:
                                errors.append(
                                    f"events[{idx}].repeat.interval must be a positive number"
                                )
                        if "duration" in rep:
                            # 2026-10-20: duration with neither restore form is
                            # VALID by design. It expresses a change that is
                            # never recovered (e.g. a link that stays down), so
                            # reject only a malformed value, never the absence
                            # of a restore form.
                            if not _is_number(rep["duration"]) or rep["duration"] < 0:
                                errors.append(
                                    f"events[{idx}].repeat.duration must be a non-negative number"
                                )
                        if "count" in rep and rep["count"] is not None:
                            if not _is_int(rep["count"]) or rep["count"] < 1:
                                errors.append(
                                    f"events[{idx}].repeat.count must be a positive integer or null"
                                )
                        if "restore" in rep and not isinstance(rep["restore"], dict):
                            errors.append(
                                f"events[{idx}].repeat.restore must be a dict"
                            )
                        if (
                            "restore_type" in rep
                            and rep["restore_type"] not in valid_event_types
                        ):
                            errors.append(
                                f"events[{idx}].repeat.restore_type must be a valid event type"
                            )
                        # 2026-10-20: the scheduler silently prefers
                        # ``restore`` when both forms are present, so the
                        # author's intent is ambiguous. Allowlist types are
                        # excluded: their allowlist message already names both
                        # keys, so this one would only duplicate it.
                        if (
                            event.get("type") not in _REPEAT_ALLOWLIST_EVENT_TYPES
                            and "restore" in rep
                            and "restore_type" in rep
                        ):
                            errors.append(
                                f"events[{idx}].repeat.restore and "
                                "repeat.restore_type are mutually exclusive"
                            )
                            ambiguous_restore = True

                # Last, so the original event's messages keep their order.
                # Skip every repeat-allowlist type: their restore forms are
                # already rejected, so validating the restored event would only
                # duplicate that error.
                if (
                    not ambiguous_restore
                    and event.get("type") not in _REPEAT_ALLOWLIST_EVENT_TYPES
                ):
                    errors.extend(
                        _validate_restore_event(
                            event, idx, valid_event_types, ctx, host_count
                        )
                    )


def _validate_native_content_runner(errors, config):
    """Reject an empty native_content_runner path.

    2026-12-08 review fix: "" passed the flat str check and then meant "CLI
    path" (DisasterScenario treats a falsy path as unset), so a config whose
    only reason to set the key is to switch the runner on silently did not.
    null is the one way to say "CLI path". Whether the path exists is left to
    ContentOperationRunner.start(), which fails before any event fires: like
    every other path key here (topo_png, script_log, put file, host_apps
    argv), validation reads only the config, not the filesystem.
    """
    value = config.get("native_content_runner")
    if isinstance(value, str) and not value.strip():
        errors.append("native_content_runner must be a non-empty path or null")


# `ceforeemu-net bw` refuses rates outside these (ferrocef crates/net tc.rs
# MIN_MBIT/MAX_MBIT): under 0.001 Mbit tc's HTB rejects the rate with its
# 15k burst, and 1000 Mbit is the cap Mininet's TCLink also enforces. Mininet
# instead accepts 0 and warns above 1000, so only ceforeemu_net runs check.
_CEFOREEMU_NET_MIN_MBIT = 0.001
_CEFOREEMU_NET_MAX_MBIT = 1000.0
_CEFOREEMU_NET_BW_RANGE = (
    f"must be between {_CEFOREEMU_NET_MIN_MBIT:g} and "
    f"{_CEFOREEMU_NET_MAX_MBIT:g} Mbit with ceforeemu_net"
)


def _in_ceforeemu_net_bw_range(mbit: float) -> bool:
    return _CEFOREEMU_NET_MIN_MBIT <= mbit <= _CEFOREEMU_NET_MAX_MBIT


def _validate_ceforeemu_net_bw_args(errors, bw_args):
    """Reject `bw` entries ("nodeA,nodeB,mbps") ceforeemu-net would refuse.

    2026-12-08 review fix: these used to fail at `ceforeemu-net bw` during
    setup, after the network was built. An entry whose shape or number does
    not parse is left to parse_bw_args, which already reports it.
    """
    if not isinstance(bw_args, list):
        return
    for entry in bw_args:
        parts = entry.split(",") if isinstance(entry, str) else []
        if len(parts) != 3:
            continue
        try:
            mbit = float(parts[2])
        except ValueError:
            continue
        if not _in_ceforeemu_net_bw_range(mbit):
            errors.append(f"bw {entry}: bandwidth {_CEFOREEMU_NET_BW_RANGE}")


def _validate_ceforeemu_net(errors, config):
    """Reject an empty ceforeemu_net path and what that backend cannot build.

    "" would mean "Mininet" downstream (a falsy path is unset), so a config
    whose only reason to set the key is to switch backends would silently not;
    null is the one way to say Mininet, as for native_content_runner.

    2026-12-08: bridges and ext attach the root namespace or a physical
    interface to the running topology, through Mininet's root Node and host
    pid. The ceforeemu-net backend does not port those paths yet, so a run
    that asks for them fails here, before any network exists, instead of
    failing halfway through setup. The CLI-only --bridge flag never reaches
    this dict; cli.bootstrap rejects it.
    """
    value = config.get("ceforeemu_net")
    if isinstance(value, str) and not value.strip():
        errors.append("ceforeemu_net must be a non-empty path or null")
        return
    if not value:
        return
    for key in ("bridges", "ext"):
        if config.get(key):
            errors.append(f"{key} is not supported with ceforeemu_net yet")
    # bw_set events are checked with the other bw_set rules, through
    # _EventCheckContext.ceforeemu_net, so their repeat restores are too.
    _validate_ceforeemu_net_bw_args(errors, config.get("bw"))


def validate_config(config: dict[str, Any]) -> list[str]:
    """Validate configuration and return list of errors.

    Args:
        config: Configuration dictionary to validate.

    Returns:
        List of error messages. Empty if valid.
    """
    errors: list[str] = []

    _validate_flat_keys(errors, config)

    if "host_degree_max" in config:
        min_val = config.get("host_degree_min", 1)
        if not _is_int(min_val):
            min_val = 1
        if _is_int(config["host_degree_max"]):
            if config["host_degree_max"] < min_val:
                errors.append("host_degree_max must be >= host_degree_min")

    if "legacy_layout" in config:
        errors.append("legacy_layout has been removed; use output_dir and num instead")

    if "cefnetd_timeout" in config:
        value = config["cefnetd_timeout"]
        if not _is_number(value) or value <= 0:
            errors.append("cefnetd_timeout must be a positive number")

    _validate_native_content_runner(errors, config)
    _validate_ceforeemu_net(errors, config)

    _validate_cache_config(errors, config, config.get("hosts"))
    _validate_forwarding_config(errors, config)

    _validate_failure_scenarios(errors, config)

    _validate_bridges(errors, config)

    _validate_links(errors, config)

    _validate_prefix_routes(errors, config)

    if "warmup_gets" in config:
        wg = config["warmup_gets"]
        if not isinstance(wg, list):
            errors.append("warmup_gets must be a list")
        else:
            for idx, entry in enumerate(wg):
                if not isinstance(entry, dict):
                    errors.append(f"warmup_gets[{idx}] must be a dict")
                    continue
                if "host" not in entry or not _is_int(entry["host"]):
                    errors.append(f"warmup_gets[{idx}].host must be an integer")
                if "uri" not in entry or not isinstance(entry["uri"], str):
                    errors.append(f"warmup_gets[{idx}].uri must be a string")

    _validate_events(errors, config)

    if "monitoring" in config:
        mon = config["monitoring"]
        if not isinstance(mon, dict):
            errors.append("monitoring must be a dict")
        else:
            if "interval" in mon:
                iv = mon["interval"]
                # 2026-09-02 fail-closed fix: `.inf` used to pass the
                # "positive number" check and then reach
                # Monitor._stop_event.wait(timeout=inf), which never wakes,
                # so the monitor collected once and then hung forever. Mirror
                # the command_timeout guard below: isfinite excludes inf/nan,
                # and math.isfinite(10**309) raises OverflowError (huge int →
                # float overflow), so wrap in try/except.
                try:
                    iv_ok = _is_number(iv) and math.isfinite(iv) and iv > 0
                except OverflowError:
                    iv_ok = False
                if not iv_ok:
                    errors.append("monitoring.interval must be a positive finite number")
            if "command_timeout" in mon:
                ct = mon["command_timeout"]
                # isfinite excludes inf/nan: a non-finite per-command timeout
                # passed straight through to subprocess would either hang
                # forever or raise deep inside the collection thread instead
                # of failing validation up front.
                # math.isfinite(10**309) raises OverflowError (huge int →
                # float overflow), so wrap in try/except.
                try:
                    is_finite = _is_number(ct) and math.isfinite(ct) and ct > 0
                except OverflowError:
                    is_finite = False
                if not is_finite:
                    errors.append(
                        "monitoring.command_timeout must be a positive finite number"
                    )
            valid_monitor_types = ("cefstatus", "csmgrstatus", "ccninfo")
            targets = mon.get("targets", [])
            host_count = config.get("hosts")
            if not isinstance(targets, list):
                errors.append("monitoring.targets must be a list")
            else:
                for idx, target in enumerate(targets):
                    if not isinstance(target, dict):
                        errors.append(f"monitoring.targets[{idx}] must be a dict")
                        continue
                    if "type" not in target:
                        errors.append(
                            f"monitoring.targets[{idx}] missing required field 'type'"
                        )
                    elif target["type"] not in valid_monitor_types:
                        errors.append(
                            f"monitoring.targets[{idx}].type must be one of: "
                            f"{', '.join(valid_monitor_types)}"
                        )
                    if "target_host" in target:
                        th = target["target_host"]
                        if not isinstance(th, str) or not th:
                            errors.append(
                                f"monitoring.targets[{idx}].target_host must be a non-empty string"
                            )
                    # command_timeout is a monitoring-level key, not a
                    # per-target key. Reject it on any target to prevent
                    # silent misconfiguration.
                    if "command_timeout" in target:
                        errors.append(
                            f"monitoring.targets[{idx}].command_timeout is a "
                            "monitoring-level key, not a per-target key"
                        )

                    # hosts: generic to every target type. A bad shape here
                    # today either silently collects nothing (_resolve_hosts
                    # returns []) or crashes the monitor thread, so shape and
                    # bool-exclusion are always checked; the 0..hosts-1 range
                    # check only runs when host_count is itself a known
                    # integer (config["hosts"] may be absent/invalid when
                    # monitoring is validated standalone).
                    if "hosts" in target:
                        hosts_val = target["hosts"]
                        if hosts_val in ("all", "cache"):
                            pass
                        elif not isinstance(hosts_val, list) or not all(
                            _is_int(h) for h in hosts_val
                        ):
                            errors.append(
                                f"monitoring.targets[{idx}].hosts must be "
                                "'all', 'cache', or a list of integers"
                            )
                        elif _is_int(host_count):
                            for h in hosts_val:
                                if h < 0 or h >= host_count:
                                    errors.append(
                                        f"monitoring.targets[{idx}].hosts contains "
                                        f"out-of-range host index {h}"
                                    )

                    if target.get("type") == "ccninfo":
                        if "uri" not in target:
                            errors.append(
                                f"monitoring.targets[{idx}] missing required field 'uri'"
                            )
                        elif not isinstance(target["uri"], str):
                            errors.append(
                                f"monitoring.targets[{idx}].uri must be a string"
                            )
                        elif not target["uri"].strip():
                            errors.append(
                                f"monitoring.targets[{idx}].uri must be a "
                                "non-empty/non-whitespace string"
                            )
                        _validate_ccninfo_options(
                            errors, f"monitoring.targets[{idx}]", target
                        )
                        # expected_responder/expected_route are opt-in
                        # per-event asserts (content_ops.py records a
                        # responder_matched/route_matched verdict for a
                        # single ccninfo event); a recurring monitor target
                        # has no per-call "expected" outcome to assert
                        # against, so these fields are rejected here rather
                        # than silently ignored at runtime.
                        if "expected_responder" in target:
                            errors.append(
                                f"monitoring.targets[{idx}].expected_responder is "
                                "not supported on monitor targets (assert options "
                                "are event-only)"
                            )
                        if "expected_route" in target:
                            errors.append(
                                f"monitoring.targets[{idx}].expected_route is not "
                                "supported on monitor targets (assert options are "
                                "event-only)"
                            )

    _validate_host_apps(errors, config)

    if "addressing" in config:
        addr = config["addressing"]
        if not isinstance(addr, dict):
            errors.append("addressing must be a dict")
        else:
            if "network_cidr" in addr:
                val = addr["network_cidr"]
                if not isinstance(val, str):
                    errors.append("addressing.network_cidr must be a string")
                else:
                    try:
                        net = ipaddress.ip_network(val, strict=False)
                        if net.prefixlen != 16:
                            errors.append(
                                f"addressing.network_cidr must be an IPv4 /16 network "
                                f"(got /{net.prefixlen})"
                            )
                    except ValueError:
                        errors.append(
                            f"addressing.network_cidr must be a valid CIDR (got {val!r})"
                        )

    if "routing" in config:
        routing = config["routing"]
        if not isinstance(routing, dict):
            errors.append("routing must be a dict")
        else:
            strategy = routing.get("strategy", "dijkstra")
            valid_routing = ("dijkstra", "shortest_path", "ecmp")
            if strategy not in valid_routing:
                errors.append(f"routing.strategy must be one of {valid_routing}")
            if "k" in routing:
                if not _is_int(routing["k"]) or routing["k"] < 1:
                    errors.append("routing.k must be a positive integer")

    if "debug" in config:
        debug = config["debug"]
        if not isinstance(debug, (bool, dict)):
            errors.append("debug must be a boolean or dict")
        elif isinstance(debug, dict):
            artifacts = debug.get("artifacts", [])
            if not isinstance(artifacts, list):
                errors.append("debug.artifacts must be a list")
            else:
                _valid_artifacts = {"node_dirs", "fib_dump"}
                for art in artifacts:
                    if art not in _valid_artifacts:
                        errors.append(
                            f"debug.artifacts contains unknown artifact: {art!r}"
                        )
            if "output_subdir" in debug and not isinstance(debug["output_subdir"], str):
                errors.append("debug.output_subdir must be a string")

    return errors


def validate_merged_args(args: Any) -> list[str]:
    """Validate the merged args namespace (after CLI overrides applied).

    Builds a config-like dict from the args namespace and delegates to
    validate_config.  Only includes keys that are present on args to avoid
    false positives for optional parameters.

    Args:
        args: argparse Namespace object after merge_cli_and_config.

    Returns:
        List of error messages. Empty if valid.
    """
    scalar_keys = scalar_option_keys()
    structured_keys = structured_option_keys()

    config: dict[str, Any] = {}
    for key in scalar_keys:
        # 2026-07-09 bug fix (audit follow-up to 73ca40b): this loop used to
        # gate on `val is not None or key in nullable_keys`, so a present
        # None for a NON-nullable scalar (e.g. "hosts: null" in YAML) was
        # silently dropped before validate_config ever saw it — bootstrap
        # exited 0 on a config that validate_config({"hosts": None}) rejects
        # outright. Scalar keys can't use B1's plain hasattr-is-presence
        # reasoning directly: most are argparse CLI options (cli_allowed=True)
        # whose attribute always exists post-parse regardless of whether the
        # value came from CLI, config, or the parser's own default, so
        # hasattr alone doesn't distinguish "provided" from "never touched".
        # What makes forwarding safe here is a table invariant, verified
        # empirically across every CLI block (linear/mesh/disaster/connect):
        # every non-nullable cli_allowed=True scalar OptionSpec has a real
        # (non-None) argparse default, so args.<key> can be None post-merge
        # only if merge_cli_and_config copied an explicit config null onto
        # it. The one violation was "num" (argparse default None, not marked
        # nullable), fixed above by marking it nullable=True — None is num's
        # genuine "no experiment number" state, not a validation error.
        # cli_allowed=False scalars (e.g. cefnetd_timeout) never enter any
        # parser, so for them hasattr IS genuine config-presence evidence —
        # the same mechanism the structured loop below relies on.
        # Nullable keys already tolerate None in validate_config, so
        # forwarding is a no-op for them; non-nullable keys now correctly
        # surface an explicit config null as an error instead of losing it.
        if hasattr(args, key):
            config[key] = getattr(args, key)
    for key in structured_keys:
        # 2026-07-09 bug fix: present-but-empty structured blocks ({} / null /
        # []) must reach validate_config — ADR-0002 requires rejecting
        # failure_scenarios: {} and failure_scenarios: null because they look
        # like unfinished configuration blocks. The old `if val:` truthiness
        # check silently dropped every falsy-but-present value (empty dict,
        # None, empty list) before validate_config ever saw it, so bootstrap
        # exited 0 on a config that should have failed. Presence on args
        # (hasattr) is the correct gate: for the config-only, cli_allowed=False
        # keys, merge_cli_and_config only sets the attribute when the key is
        # actually present in the loaded config file, so hasattr is genuine
        # evidence of presence. The exceptions are bw/ext (CLI append options
        # whose argparse default [] makes the attribute always exist); their
        # empty list validates vacuously, so forwarding it is harmless.
        if hasattr(args, key):
            config[key] = getattr(args, key)

    return validate_config(config)
