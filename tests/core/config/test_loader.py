"""Tests for src.core.config.loader."""

import argparse
import itertools
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.cli.args import (
    add_common_args,
    add_connect_args,
    add_debug_args,
    add_disaster_args,
    add_mesh_args,
)
from src.core.config.validator import config_option_keys
from src.core.config.loader import (
    _FLAT_SPECS,
    OPTION_SPECS,
    load_config,
    merge_cli_and_config,
    validate_config,
    validate_merged_args,
    warn_ccninfo_monitor_interval,
    warn_ignored_legacy_content_keys,
)


# ── load_config ──


def test_load_none_returns_empty():
    assert load_config(None) == {}


def test_load_empty_string_returns_empty():
    assert load_config("") == {}


def test_load_json_file(tmp_path):
    p = tmp_path / "test.json"
    p.write_text('{"hosts": 5}')
    assert load_config(p) == {"hosts": 5}


def test_load_yaml_file(tmp_path):
    p = tmp_path / "test.yaml"
    p.write_text("hosts: 5\nseed: 42\n")
    cfg = load_config(p)
    assert cfg["hosts"] == 5
    assert cfg["seed"] == 42


def test_load_missing_file_exits():
    with pytest.raises(SystemExit, match="config file not found"):
        load_config("/nonexistent/path.json")


def test_load_invalid_json_exits(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{invalid json")
    with pytest.raises(SystemExit, match="failed to parse JSON"):
        load_config(p)


# ── validate_config ──


def test_validate_minimal_valid():
    errors = validate_config({"hosts": 5, "switches": 3})
    assert errors == []


def test_validate_empty_config():
    errors = validate_config({})
    assert errors == []


def test_validate_hosts_below_min():
    errors = validate_config({"hosts": 2})
    assert any("hosts" in e for e in errors)


def test_validate_hosts_non_integer():
    errors = validate_config({"hosts": "five"})
    assert any("hosts" in e for e in errors)


def test_validate_switches_below_min():
    errors = validate_config({"switches": 1})
    assert any("switches" in e for e in errors)


def test_legacy_content_keys_are_not_validated():
    errors = validate_config(
        {
            "puts": "not-a-list",
            "gets": [{"host": "bad", "sub_opts": "bad"}],
            "auto": {"consumers": object()},
        }
    )
    assert not any("puts" in e or "gets" in e or "auto" in e for e in errors)


def test_warn_ignored_legacy_content_keys(capsys):
    warned = warn_ignored_legacy_content_keys(
        {"puts": "bad", "gets": [], "auto": {"bad": object()}}
    )
    captured = capsys.readouterr()
    assert warned is True
    assert "auto" in captured.err
    assert "gets" in captured.err
    assert "puts" in captured.err
    assert "Use events" in captured.err


def test_warn_ignored_legacy_content_keys_noop(capsys):
    warned = warn_ignored_legacy_content_keys({"events": []})
    captured = capsys.readouterr()
    assert warned is False
    assert captured.err == ""


def test_validate_events_invalid_type():
    errors = validate_config({"events": [{"at": 5, "type": "explode"}]})
    assert any("type" in e for e in errors)


def test_validate_events_link_down_nodes():
    errors = validate_config({"events": [{"at": 5, "type": "link_down", "nodes": [1]}]})
    assert any("nodes" in e and "2 elements" in e for e in errors)


@pytest.mark.parametrize("etype", ["link_down", "link_up", "bw_set"])
@pytest.mark.parametrize(
    "nodes, expected",
    [
        ([1], "events[0].nodes must be a list of 2 elements"),
        ("1,2", "events[0].nodes must be a list of 2 elements"),
        (["a", 1], "events[0].nodes must be a list of 2 host indices"),
    ],
)
def test_validate_events_nodes_wording_separates_shape_from_element_type(
    etype, nodes, expected
):
    """Every nodes-bearing event type words a wrong-shape list and a
    non-integer element differently, so the message alone says which is wrong."""
    event = {"at": 5, "type": etype, "nodes": nodes, "bandwidth": 1}
    errors = validate_config({"events": [event]})
    assert expected in errors


def test_validate_events_fib_del_missing_fields():
    errors = validate_config({"events": [{"at": 5, "type": "fib_del"}]})
    assert any("host" in e for e in errors)
    assert any("prefix" in e for e in errors)


def test_validate_cache_config_invalid_strategy():
    errors = validate_config({"cache_config": {"strategy": "nonexistent"}})
    assert any("strategy" in e for e in errors)


def test_validate_cache_config_default_rct_ms():
    errors = validate_config({"cache_config": {"default": {"default_rct_ms": 500}}})
    assert any("default_rct_ms" in e for e in errors)


def test_validate_failure_scenarios_simple():
    errors = validate_config({"failure_scenarios": {"strategy": "simple"}})
    assert any("simple" in e for e in errors)


def test_validate_failure_scenarios_cyclic_no_cycles():
    errors = validate_config({"failure_scenarios": {"strategy": "cyclic"}})
    assert any("cycles" in e for e in errors)


def test_validate_monitoring():
    errors = validate_config({"monitoring": {"interval": -1}})
    assert any("interval" in e for e in errors)


# 2026-09-02 fail-closed fix: inf/nan/overflowing interval must be rejected
# by validation, not silently accepted and then passed to Monitor (where
# inf would never fire and nan sorts unpredictably). The exact message is
# asserted so the diagnostic stays stable for users grepping output.
@pytest.mark.parametrize(
    "interval",
    [float("inf"), float("nan"), 10**309],
    ids=["inf", "nan", "int_overflow"],
)
def test_validate_monitoring_interval_non_finite(interval):
    errors = validate_config({"monitoring": {"interval": interval}})
    assert "monitoring.interval must be a positive finite number" in errors


def test_validate_monitoring_targets_invalid_type():
    errors = validate_config({"monitoring": {"targets": [{"type": "nonexistent"}]}})
    assert any("type" in e for e in errors)


# ── host_apps ──
# Exact-match assertions per project convention (docs/runbooks/mutation-testing.md):
# substring-loop asserts let mutants through, so these check the literal message.


def test_validate_host_apps_missing_hosts():
    errors = validate_config({"host_apps": [{"argv": ["noop"]}]})
    assert "host_apps[0] missing required field 'hosts'" in errors


def test_validate_host_apps_missing_argv():
    errors = validate_config({"host_apps": [{"hosts": [0]}]})
    assert "host_apps[0] missing required field 'argv'" in errors


def test_validate_host_apps_hosts_wrong_type():
    errors = validate_config({"host_apps": [{"hosts": "cache", "argv": ["noop"]}]})
    assert "host_apps[0].hosts must be 'all' or a list of integers" in errors


def test_validate_host_apps_hosts_out_of_range():
    errors = validate_config(
        {"hosts": 3, "host_apps": [{"hosts": [5], "argv": ["noop"]}]}
    )
    assert "host_apps[0].hosts contains out-of-range host index 5" in errors


def test_validate_host_apps_hosts_range_skipped_without_known_host_count():
    # host_count unknown (no top-level "hosts") -> cannot judge range, so no
    # out-of-range error is raised even for an index that would be invalid
    # under the default host count.
    errors = validate_config({"host_apps": [{"hosts": [50], "argv": ["noop"]}]})
    assert errors == []


def test_validate_host_apps_argv_empty_list():
    errors = validate_config({"host_apps": [{"hosts": [0], "argv": []}]})
    assert "host_apps[0].argv must be a non-empty list of strings" in errors


def test_validate_host_apps_argv_non_string_element():
    errors = validate_config({"host_apps": [{"hosts": [0], "argv": ["ok", 1]}]})
    assert "host_apps[0].argv must be a non-empty list of strings" in errors


def test_validate_host_apps_cwd_non_string():
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "cwd": 1}]}
    )
    assert "host_apps[0].cwd must be a string" in errors


def test_validate_host_apps_unknown_key():
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "bogus": 1}]}
    )
    assert (
        "host_apps[0] has unsupported keys: bogus "
        "(allowed: argv, cwd, env, hosts, log)" in errors
    )


def test_validate_host_apps_env_non_string_value():
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "env": {"K": 1}}]}
    )
    assert "host_apps[0].env must be a dict of string keys to string values" in errors


def test_validate_host_apps_env_key_with_equals():
    """A key containing '=' is not a POSIX name and must be rejected."""
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "env": {"K=V": "1"}}]}
    )
    assert (
        "host_apps[0].env has invalid keys: K=V "
        "(keys must match [A-Za-z_][A-Za-z0-9_]*)" in errors
    )


def test_validate_host_apps_env_key_starts_with_dash():
    """2026-10-22: "env -X=1 ..." is parsed by GNU env as an option, not an
    assignment -- a leading '-' must be rejected here, before argv."""
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "env": {"-X": "1"}}]}
    )
    assert (
        "host_apps[0].env has invalid keys: -X "
        "(keys must match [A-Za-z_][A-Za-z0-9_]*)" in errors
    )


def test_validate_host_apps_env_key_starts_with_digit():
    """A POSIX name cannot start with a digit."""
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "env": {"1X": "1"}}]}
    )
    assert (
        "host_apps[0].env has invalid keys: 1X "
        "(keys must match [A-Za-z_][A-Za-z0-9_]*)" in errors
    )


def test_validate_host_apps_env_key_with_internal_dash():
    """A dash anywhere in the key, not just leading, is still not POSIX."""
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "env": {"A-B": "1"}}]}
    )
    assert (
        "host_apps[0].env has invalid keys: A-B "
        "(keys must match [A-Za-z_][A-Za-z0-9_]*)" in errors
    )


def test_validate_host_apps_env_key_empty():
    """An empty key was already rejected before the POSIX-name check; still is."""
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "env": {"": "1"}}]}
    )
    assert (
        "host_apps[0].env has invalid keys:  "
        "(keys must match [A-Za-z_][A-Za-z0-9_]*)" in errors
    )


def test_validate_host_apps_log_requires_a_per_host_placeholder_for_multiple_hosts():
    """A bare log path shared by several hosts has nothing to disambiguate them."""
    errors = validate_config(
        {"host_apps": [{"hosts": [0, 1], "argv": ["noop"], "log": "app.log"}]}
    )
    assert (
        "host_apps[0].log must contain one of {node}, {node_dir}, "
        "{cefore_conf_dir} when hosts is 'all' or more than one host" in errors
    )


def test_validate_host_apps_log_requires_a_per_host_placeholder_for_all():
    """Same requirement as the multi-host-list case, for hosts: "all"."""
    errors = validate_config(
        {"host_apps": [{"hosts": "all", "argv": ["noop"], "log": "app.log"}]}
    )
    assert (
        "host_apps[0].log must contain one of {node}, {node_dir}, "
        "{cefore_conf_dir} when hosts is 'all' or more than one host" in errors
    )


def test_validate_host_apps_log_t0_ms_placeholder_alone_is_still_rejected():
    """{t0_ms} is the same value for every host in one experiment, so unlike
    {node}/{node_dir}/{cefore_conf_dir} it cannot disambiguate a shared
    multi-host log path -- it must not satisfy this requirement."""
    errors = validate_config(
        {"host_apps": [{"hosts": [0, 1], "argv": ["noop"], "log": "{t0_ms}/app.log"}]}
    )
    assert (
        "host_apps[0].log must contain one of {node}, {node_dir}, "
        "{cefore_conf_dir} when hosts is 'all' or more than one host" in errors
    )


def test_validate_host_apps_log_node_dir_placeholder_satisfies_multiple_hosts():
    """{node_dir} alone (no {node}) is accepted: it also varies per host."""
    errors = validate_config(
        {
            "host_apps": [
                {"hosts": [0, 1], "argv": ["noop"], "log": "{node_dir}/app.log"}
            ]
        }
    )
    assert errors == []


def test_validate_host_apps_log_cefore_conf_dir_placeholder_satisfies_all_hosts():
    """{cefore_conf_dir} alone also satisfies the per-host requirement."""
    errors = validate_config(
        {
            "host_apps": [
                {"hosts": "all", "argv": ["noop"], "log": "{cefore_conf_dir}/app.log"}
            ]
        }
    )
    assert errors == []


def test_validate_host_apps_log_single_host_does_not_require_a_placeholder():
    """A single host never shares its log path, so no placeholder is required."""
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "log": "app.log"}]}
    )
    assert errors == []


def test_validate_host_apps_log_non_string():
    errors = validate_config(
        {"host_apps": [{"hosts": [0], "argv": ["noop"], "log": 1}]}
    )
    assert "host_apps[0].log must be a string" in errors


def test_validate_host_apps_not_a_list():
    errors = validate_config({"host_apps": {"hosts": [0]}})
    assert "host_apps must be a list" in errors


def test_validate_host_apps_entry_not_a_dict():
    errors = validate_config({"host_apps": ["nope"]})
    assert "host_apps[0] must be a dict" in errors


def test_validate_host_apps_valid_minimal():
    errors = validate_config(
        {
            "hosts": 3,
            "host_apps": [
                {"hosts": [0, 1], "argv": ["noop"], "log": "{node}.log"}
            ],
        }
    )
    assert errors == []


def test_validate_host_apps_valid_with_env_and_cwd():
    errors = validate_config(
        {
            "hosts": 3,
            "host_apps": [
                {
                    "hosts": "all",
                    "argv": ["./agent"],
                    "cwd": "{node_dir}",
                    "env": {"CEFORE_DIR": "{cefore_conf_dir}"},
                    "log": "{node}.log",
                }
            ],
        }
    )
    assert errors == []


def test_validate_bridges_missing_fields():
    errors = validate_config({"bridges": [{}]})
    assert any("switch" in e for e in errors)
    assert any("root_ip" in e for e in errors)
    assert any("local_routes" in e for e in errors)


def test_validate_seed_non_integer():
    errors = validate_config({"seed": "abc"})
    assert any("seed" in e for e in errors)


def test_validate_seed_null_valid():
    errors = validate_config({"seed": None})
    assert not any("seed" in e for e in errors)


def test_validate_k_below_min():
    errors = validate_config({"k": 0})
    assert any("k" in e for e in errors)


def test_validate_host_degree_max_less_than_min():
    errors = validate_config({"host_degree_min": 3, "host_degree_max": 1})
    assert any("host_degree_max" in e for e in errors)


def test_validate_duration_negative():
    errors = validate_config({"duration": -1})
    assert any("duration" in e for e in errors)


def test_validate_no_cli_non_boolean():
    errors = validate_config({"no_cli": "yes"})
    assert any("no_cli" in e for e in errors)


def test_validate_results_json_non_string():
    errors = validate_config({"results_json": 123})
    assert any("results_json" in e for e in errors)


def test_validate_cache_default_rct_ms_too_low():
    errors = validate_config({"cache_default_rct_ms": 500})
    assert any("cache_default_rct_ms" in e for e in errors)


def test_validate_events_valid():
    errors = validate_config(
        {
            "events": [
                {"at": 5, "type": "link_down", "nodes": [1, 2]},
                {
                    "at": 10,
                    "type": "fib_del",
                    "host": 3,
                    "prefix": "ccnx:/test",
                    "next_hop": "192.168.0.1",
                },
            ]
        }
    )
    assert errors == []


def test_validate_failure_scenarios_simple_valid():
    errors = validate_config(
        {
            "failure_scenarios": {
                "strategy": "simple",
                "simple": {"interval": 10, "duration": 5, "count": 2},
            }
        }
    )
    assert errors == []


def test_validate_failure_scenarios_cyclic_valid():
    errors = validate_config(
        {
            "failure_scenarios": {
                "strategy": "cyclic",
                "cycles": [{"interval": 10, "duration": 5, "count": 2}],
            }
        }
    )
    assert errors == []


def test_validate_cache_config_nodes():
    errors = validate_config(
        {
            "cache_config": {
                "nodes": [{"id": [1, 3], "capacity": 1000, "algorithm": "LRU"}]
            }
        }
    )
    assert errors == []


def test_validate_cache_config_invalid_algorithm():
    errors = validate_config({"cache_config": {"default": {"algorithm": "RANDOM"}}})
    assert any("algorithm" in e for e in errors)


def test_validate_monitoring_valid():
    errors = validate_config(
        {
            "monitoring": {
                "interval": 5,
                "targets": [{"type": "cefstatus"}],
            }
        }
    )
    assert errors == []


def test_validate_bridges_valid():
    errors = validate_config(
        {
            "bridges": [
                {
                    "switch": 0,
                    "root_ip": "10.0.0.1/24",
                    "local_routes": "192.168.0.0/16",
                }
            ]
        }
    )
    assert errors == []


def test_validate_example_json():
    example = Path("config/examples/example.json")
    if example.exists():
        cfg = load_config(example)
        errors = validate_config(cfg)
        assert errors == [], f"example.json validation errors: {errors}"


# ── merge_cli_and_config ──


def _make_args(**kwargs):
    defaults = {
        "hosts": None,
        "switches": None,
        "seed": None,
        "k": None,
        "bw": "",
        "ext": "",
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _make_merge_parser():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--hosts", type=int, default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--switches", type=int, default=None)
    parser.add_argument("--k", type=int, default=None)
    parser.add_argument("--results_json", default=None)
    parser.add_argument("--topo_png", default="default.png")
    parser.add_argument("--bw", default="")
    parser.add_argument("--ext", default="")
    return parser


def test_merge_applies_config_values():
    parser = _make_merge_parser()
    args = parser.parse_args([])
    merge_cli_and_config(args, {"hosts": 10, "seed": 42}, parser)
    assert args.hosts == 10
    assert args.seed == 42


def test_merge_cli_precedence():
    parser = _make_merge_parser()
    args = parser.parse_args(["--hosts", "5"])
    merge_cli_and_config(args, {"hosts": 10}, parser)
    assert args.hosts == 5


def test_merge_cli_precedence_with_parser():
    """When parser is provided, CLI values override config values."""
    parser = _make_merge_parser()

    # CLI sets hosts=5, config has hosts=10 -> CLI wins
    args = parser.parse_args(["--hosts", "5"])
    merge_cli_and_config(args, {"hosts": 10, "seed": 42}, parser=parser)
    assert args.hosts == 5  # CLI wins
    assert args.seed == 42  # config applied (CLI was default)


def test_merge_null_means_default():
    """_NULL_MEANS_DEFAULT keys: config null should not override."""
    parser = _make_merge_parser()

    args = parser.parse_args([])
    merge_cli_and_config(args, {"seed": None, "results_json": None}, parser=parser)
    assert args.seed is None  # null in _NULL_MEANS_DEFAULT -> skip
    assert args.results_json is None


def test_merge_null_means_default_includes_topo_png_from_spec():
    """Nullable OptionSpec entries drive config-null-as-default behavior."""
    parser = _make_merge_parser()

    args = parser.parse_args([])
    merge_cli_and_config(args, {"topo_png": None}, parser=parser)
    assert args.topo_png == "default.png"


def test_merge_bw_string_to_list():
    parser = _make_merge_parser()
    args = _make_args(bw="1,2,10")
    merge_cli_and_config(args, {}, parser)
    assert args.bw == ["1,2,10"]


def test_merge_ext_string_to_list():
    parser = _make_merge_parser()
    args = _make_args(ext="h0,eth1")
    merge_cli_and_config(args, {}, parser)
    assert args.ext == ["h0,eth1"]


def test_merge_cache_config_applied():
    parser = _make_merge_parser()
    args = _make_args()
    merge_cli_and_config(args, {"cache_config": {"strategy": "manual"}}, parser)
    assert args.cache_config == {"strategy": "manual"}


def test_merge_forwarding_config_defaults_to_flooding():
    parser = _make_merge_parser()
    args = _make_args()
    merge_cli_and_config(args, {}, parser)
    assert args.forwarding_config == {"default": "flooding"}


def test_merge_forwarding_config_applied():
    parser = _make_merge_parser()
    args = _make_args()
    config = {
        "forwarding_config": {
            "default": "shortest_path",
            "nodes": [{"id": [1], "strategy": "flooding"}],
        }
    }
    merge_cli_and_config(args, config, parser)
    assert args.forwarding_config == config["forwarding_config"]


# ── additional validate_config coverage ──


def test_validate_host_degree_min_invalid():
    errors = validate_config({"host_degree_min": "three"})
    assert any("host_degree_min" in e for e in errors)


def test_validate_host_degree_min_below_one():
    errors = validate_config({"host_degree_min": 0})
    assert any("host_degree_min" in e for e in errors)


def test_validate_host_degree_max_non_integer():
    errors = validate_config({"host_degree_max": "five"})
    assert any("host_degree_max" in e for e in errors)


def test_validate_host_degree_max_non_integer_emits_once():
    errors = validate_config({"host_degree_max": "two"})
    assert errors.count("host_degree_max must be an integer") == 1


def test_option_specs_are_canonical_source_for_flat_view():
    """The old _FLAT_SPECS view must be derived from the canonical table."""
    flat_keys = [spec.key for spec in _FLAT_SPECS]

    assert "host_degree_max" in flat_keys
    assert "topo_png" in flat_keys
    assert "topo_layout" in flat_keys
    assert OPTION_SPECS["topo_layout"].choices == ("spring", "kamada_kawai", "circular")
    assert OPTION_SPECS["cache_config"].kind == "structured"


def test_forwarding_config_option_spec_excludes_special_merge():
    spec = OPTION_SPECS["forwarding_config"]
    assert spec.kind == "structured"
    assert spec.config_allowed
    assert not spec.cli_allowed
    assert spec.block == ("disaster", "connect")
    assert spec.default == {"default": "flooding"}
    assert spec.special_config_merge
    assert "forwarding_config" not in config_option_keys()


def test_debug_option_specs_match_argparse_identity():
    parser = argparse.ArgumentParser()
    add_debug_args(parser)
    actions = {action.dest: action for action in parser._actions}

    debug_spec = OPTION_SPECS["debug"]
    assert debug_spec.flag == "--debug"
    assert debug_spec.action == "store_true"
    assert debug_spec.cli_allowed
    assert debug_spec.block == ("debug",)
    assert debug_spec.help == actions["debug"].help

    artifact_spec = OPTION_SPECS["debug_artifact"]
    artifact_action = actions["debug_artifact"]
    assert artifact_spec.flag == "--debug-artifact"
    assert artifact_spec.action == "append"
    assert artifact_spec.choices == tuple(artifact_action.choices)
    assert artifact_spec.metavar == artifact_action.metavar
    assert artifact_spec.help == artifact_action.help


def test_config_option_keys_preserves_current_order_and_excludes_special_merge():
    assert config_option_keys() == (
        "hosts",
        "switches",
        "seed",
        "topo_png",
        "topo_layout",
        "k",
        "host_degree_min",
        "host_degree_max",
        "node_per_switch",
        "switch_use_all",
        "num",
        "output_dir",
        "results_json",
        "timestamp",
        "no_cli",
        "no_script_log",
        "duration",
        "cache_default_rct_ms",
        "publisher_host",
        "pubsub_sub_startup_grace",
        "warmup_get_interval",
        "warmup_only_cache_nodes",
        "down_interval",
        "down_duration",
        "down_exclude",
        "down_count",
        "down_stagger",
        "cache_count",
        "bw",
        "ext",
        "bridges",
        "failure_scenarios",
        "links",
        "prefix_routes",
        "events",
        "monitoring",
        "routing",
        "addressing",
        "cefnetd_timeout",
        "warmup_gets",
        "host_apps",
        "webui_port",
        "native_content_runner",
        "ceforeemu_net",
        "script_log",
    )


def test_validate_newly_table_driven_flat_keys():
    cases = [
        ("down_exclude", 123, "down_exclude must be a string"),
        ("topo_png", 123, "topo_png must be a string or null"),
        ("bw", "h1,h2,10", "bw must be a list"),
        ("ext", "h1,eth1,10.0.0.1/24", "ext must be a list"),
        (
            "topo_layout",
            "typo",
            "topo_layout must be one of: spring, kamada_kawai, circular",
        ),
    ]

    for key, value, message in cases:
        assert message in validate_config({key: value})


def test_validate_merged_args_includes_spec_derived_flat_keys():
    args = SimpleNamespace(topo_png=None, topo_layout="typo", bw="bad", ext="bad")

    errors = validate_merged_args(args)

    assert "topo_layout must be one of: spring, kamada_kawai, circular" in errors
    assert "bw must be a list" in errors
    assert "ext must be a list" in errors
    assert not any(error.startswith("topo_png ") for error in errors)


def test_validate_host_degree_max_with_non_int_min():
    """When host_degree_min is non-int, host_degree_max uses default min=1."""
    errors = validate_config({"host_degree_min": "bad", "host_degree_max": 2})
    assert any("host_degree_min" in e for e in errors)
    assert not any("host_degree_max" in e and ">=" in e for e in errors)


def test_validate_host_degree_max_falls_back_when_min_is_not_int():
    errors = validate_config({"host_degree_min": "bad", "host_degree_max": 0})
    assert "host_degree_min must be an integer >= 1" in errors
    assert "host_degree_max must be >= host_degree_min" in errors


def test_validate_switch_use_all_non_boolean():
    errors = validate_config({"switch_use_all": "yes"})
    assert any("switch_use_all" in e for e in errors)


def test_validate_num_below_min():
    errors = validate_config({"num": 0})
    assert any("num" in e for e in errors)


def test_validate_num_non_integer():
    errors = validate_config({"num": "one"})
    assert any("num" in e for e in errors)


def test_validate_output_dir_non_string():
    errors = validate_config({"output_dir": 123})
    assert any("output_dir" in e for e in errors)


def test_validate_timestamp_non_boolean():
    errors = validate_config({"timestamp": "yes"})
    assert any("timestamp" in e for e in errors)


def test_validate_legacy_layout_removed():
    errors = validate_config({"legacy_layout": False})
    assert any("legacy_layout" in e for e in errors)


def test_validate_cache_default_rct_ms_non_integer():
    errors = validate_config({"cache_default_rct_ms": "fast"})
    assert any("cache_default_rct_ms" in e for e in errors)


def test_validate_publisher_host_non_integer():
    errors = validate_config({"publisher_host": "h0"})
    assert any("publisher_host" in e for e in errors)


def test_validate_events_missing_at():
    errors = validate_config({"events": [{"type": "link_down", "nodes": [1, 2]}]})
    assert any("at" in e for e in errors)


def test_validate_events_negative_at():
    errors = validate_config(
        {"events": [{"at": -1, "type": "link_down", "nodes": [1, 2]}]}
    )
    assert any("at" in e for e in errors)


def test_validate_events_missing_type():
    errors = validate_config({"events": [{"at": 5}]})
    assert any("type" in e for e in errors)


def test_validate_events_non_list():
    errors = validate_config({"events": "not_a_list"})
    assert any("events" in e for e in errors)


def test_validate_events_non_dict_entry():
    errors = validate_config({"events": ["not_a_dict"]})
    assert any("events[0]" in e for e in errors)


def test_validate_events_ccninfo_requires_host_and_uri():
    errors = validate_config({"events": [{"at": 0, "type": "ccninfo"}]})
    assert any("host" in e for e in errors)
    assert any("uri" in e for e in errors)


def test_validate_events_ccninfo_valid():
    errors = validate_config({
        "events": [{"at": 0, "type": "ccninfo", "host": 0, "uri": "ccnx:/test/a"}]
    })
    assert errors == []


def test_validate_events_ccninfo_host_must_be_int():
    errors = validate_config({
        "events": [{"at": 0, "type": "ccninfo", "host": "zero", "uri": "ccnx:/test/a"}]
    })
    assert any("host" in e and "integer" in e for e in errors)


# ── host_app_restart ──
# Exact-match assertions per project convention (docs/runbooks/mutation-
# testing.md): substring/regex asserts let mutants through.


def test_validate_host_app_restart_missing_host():
    """host is required_fields; its absence must be flagged like any other
    typed event's missing required field."""
    errors = validate_config({"events": [{"at": 0, "type": "host_app_restart"}]})
    assert "events[0] missing required field 'host'" in errors


def test_validate_host_app_restart_host_must_be_int():
    """host's type check is the generic _validate_host_integer helper."""
    errors = validate_config(
        {"events": [{"at": 0, "type": "host_app_restart", "host": "zero"}]}
    )
    assert "events[0].host must be an integer" in errors


def test_validate_host_app_restart_downtime_s_negative():
    """downtime_s must be >= 0 (_validate_number_option's default minimum)."""
    errors = validate_config(
        {
            "hosts": 1,
            "host_apps": [{"hosts": "all", "argv": ["noop"]}],
            "events": [
                {"at": 0, "type": "host_app_restart", "host": 0, "downtime_s": -1}
            ],
        }
    )
    assert "events[0].downtime_s must be a number >= 0" in errors


@pytest.mark.parametrize("downtime_s", [float("inf"), float("nan")], ids=["inf", "nan"])
def test_validate_host_app_restart_downtime_s_non_finite(downtime_s):
    """2026-10-22: an .inf/.nan downtime_s would otherwise pass the plain
    ">= 0" bound check (nan comparisons are always False) and then park
    the scheduler thread's Event.wait(downtime_s) forever."""
    errors = validate_config(
        {
            "hosts": 1,
            "host_apps": [{"hosts": "all", "argv": ["noop"]}],
            "events": [
                {
                    "at": 0,
                    "type": "host_app_restart",
                    "host": 0,
                    "downtime_s": downtime_s,
                }
            ],
        }
    )
    assert "events[0].downtime_s must be a finite number" in errors


def test_validate_host_app_restart_rejects_host_with_no_host_apps_at_all():
    """No host_apps: key at all means no entry can cover any host."""
    errors = validate_config(
        {"hosts": 1, "events": [{"at": 0, "type": "host_app_restart", "host": 0}]}
    )
    assert (
        "events[0].host has no host_apps entry covering it "
        "(host_app_restart requires a host_apps: entry whose hosts "
        "includes this host)"
    ) in errors


def test_validate_host_app_restart_rejects_host_not_covered_by_any_entry():
    """host_apps exists but its hosts list skips the restarted host."""
    errors = validate_config(
        {
            "hosts": 3,
            "host_apps": [{"hosts": [0, 2], "argv": ["noop"]}],
            "events": [{"at": 0, "type": "host_app_restart", "host": 1}],
        }
    )
    assert (
        "events[0].host has no host_apps entry covering it "
        "(host_app_restart requires a host_apps: entry whose hosts "
        "includes this host)"
    ) in errors


def test_validate_host_app_restart_valid_with_explicit_host_list():
    """A host_apps entry naming the restarted host by index is sufficient
    coverage; downtime_s is accepted as a positive number."""
    errors = validate_config(
        {
            "hosts": 3,
            "host_apps": [{"hosts": [1], "argv": ["noop"]}],
            "events": [
                {"at": 5, "type": "host_app_restart", "host": 1, "downtime_s": 2}
            ],
        }
    )
    assert errors == []


def test_validate_host_app_restart_valid_with_hosts_all():
    """hosts: "all" covers every host, including the restarted one."""
    errors = validate_config(
        {
            "hosts": 3,
            "host_apps": [{"hosts": "all", "argv": ["noop"]}],
            "events": [{"at": 5, "type": "host_app_restart", "host": 1}],
        }
    )
    assert errors == []


def test_validate_events_protocol_invalid():
    errors = validate_config(
        {
            "events": [
                {
                    "at": 5,
                    "type": "fib_add",
                    "host": 0,
                    "prefix": "ccnx:/test",
                    "next_hop": "10.0.0.1",
                    "protocol": "tcp",
                }
            ]
        }
    )
    assert any("protocol" in e for e in errors)


def test_validate_cache_config_non_dict():
    errors = validate_config({"cache_config": "bad"})
    assert "cache_config must be a dict" in errors


def test_validate_cache_config_default_non_dict():
    errors = validate_config({"cache_config": {"default": "bad"}})
    assert any("default" in e and "dict" in e for e in errors)


def test_validate_cache_config_default_count_negative():
    errors = validate_config({"cache_config": {"default": {"count": -1}}})
    assert any("count" in e for e in errors)


def test_validate_cache_config_default_capacity_negative():
    errors = validate_config({"cache_config": {"default": {"capacity": -1}}})
    assert any("capacity" in e for e in errors)


def test_validate_cache_config_default_type_invalid():
    errors = validate_config({"cache_config": {"default": {"type": "redis"}}})
    assert any("type" in e for e in errors)


def test_validate_cache_config_nodes_non_list():
    errors = validate_config({"cache_config": {"nodes": "bad"}})
    assert any("nodes" in e for e in errors)


def test_validate_cache_config_nodes_non_dict_entry():
    errors = validate_config({"cache_config": {"nodes": ["bad"]}})
    assert any("nodes[0]" in e for e in errors)


def test_validate_cache_config_nodes_id_invalid():
    errors = validate_config({"cache_config": {"nodes": [{"id": "bad"}]}})
    assert any("id" in e for e in errors)


def test_validate_cache_config_nodes_capacity_negative():
    errors = validate_config({"cache_config": {"nodes": [{"id": 1, "capacity": -1}]}})
    assert any("capacity" in e for e in errors)


def test_validate_cache_config_nodes_rct_ms_low():
    errors = validate_config(
        {"cache_config": {"nodes": [{"id": 1, "default_rct_ms": 500}]}}
    )
    assert any("default_rct_ms" in e for e in errors)


def test_validate_cache_config_nodes_algorithm_invalid():
    errors = validate_config(
        {"cache_config": {"nodes": [{"id": 1, "algorithm": "RANDOM"}]}}
    )
    assert any("algorithm" in e for e in errors)


def test_validate_cache_config_nodes_type_invalid():
    errors = validate_config({"cache_config": {"nodes": [{"id": 1, "type": "redis"}]}})
    assert any("type" in e for e in errors)


@pytest.mark.parametrize(
    ("config", "expected_error"),
    [
        ({"forwarding_config": None}, "forwarding_config must be a dict"),
        ({"forwarding_config": {}}, "forwarding_config must not be empty"),
        (
            {"forwarding_config": {"default": "invalid"}},
            "forwarding_config.default must be one of: default, flooding, shortest_path",
        ),
        (
            {"forwarding_config": {"nodes": [{"id": "h1", "strategy": "flooding"}]}},
            "forwarding_config.nodes[0].id must be a list of integers",
        ),
        (
            {"forwarding_config": {"nodes": [{"id": [1]}]}},
            "forwarding_config.nodes[0].strategy is required",
        ),
        (
            {"forwarding_config": {"nodes": [{"id": [1], "strategy": "bogus"}]}},
            "forwarding_config.nodes[0].strategy must be one of: "
            "default, flooding, shortest_path",
        ),
    ],
)
def test_validate_forwarding_config(config, expected_error):
    assert expected_error in validate_config(config)


def test_validate_forwarding_config_valid():
    assert (
        validate_config(
            {
                "forwarding_config": {
                    "default": "flooding",
                    "nodes": [{"id": [1, 2], "strategy": "shortest_path"}],
                }
            }
        )
        == []
    )


def test_validate_failure_scenarios_non_dict():
    errors = validate_config({"failure_scenarios": "bad"})
    assert any("failure_scenarios" in e for e in errors)


def test_validate_failure_scenarios_invalid_strategy():
    errors = validate_config({"failure_scenarios": {"strategy": "invalid"}})
    assert any("strategy" in e for e in errors)


def test_validate_failure_scenarios_simple_non_dict():
    errors = validate_config(
        {"failure_scenarios": {"strategy": "simple", "simple": "bad"}}
    )
    assert any("simple" in e and "dict" in e for e in errors)


def test_validate_failure_scenarios_simple_negative_fields_emit_once():
    errors = validate_config(
        {
            "failure_scenarios": {
                "strategy": "simple",
                "simple": {"count": -1, "stagger": -1},
            }
        }
    )

    assert errors == [
        "failure_scenarios.simple.count must be an integer >= 0",
        "failure_scenarios.simple.stagger must be an integer >= 0",
    ]


@pytest.mark.parametrize(
    "failure_scenarios",
    [
        {
            "strategy": "simple",
            "simple": {
                "interval": 0,
                "duration": 0,
                "count": 0,
                "stagger": 0,
                "target": "ignored for simple",
                "allow_publishers": "ignored for simple",
            },
        },
        {
            "strategy": "cyclic",
            "cycles": [
                {
                    "interval": 0,
                    "duration": 0,
                    "count": 0,
                    "stagger": 0,
                    "target": [0],
                    "allow_publishers": False,
                }
            ],
        },
    ],
)
def test_validate_flap_descriptor_preserves_current_zero_and_field_policy(
    failure_scenarios,
):
    assert validate_config({"failure_scenarios": failure_scenarios}) == []


def test_validate_failure_scenarios_simple_exclude_invalid():
    errors = validate_config(
        {"failure_scenarios": {"strategy": "simple", "simple": {"exclude": "bad"}}}
    )
    assert any("exclude" in e for e in errors)


def test_validate_failure_scenarios_simple_interval_non_integer():
    errors = validate_config(
        {"failure_scenarios": {"strategy": "simple", "simple": {"interval": "slow"}}}
    )
    assert any("interval" in e for e in errors)


def test_validate_failure_scenarios_simple_duration_null():
    errors = validate_config(
        {"failure_scenarios": {"strategy": "simple", "simple": {"duration": None}}}
    )
    assert any("duration" in e and "must not be null" in e for e in errors)


def test_validate_failure_scenarios_cyclic_non_list():
    errors = validate_config(
        {"failure_scenarios": {"strategy": "cyclic", "cycles": "bad"}}
    )
    assert any("cycles" in e and "list" in e for e in errors)


def test_validate_failure_scenarios_cyclic_empty():
    errors = validate_config(
        {"failure_scenarios": {"strategy": "cyclic", "cycles": []}}
    )
    assert any("at least one cycle" in e for e in errors)


def test_validate_failure_scenarios_cyclic_entry_non_dict():
    errors = validate_config(
        {"failure_scenarios": {"strategy": "cyclic", "cycles": ["bad"]}}
    )
    assert any("cycles[0]" in e for e in errors)


def test_validate_failure_scenarios_cyclic_entry_fields():
    errors = validate_config(
        {
            "failure_scenarios": {
                "strategy": "cyclic",
                "cycles": [
                    {
                        "interval": "slow",
                        "count": -1,
                        "stagger": -1,
                        "exclude": "bad",
                        "target": "bad",
                        "allow_publishers": "yes",
                    }
                ],
            }
        }
    )
    assert errors == [
        "failure_scenarios.cycles[0].interval must be an integer",
        "failure_scenarios.cycles[0].count must be an integer >= 0",
        "failure_scenarios.cycles[0].stagger must be an integer >= 0",
        "failure_scenarios.cycles[0].exclude must be a list of integers",
        "failure_scenarios.cycles[0].target must be a list of integers",
        "failure_scenarios.cycles[0].allow_publishers must be a boolean",
    ]


def test_validate_failure_scenarios_cyclic_interval_duration_null():
    errors = validate_config(
        {
            "failure_scenarios": {
                "strategy": "cyclic",
                "cycles": [{"interval": None, "duration": None}],
            }
        }
    )

    assert errors == [
        "failure_scenarios.cycles[0].interval must not be null",
        "failure_scenarios.cycles[0].duration must not be null",
    ]


def test_validate_monitoring_non_dict():
    errors = validate_config({"monitoring": "bad"})
    assert any("monitoring" in e for e in errors)


def test_validate_monitoring_targets_non_list():
    errors = validate_config({"monitoring": {"targets": "bad"}})
    assert any("targets" in e for e in errors)


def test_validate_monitoring_targets_non_dict_entry():
    errors = validate_config({"monitoring": {"targets": ["bad"]}})
    assert any("targets[0]" in e for e in errors)


def test_validate_monitoring_targets_missing_type():
    errors = validate_config({"monitoring": {"targets": [{}]}})
    assert any("type" in e for e in errors)


def test_validate_bridges_non_list():
    errors = validate_config({"bridges": "bad"})
    assert any("bridges" in e for e in errors)


def test_validate_bridges_non_dict_entry():
    errors = validate_config({"bridges": ["bad"]})
    assert any("bridges[0]" in e for e in errors)


def test_validate_bridges_local_routes_non_string():
    errors = validate_config(
        {"bridges": [{"switch": 0, "root_ip": "10.0.0.1/24", "local_routes": 123}]}
    )
    assert any("local_routes" in e for e in errors)


def test_validate_bridges_nat_non_boolean():
    errors = validate_config(
        {
            "bridges": [
                {
                    "switch": 0,
                    "root_ip": "10.0.0.1/24",
                    "local_routes": "192.168.0.0/16",
                    "nat": "yes",
                }
            ]
        }
    )
    assert any("nat" in e for e in errors)


def test_validate_bridges_nat_out_non_string():
    errors = validate_config(
        {
            "bridges": [
                {
                    "switch": 0,
                    "root_ip": "10.0.0.1/24",
                    "local_routes": "192.168.0.0/16",
                    "nat_out": 123,
                }
            ]
        }
    )
    assert any("nat_out" in e for e in errors)


def test_validate_bridges_root_ip_bare_rejected():
    errors = validate_config(
        {
            "bridges": [
                {"switch": 0, "root_ip": "10.0.0.1", "local_routes": "192.168.0.0/16"}
            ]
        }
    )
    assert any("root_ip" in e and "CIDR" in e for e in errors)


def test_validate_bridges_root_ip_auto_accepted():
    errors = validate_config(
        {
            "bridges": [
                {"switch": 0, "root_ip": "auto", "local_routes": "192.168.0.0/16"}
            ]
        }
    )
    assert not any("root_ip" in e for e in errors)


def test_validate_bridges_root_ip_cidr_accepted():
    errors = validate_config(
        {
            "bridges": [
                {
                    "switch": 0,
                    "root_ip": "10.0.0.1/24",
                    "local_routes": "192.168.0.0/16",
                }
            ]
        }
    )
    assert not any("root_ip" in e for e in errors)


def test_validate_bridges_root_ip_invalid_cidr_rejected():
    errors = validate_config(
        {
            "bridges": [
                {
                    "switch": 0,
                    "root_ip": "999.999.999.999/24",
                    "local_routes": "192.168.0.0/16",
                }
            ]
        }
    )
    assert any("root_ip" in e for e in errors)


def test_validate_bridges_root_ip_non_string_rejected():
    errors = validate_config(
        {"bridges": [{"switch": 0, "root_ip": None, "local_routes": "192.168.0.0/16"}]}
    )
    assert any("root_ip" in e for e in errors)


def test_validate_merged_args_bridges_bare_root_ip_rejected():
    args = SimpleNamespace(
        bridges=[{"switch": 0, "root_ip": "10.0.0.1", "local_routes": "192.168.0.0/16"}]
    )
    errors = validate_merged_args(args)
    assert any("root_ip" in e and "CIDR" in e for e in errors)


def test_validate_script_log_non_string():
    errors = validate_config({"script_log": 123})
    assert any("script_log" in e for e in errors)


def test_validate_no_script_log_non_boolean():
    errors = validate_config({"no_script_log": "yes"})
    assert any("no_script_log" in e for e in errors)


# ---------------------------------------------------------------------------
# addressing block validation
# ---------------------------------------------------------------------------


def test_validate_addressing_valid():
    errors = validate_config({"addressing": {"network_cidr": "192.168.0.0/16"}})
    assert errors == []


def test_validate_addressing_custom_base():
    errors = validate_config({"addressing": {"network_cidr": "172.20.0.0/16"}})
    assert errors == []


def test_validate_addressing_not_dict():
    errors = validate_config({"addressing": "192.168.0.0/16"})
    assert any("addressing" in e and "dict" in e for e in errors)


def test_validate_addressing_network_cidr_not_string():
    errors = validate_config({"addressing": {"network_cidr": 123}})
    assert any("network_cidr" in e and "string" in e for e in errors)


def test_validate_addressing_invalid_cidr():
    errors = validate_config({"addressing": {"network_cidr": "not-a-cidr"}})
    assert any("network_cidr" in e for e in errors)


def test_validate_addressing_wrong_prefix_slash8():
    errors = validate_config({"addressing": {"network_cidr": "10.0.0.0/8"}})
    assert any("network_cidr" in e and "/16" in e for e in errors)


def test_validate_addressing_wrong_prefix_slash24():
    errors = validate_config({"addressing": {"network_cidr": "192.168.1.0/24"}})
    assert any("network_cidr" in e and "/16" in e for e in errors)


def test_validate_addressing_empty_dict():
    # No network_cidr specified — valid (optional field)
    errors = validate_config({"addressing": {}})
    assert errors == []


# ---------------------------------------------------------------------------
# cache_config.strategy=random validation
# ---------------------------------------------------------------------------


def test_validate_cache_config_strategy_random_accepted():
    errors = validate_config({"cache_config": {"strategy": "random"}})
    assert not any("strategy" in e for e in errors)


def test_validate_cache_config_strategy_k_centers_accepted():
    errors = validate_config({"cache_config": {"strategy": "k_centers"}})
    assert not any("strategy" in e for e in errors)


def test_validate_cache_config_strategy_invalid_rejected():
    errors = validate_config({"cache_config": {"strategy": "invalid"}})
    assert any("strategy" in e for e in errors)


def test_validate_merged_args_cache_config_strategy_random():
    args = SimpleNamespace(cache_config={"strategy": "random"})
    errors = validate_merged_args(args)
    assert not any("strategy" in e for e in errors)


# ---------------------------------------------------------------------------
# validate_merged_args structured-key presence vs. truthiness (B1)
#
# 2026-07-09 bug fix: validate_merged_args used to gate structured-key
# inclusion on truthiness (`if val:`), so a present-but-empty block ({} /
# null / []) was silently dropped before ever reaching validate_config.
# ADR-0002 requires failure_scenarios: {} and failure_scenarios: null to be
# validation errors (they look like unfinished config), while omission and
# present-but-empty events/bridges lists must stay clean.
# ---------------------------------------------------------------------------


def test_validate_merged_args_failure_scenarios_omitted_no_error():
    """Genuinely omitted failure_scenarios (attribute absent on args) is inert."""
    args = SimpleNamespace(hosts=3)
    assert validate_merged_args(args) == []


def test_validate_merged_args_failure_scenarios_empty_dict_is_error():
    """Regression test for the B1 bug: {} must reach _validate_failure_scenarios.

    Before the fix this was silently dropped by the `if val:` truthiness
    check (empty dict is falsy), so bootstrap exited 0 despite an unfinished
    failure_scenarios block.
    """
    args = SimpleNamespace(failure_scenarios={})
    errors = validate_merged_args(args)
    assert "failure_scenarios with strategy 'simple' requires 'simple' block" in errors


def test_validate_merged_args_failure_scenarios_null_is_error():
    """null is likewise present-but-empty and must be rejected, not dropped."""
    args = SimpleNamespace(failure_scenarios=None)
    errors = validate_merged_args(args)
    assert "failure_scenarios must be a dict" in errors


def test_validate_merged_args_events_empty_list_not_newly_flagged():
    """events: [] is a legitimate present-but-empty value, not an error.

    _validate_events treats an empty list as zero events to iterate over, so
    presence-based inclusion must not manufacture a new false positive here.
    """
    args = SimpleNamespace(events=[])
    assert validate_merged_args(args) == []


def test_validate_merged_args_bridges_empty_list_not_newly_flagged():
    """bridges: [] is likewise a no-op for _validate_bridges, not an error."""
    args = SimpleNamespace(bridges=[])
    assert validate_merged_args(args) == []


def test_validate_merged_args_debug_excluded_from_structured_presence_fix():
    """debug has its own special_config_merge carve-out (loader.py skips it
    entirely during merge) and is excluded from both scalar_option_keys() and
    structured_option_keys(), so the B1 presence fix must not start pulling
    the CLI-only args.debug attribute into merged-args validation.
    """
    args = SimpleNamespace(debug=False)
    assert validate_merged_args(args) == []


# ---------------------------------------------------------------------------
# validate_merged_args scalar-key presence vs. truthiness (B3)
#
# 2026-07-09 bug fix (audit follow-up to 73ca40b): validate_merged_args's
# scalar loop gated inclusion on `val is not None or key in nullable_keys`,
# so a present None for a NON-nullable scalar (e.g. "hosts: null" in YAML)
# was silently dropped before validate_config ever saw it — bootstrap exited
# 0 on a config validate_config({"hosts": None}) rejects outright. Fixing
# this required first clearing a false-positive trap: unlike structured
# keys, most scalar keys are argparse CLI options whose attribute always
# exists post-parse, so None can also mean "never touched" rather than
# "explicit config null". "num" was the one non-nullable scalar with an
# argparse default of None; it is now marked nullable=True (None is its
# genuine "no experiment number" state) so the loop's forwarding invariant
# holds for every other non-nullable scalar.
# ---------------------------------------------------------------------------


def test_validate_merged_args_hosts_omitted_no_error():
    """Genuinely omitted hosts (attribute absent on args) is inert."""
    args = SimpleNamespace(switches=4)
    assert validate_merged_args(args) == []


def test_validate_merged_args_hosts_null_is_error():
    """Regression test for the B3 bug: a present None for a non-nullable
    scalar must reach validate_config, not be silently dropped.

    Before the fix this was gated out by `val is not None`, so bootstrap
    exited 0 despite "hosts: null" — a config validate_config itself rejects.
    """
    args = SimpleNamespace(hosts=None)
    errors = validate_merged_args(args)
    assert "hosts must be an integer >= 3" in errors


def test_validate_merged_args_switches_null_is_error():
    """Second non-nullable scalar pin, distinct from hosts."""
    args = SimpleNamespace(switches=None)
    errors = validate_merged_args(args)
    assert "switches must be an integer >= 2" in errors


def test_validate_merged_args_seed_null_not_newly_flagged():
    """seed is a genuinely nullable scalar; null must stay error-free.

    Pins that nullable scalars are unaffected by dropping the old
    `or key in nullable_keys` clause — validate_config already tolerates
    None for every nullable key, so unconditional forwarding is a no-op.
    """
    args = SimpleNamespace(seed=None)
    assert validate_merged_args(args) == []


def test_validate_merged_args_num_null_not_newly_flagged():
    """num is the one non-nullable-looking scalar with an argparse default
    of None (no --num flag ever produces args.num=None). It is marked
    nullable=True precisely so this loop's forwarding does not manufacture
    a false positive for the ordinary "no experiment number" run.
    """
    args = SimpleNamespace(num=None)
    assert validate_merged_args(args) == []


@pytest.mark.parametrize(
    "build_parser",
    [
        lambda p: (add_common_args(p), add_mesh_args(p), add_disaster_args(p)),
        lambda p: add_connect_args(p),
    ],
    ids=["disaster", "connect"],
)
def test_validate_merged_args_no_flags_no_config_is_clean(build_parser):
    """The most important regression guard: a plain CLI parse with no flags
    merged against an empty config must validate cleanly for every scalar
    key.  This is the false-positive trap the B3 fix had to avoid — if any
    non-nullable scalar had an argparse default of None (as "num" did before
    being marked nullable), unconditional forwarding here would break every
    default run across both CLI entry points.
    """
    parser = argparse.ArgumentParser()
    add_debug_args(parser)
    build_parser(parser)
    args = parser.parse_args([])

    assert validate_merged_args(args) == []


# ---------------------------------------------------------------------------
# monitoring.targets.target_host validation
# ---------------------------------------------------------------------------


def test_validate_monitoring_target_host_valid():
    errors = validate_config(
        {
            "monitoring": {
                "targets": [{"type": "csmgrstatus", "target_host": "192.168.1.1"}]
            }
        }
    )
    assert errors == []


def test_validate_monitoring_target_host_empty_string():
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "csmgrstatus", "target_host": ""}]}}
    )
    assert any("target_host" in e for e in errors)


def test_validate_monitoring_target_host_non_string():
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "csmgrstatus", "target_host": 12345}]}}
    )
    assert any("target_host" in e for e in errors)


@pytest.mark.parametrize(
    "config",
    [
        {"hosts": True},
        {"duration": False},
        {"cefnetd_timeout": True},
        {"monitoring": {"interval": True}},
        {"events": [{"at": True, "type": "get", "host": 0, "uri": "ccnx:/x"}]},
        {"events": [{"at": 0, "type": "bw_set", "nodes": [0, 1], "bandwidth": True}]},
        {"events": [{"at": 0, "type": "get", "host": True, "uri": "ccnx:/x"}]},
        {
            "events": [
                {"at": 0, "type": "get", "host": 0, "uri": "ccnx:/x", "pipeline": True}
            ]
        },
    ],
)
def test_validate_numeric_fields_reject_booleans(config):
    assert validate_config(config)


def test_validate_event_content_options():
    errors = validate_config(
        {
            "events": [
                {
                    "at": 0,
                    "type": "put",
                    "host": 2,
                    "uri": "ccnx:/put",
                    "file": "./sample-putfile",
                    "valid_algo": "sha1",
                    "expiry": True,
                },
                {
                    "at": 0,
                    "type": "get",
                    "host": 0,
                    "uri": "ccnx:/put",
                    "owner_only": "yes",
                    "sg": 1,
                },
                {
                    "at": 0,
                    "type": "pubsub_pub",
                    "host": 2,
                    "uri": "ccnx:/live",
                    "file": "./sample-putfile",
                    "pub_opts": {"lifetime": True, "target": "wrong"},
                },
                {
                    "at": 0,
                    "type": "pubsub_sub",
                    "host": 0,
                    "uri": "ccnx:/live",
                    "sub_opts": {"wait": False, "ri_valid_algo": "sha1"},
                },
            ]
        }
    )
    assert any("valid_algo" in error for error in errors)
    assert any("expiry" in error for error in errors)
    assert any("owner_only" in error for error in errors)
    assert any("sg" in error for error in errors)
    assert any("lifetime" in error for error in errors)
    assert any("target" in error for error in errors)
    assert any("wait" in error for error in errors)


def test_validate_autotest_rejects_repeated_put_event():
    errors = validate_config(
        {
            "no_cli": True,
            "results_json": "results.json",
            "events": [
                {
                    "at": 0,
                    "type": "put",
                    "host": 2,
                    "uri": "ccnx:/test",
                    "file": "./sample-putfile",
                    "repeat": {"interval": 1},
                }
            ],
        }
    )
    assert any("not supported for autotest put" in error for error in errors)


# ── table-driven flat-key boundary tests ──


def test_cefnetd_timeout_zero_rejected():
    errors = validate_config({"cefnetd_timeout": 0})
    assert any("cefnetd_timeout" in e for e in errors)


def test_cefnetd_timeout_none_rejected():
    errors = validate_config({"cefnetd_timeout": None})
    assert any("cefnetd_timeout" in e for e in errors)


def test_seed_null_accepted():
    errors = validate_config({"seed": None})
    assert not any("seed" in e for e in errors)


def test_hosts_bool_rejected():
    errors = validate_config({"hosts": True})
    assert any("hosts" in e for e in errors)


# ── parametrized invalid-value test from _FLAT_SPECS ──


@pytest.mark.parametrize(
    "spec",
    _FLAT_SPECS,
    ids=[s.key for s in _FLAT_SPECS],
)
def test_flat_spec_rejects_invalid_value(spec):
    if spec.kind == "int":
        bad = "not_an_int"
    elif spec.kind == "number":
        bad = "not_a_number"
    elif spec.kind == "bool":
        bad = "not_a_bool"
    elif spec.kind == "str":
        bad = 12345
    else:
        bad = object()
    errors = validate_config({spec.key: bad})
    assert any(spec.key in e for e in errors), f"no error for {spec.key}={bad!r}"


def test_flat_key_message_int_with_min():
    errors = validate_config({"hosts": "bad"})
    assert "hosts must be an integer >= 3" in errors


def test_flat_key_message_nullable_int():
    errors = validate_config({"seed": "bad"})
    assert "seed must be an integer or null" in errors


def test_flat_key_message_nullable_int_with_min():
    errors = validate_config({"cache_default_rct_ms": 500})
    assert "cache_default_rct_ms must be an integer >= 1000 or null" in errors


def test_flat_key_message_bool():
    errors = validate_config({"timestamp": "bad"})
    assert "timestamp must be a boolean" in errors


def test_flat_key_message_nullable_str():
    errors = validate_config({"results_json": 123})
    assert "results_json must be a string or null" in errors


def test_flat_key_message_int_no_min():
    errors = validate_config({"host_degree_min": "bad"})
    assert "host_degree_min must be an integer >= 1" in errors


_SPECS_WITH_MIN = [
    s for s in _FLAT_SPECS if s.minimum is not None and s.kind in ("int", "number")
]
_NULLABLE_SPECS = [s for s in _FLAT_SPECS if s.nullable]


@pytest.mark.parametrize("spec", _SPECS_WITH_MIN, ids=[s.key for s in _SPECS_WITH_MIN])
def test_flat_spec_rejects_below_minimum(spec):
    below = spec.minimum - 1 if spec.kind == "int" else spec.minimum - 0.001
    errors = validate_config({spec.key: below})
    assert any(spec.key in e for e in errors), f"no error for {spec.key}={below}"


@pytest.mark.parametrize("spec", _SPECS_WITH_MIN, ids=[s.key for s in _SPECS_WITH_MIN])
def test_flat_spec_accepts_at_minimum(spec):
    at_min = spec.minimum if spec.kind == "int" else float(spec.minimum)
    errors = validate_config({spec.key: at_min})
    assert not any(spec.key in e for e in errors), (
        f"unexpected error for {spec.key}={at_min}"
    )


@pytest.mark.parametrize("spec", _NULLABLE_SPECS, ids=[s.key for s in _NULLABLE_SPECS])
def test_flat_spec_accepts_null(spec):
    errors = validate_config({spec.key: None})
    assert not any(spec.key in e for e in errors), (
        f"unexpected error for {spec.key}=None"
    )


def test_no_scalar_spec_reintroduces_argparse_none_default_trap():
    """Pin the invariant validate_merged_args's scalar presence-forwarding relies on.

    A scalar OptionSpec that is config_allowed + cli_allowed + non-nullable
    with default None would make args.<key> None on every plain no-flag run,
    indistinguishable from an explicit config null — and the scalar loop
    would flag every default run as invalid. "num" was the one historical
    violation (fixed by nullable=True in d2680b1); this test keeps the
    combination from ever coming back.
    """
    from src.core.config.validator import OPTION_SPECS, scalar_option_keys

    offenders = [
        key
        for key in scalar_option_keys()
        if OPTION_SPECS[key].config_allowed
        and OPTION_SPECS[key].cli_allowed
        and not OPTION_SPECS[key].nullable
        and OPTION_SPECS[key].default is None
    ]
    assert offenders == [], (
        f"scalar OptionSpecs reintroduce the argparse-None-default trap: {offenders}"
    )


# ── compute_call event validation ──


def _compute_event(**overrides):
    """Minimal valid compute_call event, with overrides applied on top."""
    event = {
        "at": 0,
        "type": "compute_call",
        "host": 0,
        "endpoint": "http://edge.local/process",
    }
    event.update(overrides)
    return event


def _compute_errors(**overrides):
    """validate_config errors for one compute_call event built by _compute_event."""
    return validate_config({"hosts": 5, "events": [_compute_event(**overrides)]})


def test_compute_call_minimal_is_valid():
    """host+endpoint alone is a complete, valid compute_call."""
    assert _compute_errors() == []


def test_compute_call_payload_must_be_string():
    """payload passes to curl -d verbatim; non-strings fail at config time."""
    assert any(".payload" in e for e in _compute_errors(payload=123))


def test_compute_call_output_file_must_be_string():
    """output_file resolves under run_dir; non-strings fail at config time."""
    assert any(".output_file" in e for e in _compute_errors(output_file=1))


def test_compute_call_publish_uri_must_be_string():
    """publish_uri names the republish target; non-strings fail early."""
    assert any(
        ".publish_uri" in e
        for e in _compute_errors(publish_uri=5, output_file="out.json")
    )


def test_compute_call_headers_must_be_str_to_str_dict():
    """headers expand to curl -H \"k: v\"; both keys and values must be str."""
    assert any(".headers" in e for e in _compute_errors(headers="Accept: x"))
    assert any(".headers" in e for e in _compute_errors(headers={1: "x"}))
    assert any(".headers" in e for e in _compute_errors(headers={"Accept": 2}))
    assert _compute_errors(headers={"Accept": "application/json"}) == []


def test_compute_call_publish_uri_requires_output_file():
    """cefputfile needs a saved response body; publish_uri without
    output_file can never publish anything and must fail at config time."""
    errors = _compute_errors(publish_uri="ccnx:/compute/r1")
    assert any("publish_uri" in e and "output_file" in e for e in errors)
    assert _compute_errors(
        publish_uri="ccnx:/compute/r1", output_file="out.json"
    ) == []


def test_compute_call_pub_opts_validated_like_pubsub_pub():
    """pub_opts carries cefputfile options and is bound-checked as such."""
    assert any(".pub_opts" in e for e in _compute_errors(pub_opts="bad"))
    assert any(
        ".pub_opts.expiry" in e
        for e in _compute_errors(pub_opts={"expiry": 0})
    )
    assert any(
        ".pub_opts.valid_algo" in e
        for e in _compute_errors(pub_opts={"valid_algo": "bogus"})
    )
    assert _compute_errors(
        pub_opts={"expiry": 5000, "cache_time": 2500, "block_size": 1024}
    ) == []


def test_compute_call_pub_opts_block_size_shares_put_minimum():
    """cefputfile requires block_size >= 60; compute's republish uses the
    same binary, so the same boundary must hold (review fix 2026-07-16)."""
    assert any(
        ".pub_opts.block_size" in e
        for e in _compute_errors(pub_opts={"block_size": 59})
    )
    assert _compute_errors(pub_opts={"block_size": 60}) == []


def test_compute_call_pub_opts_rejects_unknown_and_cefpubfile_keys():
    """Keys compute_client never forwards (cefpubfile-only or typos) must
    fail at config time instead of being silently dropped."""
    for key in ("lifetime", "retry_limit", "target", "bogus"):
        assert any(
            ".pub_opts" in e and key in e
            for e in _compute_errors(pub_opts={key: 1})
        ), f"unknown pub_opts key {key!r} was accepted"


def test_compute_call_pub_opts_falsy_non_dict_rejected():
    """A falsy non-dict ([], false, 0, \"\") must not coerce to {} and
    bypass the dict type check."""
    for bad in ([], False, 0, ""):
        assert any(
            ".pub_opts must be a dict" in e
            for e in _compute_errors(pub_opts=bad)
        ), f"pub_opts={bad!r} was accepted"


def test_compute_call_repeat_forbids_restore_forms():
    """compute_call repeat allows interval/count only: a restore/restore_type
    event is synthesized at runtime by merging dicts, bypassing both this
    validator and the pre-run conditional-publication (FIB) extraction — a
    restored publish_uri would publish content no consumer can reach. Compute
    has no natural "restore" semantics, so the forms are rejected outright
    (2026-07-16 audit fix)."""
    ok = {"interval": 5, "count": 2}
    assert _compute_errors(repeat=ok) == []
    for bad in (
        {"interval": 5, "duration": 10},
        {"interval": 5, "duration": 10, "restore": {"host": 2}},
        {"interval": 5, "duration": 10, "restore_type": "compute_call"},
    ):
        errors = _compute_errors(repeat=bad)
        assert any(
            ".repeat" in e and "compute_call" in e for e in errors
        ), f"repeat={bad!r} was accepted"


def test_compute_call_pub_opts_mixed_type_unknown_keys_report_not_crash():
    """A pub_opts dict with non-string keys must produce a validation error,
    not a TypeError from sorting mixed key types (2026-07-16 audit fix)."""
    errors = _compute_errors(pub_opts={1: 2, "bogus": 3})
    assert any(".pub_opts" in e and "unsupported keys" in e for e in errors)


def test_compute_call_repeat_rejects_unknown_keys():
    """compute_call repeat is an interval/count allowlist; unknown keys
    (typos or unsupported forms) must fail rather than be silently ignored
    (2026-07-16 audit fix)."""
    errors = _compute_errors(repeat={"interval": 5, "bogus": 1})
    assert any(".repeat" in e and "bogus" in e for e in errors)


def test_compute_call_publish_timeout_must_be_positive_number():
    """publish_timeout bounds the cefputfile run independently of the HTTP
    timeout (2026-07-16 audit fix: slow-rate publications outlive it).
    Booleans are ints in Python and must still be rejected; an explicit
    null is rejected too (omit the field for the default)."""
    for bad in (0, "x", True, None):
        assert any(
            ".publish_timeout" in e for e in _compute_errors(publish_timeout=bad)
        ), f"publish_timeout={bad!r} was accepted"
    assert _compute_errors(publish_timeout=300) == []


def test_validate_bridges_switch_must_be_non_negative():
    """A negative index would translate to a nonexistent switch name (s-1)
    at setup time; reject it at config time (2026-07-16 review fix)."""
    errors = validate_config(
        {
            "bridges": [
                {
                    "switch": -1,
                    "root_ip": "10.0.0.1/24",
                    "local_routes": "192.168.0.0/16",
                }
            ]
        }
    )
    assert any("bridges[0].switch" in e for e in errors)


def test_validate_bridges_switch_range_checked_when_switch_count_known():
    """The switches value is an UPPER BOUND on the emergent (seed-dependent)
    topology, so this is a coarse bound only: switch >= switches can never
    exist and is a config error, while an in-bound index may still be
    missing at runtime — connect_to_root_ns degrades that to a warning
    (2026-07-16 review fix)."""
    errors = validate_config(
        {
            "switches": 3,
            "bridges": [
                {
                    "switch": 3,
                    "root_ip": "10.0.0.1/24",
                    "local_routes": "192.168.0.0/16",
                }
            ],
        }
    )
    assert any("bridges[0].switch" in e and "out-of-range" in e for e in errors)
    assert (
        validate_config(
            {
                "switches": 3,
                "bridges": [
                    {
                        "switch": 2,
                        "root_ip": "10.0.0.1/24",
                        "local_routes": "192.168.0.0/16",
                    }
                ],
            }
        )
        == []
    )


def test_validate_bridges_switch_bound_uses_links_length_not_switches_default():
    """2026-10-22 review fix: with explicit `links` set, `switches` has no
    effect on the real topology (ExplicitLinksTopo always creates exactly
    len(links) switches), but the config merger still fills `switches` with
    its argparse default of 10. Before this fix, an 11-link topology (which
    creates s0..s10) rejected a bridge targeting the real switch s10,
    because the bound compared against the unrelated default of 10 instead
    of len(links) == 11. `switches: 10` is included explicitly (not left
    absent) so this reproduces the actual bug: with `switches` absent the
    old coarse-bound branch never activated at all, and the test would have
    passed vacuously against the pre-fix code too.
    """
    links = [[i, i + 1] for i in range(11)]  # 11 links -> s0..s10, hosts 0..11
    errors = validate_config(
        {
            "hosts": 12,
            "switches": 10,
            "links": links,
            "bridges": [
                {
                    "switch": 10,
                    "root_ip": "10.0.0.1/24",
                    "local_routes": "192.168.0.0/16",
                }
            ],
        }
    )
    assert errors == []

    errors = validate_config(
        {
            "hosts": 12,
            "switches": 10,
            "links": links,
            "bridges": [
                {
                    "switch": 11,
                    "root_ip": "10.0.0.1/24",
                    "local_routes": "192.168.0.0/16",
                }
            ],
        }
    )
    assert errors == [
        "bridges[0].switch is out-of-range: 11 (links creates 11 switches)"
    ]


def test_validate_merged_args_links_bridge_targets_switch_from_links_length():
    """Merged-config regression guard for the same fix, through the real
    bootstrap_scenario -> validate_merged_args path: `switches` reaches
    validate_config at its argparse default of 10 on every ordinary run
    (see test_validate_merged_args_links_with_all_mesh_knobs_at_default_is_
    valid above), so this is the exact shape a real disaster config
    produces post-merge. A bridge targeting s10 on an 11-link topology must
    validate cleanly."""
    links = [[i, i + 1] for i in range(11)]
    args = SimpleNamespace(
        hosts=12,
        links=links,
        switches=10,
        node_per_switch=2,
        host_degree_min=1,
        host_degree_max=2,
        switch_use_all=False,
        bridges=[
            {
                "switch": 10,
                "root_ip": "10.0.0.1/24",
                "local_routes": "192.168.0.0/16",
            }
        ],
    )

    assert validate_merged_args(args) == []


# ── ccninfo option validation (events) ──


def _ccninfo_event(**extra):
    return {"at": 0, "type": "ccninfo", "host": 0, "uri": "ccnx:/x", **extra}


@pytest.mark.parametrize("hop_count", [1, 255])
def test_validate_ccninfo_hop_count_boundary_ok(hop_count):
    errors = validate_config({"events": [_ccninfo_event(hop_count=hop_count)]})
    assert not any("hop_count" in e for e in errors)


@pytest.mark.parametrize("hop_count", [0, 256])
def test_validate_ccninfo_hop_count_boundary_bad(hop_count):
    errors = validate_config({"events": [_ccninfo_event(hop_count=hop_count)]})
    assert "events[0].hop_count must be an integer 1..255" in errors


@pytest.mark.parametrize("skip_hop", [1, 15])
def test_validate_ccninfo_skip_hop_boundary_ok(skip_hop):
    errors = validate_config({"events": [_ccninfo_event(skip_hop=skip_hop)]})
    assert not any("skip_hop" in e for e in errors)


@pytest.mark.parametrize("skip_hop", [0, 16])
def test_validate_ccninfo_skip_hop_boundary_bad(skip_hop):
    # 2026-07-27 characterization: the real ccninfo binary rejects an
    # explicit `-s 0` with usage text and exit 0 (same exit code as
    # success) -- exit codes cannot catch this at runtime, so it must be
    # rejected here, before the binary ever runs.
    errors = validate_config({"events": [_ccninfo_event(skip_hop=skip_hop)]})
    assert "events[0].skip_hop must be an integer 1..15" in errors


def test_validate_ccninfo_skip_hop_equal_hop_count_bad():
    errors = validate_config(
        {"events": [_ccninfo_event(hop_count=5, skip_hop=5)]}
    )
    assert "events[0].skip_hop must be less than hop_count" in errors


def test_validate_ccninfo_skip_hop_less_than_hop_count_ok():
    errors = validate_config(
        {"events": [_ccninfo_event(hop_count=5, skip_hop=3)]}
    )
    assert errors == []


def test_validate_ccninfo_valid_algo_rejected():
    errors = validate_config({"events": [_ccninfo_event(valid_algo="sha1")]})
    assert any("valid_algo" in e for e in errors)


def test_validate_ccninfo_valid_algo_accepted():
    errors = validate_config({"events": [_ccninfo_event(valid_algo="crc32c")]})
    assert errors == []


def test_validate_ccninfo_port_num_rejected():
    # Even a valid port_num is rejected — Cefore 0.12.0 parse-order bug
    # makes -p ineffective for ccninfo.
    errors = validate_config({"events": [_ccninfo_event(port_num=9799)]})
    assert any("port_num" in e and "parse-order bug" in e for e in errors)


def test_validate_ccninfo_port_num_zero_still_rejected():
    errors = validate_config({"events": [_ccninfo_event(port_num=0)]})
    assert any("port_num" in e for e in errors)


def test_validate_ccninfo_cache_info_non_bool_rejected():
    errors = validate_config({"events": [_ccninfo_event(cache_info="yes")]})
    assert any("cache_info" in e for e in errors)


def test_validate_ccninfo_owner_only_non_bool_rejected():
    errors = validate_config({"events": [_ccninfo_event(owner_only=1)]})
    assert any("owner_only" in e for e in errors)


@pytest.mark.parametrize("responder", ["", "   "])
def test_validate_ccninfo_expected_responder_empty_or_whitespace_bad(responder):
    errors = validate_config(
        {"events": [_ccninfo_event(expected_responder=responder)]}
    )
    # NOTE: 完全一致に狭めない。src のメッセージ "must be a non-empty string" は
    # whitespace-only ケース ("   " は len 3 で非 empty) の拒否理由として不正確で、
    # 実際の判定は er.strip()。文言を固定すると誤った説明を契約にしてしまう。
    assert any("expected_responder" in e for e in errors)


def test_validate_ccninfo_expected_responder_valid():
    errors = validate_config(
        {"events": [_ccninfo_event(expected_responder="h1")]}
    )
    assert errors == []


@pytest.mark.parametrize("route", [[], [""], ["   "]])
def test_validate_ccninfo_expected_route_bad(route):
    errors = validate_config({"events": [_ccninfo_event(expected_route=route)]})
    # NOTE: 完全一致に狭めない。理由は expected_responder と同じ — src の文言
    # "non-empty strings" は h.strip() による whitespace-only 拒否の説明として不正確。
    assert any("expected_route" in e for e in errors)


def test_validate_ccninfo_expected_route_valid():
    errors = validate_config({"events": [_ccninfo_event(expected_route=["h1"])]})
    assert errors == []


def test_validate_ccninfo_uri_root_only_rejected():
    # 2026-07-27: a root-only "ccnx:/" URI resolves to an empty
    # safe_uri_label(), which would break the per-command log-name
    # round-trip content_ops.py relies on to find this event's own log.
    errors = validate_config(
        {"events": [{"at": 0, "type": "ccninfo", "host": 0, "uri": "ccnx:/"}]}
    )
    assert any("uri" in e for e in errors)


# ── ccninfo monitoring targets ──


def test_validate_ccninfo_monitor_type_accepted():
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "ccninfo", "uri": "ccnx:/x"}]}}
    )
    assert errors == []


def test_validate_ccninfo_monitor_requires_uri():
    errors = validate_config({"monitoring": {"targets": [{"type": "ccninfo"}]}})
    assert any("uri" in e for e in errors)


def test_validate_ccninfo_monitor_rejects_expected_responder():
    errors = validate_config(
        {
            "monitoring": {
                "targets": [
                    {
                        "type": "ccninfo",
                        "uri": "ccnx:/x",
                        "expected_responder": "h1",
                    }
                ]
            }
        }
    )
    assert any("expected_responder" in e for e in errors)


def test_validate_ccninfo_monitor_rejects_expected_route():
    errors = validate_config(
        {
            "monitoring": {
                "targets": [
                    {"type": "ccninfo", "uri": "ccnx:/x", "expected_route": ["h1"]}
                ]
            }
        }
    )
    assert any("expected_route" in e for e in errors)


def test_validate_ccninfo_monitor_shares_event_option_checks():
    """Monitor targets reuse the same option-validation core as events, so a
    binary-rejected skip_hop=0 must be caught on a monitor target too."""
    errors = validate_config(
        {
            "monitoring": {
                "targets": [{"type": "ccninfo", "uri": "ccnx:/x", "skip_hop": 0}]
            }
        }
    )
    assert any("skip_hop" in e for e in errors)


@pytest.mark.parametrize("uri", ["", "   "])
def test_validate_ccninfo_monitor_empty_uri_rejected(uri):
    """ccninfo monitor target uri must be non-empty/non-whitespace."""
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "ccninfo", "uri": uri}]}}
    )
    assert any("uri" in e and "non-empty" in e for e in errors)


def test_validate_ccninfo_monitor_port_num_rejected():
    """port_num is rejected on ccninfo monitor targets (upstream parse-order bug)."""
    errors = validate_config(
        {
            "monitoring": {
                "targets": [{"type": "ccninfo", "uri": "ccnx:/x", "port_num": 9799}]
            }
        }
    )
    assert any("port_num" in e and "parse-order bug" in e for e in errors)


# ── timeout-key rejection ──


def test_validate_ccninfo_event_timeout_rejected():
    """timeout is not a supported ccninfo event option."""
    errors = validate_config(
        {"events": [_ccninfo_event(timeout=10)]}
    )
    assert any("timeout" in e and "not a supported" in e for e in errors)


def test_validate_monitor_target_command_timeout_rejected():
    """command_timeout is a monitoring-level key, not per-target."""
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "cefstatus", "command_timeout": 5}]}}
    )
    assert any("command_timeout" in e and "monitoring-level" in e for e in errors)


def test_validate_command_timeout_huge_int_no_crash():
    """math.isfinite(10**309) raises OverflowError; validation must not crash."""
    errors = validate_config({"monitoring": {"command_timeout": 10**309}})
    assert any("command_timeout" in e for e in errors)


# ── monitoring.targets[].hosts (generic across all target types) ──


@pytest.mark.parametrize("hosts", ["all", "cache", [0]])
def test_validate_monitor_target_hosts_valid(hosts):
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "cefstatus", "hosts": hosts}]}}
    )
    assert errors == []


def test_validate_monitor_target_hosts_bool_rejected():
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "cefstatus", "hosts": True}]}}
    )
    assert any("hosts" in e for e in errors)


def test_validate_monitor_target_hosts_list_of_bool_rejected():
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "cefstatus", "hosts": [True]}]}}
    )
    assert any("hosts" in e for e in errors)


def test_validate_monitor_target_hosts_typo_rejected():
    errors = validate_config(
        {"monitoring": {"targets": [{"type": "cefstatus", "hosts": "typo"}]}}
    )
    assert any("hosts" in e for e in errors)


def test_validate_monitor_target_hosts_out_of_range_rejected_when_host_count_known():
    errors = validate_config(
        {
            "hosts": 3,
            "monitoring": {"targets": [{"type": "cefstatus", "hosts": [5]}]},
        }
    )
    assert any("hosts" in e for e in errors)


def test_validate_monitor_target_hosts_in_range_ok_when_host_count_known():
    errors = validate_config(
        {
            "hosts": 3,
            "monitoring": {"targets": [{"type": "cefstatus", "hosts": [0, 2]}]},
        }
    )
    assert errors == []


# ── monitoring.command_timeout ──


@pytest.mark.parametrize("value", [True, -1, 0])
def test_validate_monitoring_command_timeout_bad(value):
    errors = validate_config({"monitoring": {"command_timeout": value}})
    assert any("command_timeout" in e for e in errors)


def test_validate_monitoring_command_timeout_valid():
    errors = validate_config({"monitoring": {"command_timeout": 2.5}})
    assert errors == []


# ── warn_ccninfo_monitor_interval ──


def test_warn_ccninfo_monitor_interval_monitoring_not_dict_noop():
    assert warn_ccninfo_monitor_interval({"monitoring": "bad"}) is False


def test_warn_ccninfo_monitor_interval_targets_not_list_noop():
    assert warn_ccninfo_monitor_interval({"monitoring": {"targets": "bad"}}) is False


def test_warn_ccninfo_monitor_interval_non_dict_target_noop():
    assert warn_ccninfo_monitor_interval({"monitoring": {"targets": ["bad"]}}) is False


def test_warn_ccninfo_monitor_interval_interval_bool_treated_as_absent():
    # bool is an int subclass -- `interval: true` must not silently become
    # interval=1; it falls back to the runtime default (5), which is not
    # below the 5s threshold, so no warning fires.
    warned = warn_ccninfo_monitor_interval(
        {
            "monitoring": {
                "interval": True,
                "targets": [{"type": "ccninfo", "uri": "ccnx:/x"}],
            }
        }
    )
    assert warned is False


def test_warn_ccninfo_monitor_interval_wrong_type_treated_as_absent():
    warned = warn_ccninfo_monitor_interval(
        {
            "monitoring": {
                "interval": "bad",
                "targets": [{"type": "ccninfo", "uri": "ccnx:/x"}],
            }
        }
    )
    assert warned is False


def test_warn_ccninfo_monitor_interval_absent_uses_runtime_default():
    warned = warn_ccninfo_monitor_interval(
        {"monitoring": {"targets": [{"type": "ccninfo", "uri": "ccnx:/x"}]}}
    )
    assert warned is False


def test_warn_ccninfo_monitor_interval_no_ccninfo_target_silent_even_at_low_interval():
    warned = warn_ccninfo_monitor_interval(
        {"monitoring": {"interval": 1, "targets": [{"type": "cefstatus"}]}}
    )
    assert warned is False


def test_warn_ccninfo_monitor_interval_low_interval_warns(capsys):
    warned = warn_ccninfo_monitor_interval(
        {
            "monitoring": {
                "interval": 2,
                "targets": [{"type": "ccninfo", "uri": "ccnx:/x"}],
            }
        }
    )
    captured = capsys.readouterr()
    assert warned is True
    assert "ccninfo" in captured.err
    assert "5" in captured.err


def test_warn_ccninfo_monitor_interval_at_default_silent():
    warned = warn_ccninfo_monitor_interval(
        {
            "monitoring": {
                "interval": 5,
                "targets": [{"type": "ccninfo", "uri": "ccnx:/x"}],
            }
        }
    )
    assert warned is False


# ── restore events (repeat.restore / repeat.restore_type) ──
# The event the scheduler synthesizes from a restore form is checked by the
# same per-type rule as a top-level event, with messages prefixed
# events[i].repeat.restore so the author can tell which document is wrong.

def test_restore_type_into_a_type_with_more_required_fields_is_rejected():
    event = {
        "at": 1, "type": "link_down", "nodes": [0, 1],
        "repeat": {"interval": 10, "duration": 2, "restore_type": "fib_add"},
    }
    errors = validate_config({"hosts": 3, "events": [event]})
    assert errors == [
        "events[0].repeat.restore missing required field 'host'",
        "events[0].repeat.restore missing required field 'prefix'",
        "events[0].repeat.restore missing required field 'next_hop'",
    ]


def test_restore_dict_with_an_invalid_value_is_rejected_like_a_top_level_event():
    event = {
        "at": 1, "type": "bw_set", "nodes": [0, 1], "bandwidth": 1,
        "repeat": {"interval": 10, "duration": 2, "restore": {"bandwidth": -1}},
    }
    errors = validate_config({"hosts": 3, "events": [event]})
    assert errors == ["events[0].repeat.restore.bandwidth must be a non-negative number"]


def test_restore_dict_pointing_outside_the_topology_is_rejected():
    event = {
        "at": 1, "type": "bw_set", "nodes": [0, 1], "bandwidth": 1,
        "repeat": {"interval": 10, "duration": 2, "restore": {"nodes": [0, 9]}},
    }
    errors = validate_config({"hosts": 3, "events": [event]})
    assert errors == ["events[0].repeat.restore.nodes contains out-of-range host index 9"]


def test_restore_dict_naming_an_unknown_type_is_rejected():
    event = {
        "at": 1, "type": "link_down", "nodes": [0, 1],
        "repeat": {"interval": 10, "duration": 2, "restore": {"type": "explode"}},
    }
    errors = validate_config({"hosts": 3, "events": [event]})
    assert errors == [
        "events[0].repeat.restore.type must be one of: "
        "link_down, link_up, fib_add, fib_del, fib_enable, bw_set, compute_call, "
        "put, get, pubsub_pub, pubsub_sub, ccninfo, host_app_restart"
    ]


@pytest.mark.parametrize(
    "event",
    [
        {"at": 1, "type": "bw_set", "nodes": [0, 1], "bandwidth": 1,
         "repeat": {"interval": 10, "duration": 2, "restore": {"bandwidth": 10}}},
        {"at": 1, "type": "link_down", "nodes": [0, 1],
         "repeat": {"interval": 10, "duration": 2, "restore_type": "link_up"}},
    ],
    ids=["bw_set-restore-bandwidth", "link_down-restore_type-link_up"],
)
def test_the_two_restore_forms_used_in_the_shipped_configs_stay_valid(event):
    assert validate_config({"hosts": 3, "events": [event]}) == []


# Content events and compute_call accept only interval/count in repeat: a
# restore form there could synthesize a publisher that FIB pre-programming
# (extract_publications) never sees, so the path is closed at config time.

_CONTENT_EVENTS = {
    "put": {"host": 1, "uri": "ccnx:/a", "file": "a.bin"},
    "get": {"host": 1, "uri": "ccnx:/a"},
    "pubsub_pub": {"host": 1, "uri": "ccnx:/a", "file": "a.bin"},
    "pubsub_sub": {"host": 1, "uri": "ccnx:/a"},
    "ccninfo": {"host": 1, "uri": "ccnx:/a"},
}


@pytest.mark.parametrize("etype", sorted(_CONTENT_EVENTS))
def test_content_event_repeat_rejects_restore_forms_and_duration(etype):
    event = {"at": 1, "type": etype, **_CONTENT_EVENTS[etype],
             "repeat": {"interval": 10, "duration": 2, "restore": {"host": 2}}}
    errors = validate_config({"hosts": 3, "events": [event]})
    assert (
        f"events[0].repeat for {etype} allows only interval/count; got: duration, restore"
        in errors
    )
    # The rejected restore is not additionally validated as an event.
    assert not [e for e in errors if e.startswith("events[0].repeat.restore")]


def test_put_restored_onto_an_invalid_host_and_rate_is_rejected():
    # The 2026-10-20 reproduction: this config used to validate cleanly.
    event = {"at": 1, "type": "put", **_CONTENT_EVENTS["put"],
             "repeat": {"interval": 10, "duration": 2, "restore": {"host": 99, "rate": -1}}}
    errors = validate_config({"hosts": 3, "events": [event]})
    assert (
        "events[0].repeat for put allows only interval/count; got: duration, restore"
        in errors
    )


@pytest.mark.parametrize("etype", sorted(_CONTENT_EVENTS))
def test_content_event_repeat_with_interval_and_count_stays_valid(etype):
    event = {"at": 1, "type": etype, **_CONTENT_EVENTS[etype],
             "repeat": {"interval": 10, "count": 3}}
    errors = validate_config({"hosts": 3, "events": [event]})
    assert not [e for e in errors if "repeat" in e]


@pytest.mark.parametrize(
    "base",
    [
        {"type": "bw_set", "nodes": [0, 1], "bandwidth": 1},
        {"type": "link_down", "nodes": [0, 1]},
    ],
    ids=["bw_set", "link_down"],
)
def test_restore_and_restore_type_together_are_rejected(base):
    # The scheduler would silently prefer `restore`; an author who writes both
    # expects both to apply, so neither guess is safe.
    event = {"at": 1, **base, "repeat": {
        "interval": 10, "duration": 2,
        "restore": {"bandwidth": 10}, "restore_type": "link_up",
    }}
    errors = validate_config({"hosts": 3, "events": [event]})
    assert errors == [
        "events[0].repeat.restore and repeat.restore_type are mutually exclusive"
    ]


@pytest.mark.parametrize(
    "base",
    [
        {"type": "bw_set", "nodes": [0, 1], "bandwidth": 1},
        {"type": "link_down", "nodes": [0, 1]},
        {"type": "fib_add", "host": 1, "prefix": "ccnx:/a", "next_hop": "10.0.0.2"},
    ],
    ids=["bw_set", "link_down", "fib_add"],
)
def test_duration_without_a_restore_form_is_a_valid_permanent_change(base):
    # By design: a repeat whose change is never recovered (e.g. a link that
    # stays down), not an incomplete config.
    event = {"at": 1, **base, "repeat": {"interval": 10, "duration": 5}}
    assert validate_config({"hosts": 3, "events": [event]}) == []


@pytest.mark.parametrize(
    "repeat",
    [
        {"duration": 2, "restore_type": "put"},
        {"duration": 2, "restore": {"type": "pubsub_pub", "host": 1,
                                    "uri": "ccnx:/b", "file": "b.bin"}},
        {"duration": 2, "restore": {"type": "compute_call", "host": 1,
                                    "endpoint": "http://e/p", "publish_uri": "ccnx:/c",
                                    "output_file": "o.bin"}},
    ],
    ids=["restore_type-put", "restore-pubsub_pub", "restore-compute_call"],
)
def test_restore_cannot_turn_an_event_into_a_content_event_or_compute_call(repeat):
    # The restore *target* is constrained too: otherwise a link_down could
    # restore into a publisher that FIB pre-programming never saw.
    event = {"at": 1, "type": "link_down", "nodes": [0, 1], "repeat": repeat}
    errors = validate_config({"hosts": 3, "events": [event]})
    assert errors == [
        "events[0].repeat.restore.type must not be a content event type or compute_call"
    ]


# ── links (explicit mesh topology) ──


def test_validate_links_absent_is_valid():
    # The feature's core promise: omitting `links` must not add any error --
    # the byte-identical-when-absent contract lives at the topology layer
    # (build_mesh_scenario), but validation must not gate it either.
    assert validate_config({"hosts": 3}) == []


def test_validate_links_three_host_line_is_valid():
    assert validate_config({"hosts": 3, "links": [[0, 1], [1, 2]]}) == []


def test_validate_links_accepts_reversed_pair_order():
    # [2, 1] describes the same edge as [1, 2]; only the duplicate check
    # (below) treats pair order as equivalent, construction itself does not
    # need the caller to pre-sort.
    assert validate_config({"hosts": 3, "links": [[0, 1], [2, 1]]}) == []


def test_validate_links_not_a_list():
    errors = validate_config({"hosts": 3, "links": {"a": 1}})
    assert errors == ["links must be a list"]


def test_validate_links_entry_not_a_pair():
    errors = validate_config({"hosts": 3, "links": [[0, 1, 2]]})
    assert errors == ["links[0] must be a list of 2 host indices"]


def test_validate_links_entry_not_a_list():
    errors = validate_config({"hosts": 3, "links": [0, 1]})
    assert errors == [
        "links[0] must be a list of 2 host indices",
        "links[1] must be a list of 2 host indices",
    ]


def test_validate_links_entry_non_integer_elements():
    errors = validate_config({"hosts": 3, "links": [["a", "b"]]})
    assert errors == ["links[0] must be a list of 2 host indices"]


def test_validate_links_entry_bool_elements_rejected():
    # bool is an int subclass in Python; _is_int excludes it explicitly, the
    # same way every other index field in this validator does.
    errors = validate_config({"hosts": 3, "links": [[True, 1]]})
    assert errors == ["links[0] must be a list of 2 host indices"]


def test_validate_links_self_link_rejected():
    errors = validate_config({"hosts": 3, "links": [[1, 1], [1, 2]]})
    assert errors == ["links[0] connects host 1 to itself"]


def test_validate_links_out_of_range_host_index():
    errors = validate_config({"hosts": 3, "links": [[0, 5]]})
    assert errors == ["links[0] contains out-of-range host index 5"]


def test_validate_links_both_endpoints_out_of_range_reports_both():
    errors = validate_config({"hosts": 3, "links": [[5, 6]]})
    assert errors == [
        "links[0] contains out-of-range host index 5",
        "links[0] contains out-of-range host index 6",
    ]


def test_validate_links_negative_host_index_is_out_of_range():
    errors = validate_config({"hosts": 3, "links": [[-1, 1]]})
    assert errors == ["links[0] contains out-of-range host index -1"]


def test_validate_links_range_not_checked_without_known_host_count():
    # hosts missing/invalid: range can't be judged, so only shape/self-link
    # rules apply -- the same "skip range, keep the rest" behavior
    # _validate_link_event uses for link_down/link_up.
    assert validate_config({"links": [[0, 5]]}) == []


def test_validate_links_duplicate_pair_rejected():
    errors = validate_config({"hosts": 3, "links": [[0, 1], [1, 2], [1, 0]]})
    assert errors == ["links contains duplicate link [0, 1]"]


def test_validate_links_duplicate_detection_is_order_independent():
    # [1, 0] and [0, 1] name the same edge; the message always reports the
    # sorted pair regardless of which order the duplicate used.
    errors = validate_config({"hosts": 3, "links": [[1, 0], [0, 1], [1, 2]]})
    assert errors == ["links contains duplicate link [0, 1]"]


def test_validate_links_disconnected_graph_rejected():
    errors = validate_config({"hosts": 4, "links": [[0, 1], [2, 3]]})
    assert errors == [
        "links must connect all hosts into a single connected component"
    ]


def test_validate_links_host_with_no_link_is_disconnected():
    # A host absent from every pair is, by construction, unreachable --
    # caught by the same single-component check rather than a separate
    # "every host must appear" rule.
    errors = validate_config({"hosts": 3, "links": [[0, 1]]})
    assert errors == [
        "links must connect all hosts into a single connected component"
    ]


def test_validate_links_connectivity_not_checked_when_entries_malformed():
    # A malformed entry already has its own error; piling a connectivity
    # verdict for the same links list on top would only be noise, since the
    # graph it implies is unclear while an entry is still invalid.
    errors = validate_config({"hosts": 4, "links": [[0, 1], ["x", 3]]})
    assert errors == ["links[1] must be a list of 2 host indices"]


# ── links addressing-capacity bounds (2026-10-22 review fix) ──
#
# AddressingScheme.host_ip encodes subnet_id in the 3rd octet (base + id,
# base always 0 for a /16) and host_idx + 1 in the 4th octet. Neither bound
# is visible from host-index-range/connectivity validation alone, so a
# config can pass every check above and then raise ValueError inside
# host_ip/link_network mid-setup. These pin the two exact review scenarios.


def test_validate_links_rejects_too_many_links():
    # Exact regression for the review finding: a 24-host complete graph is
    # shape/range/connectivity-valid (every pair is a real edge among hosts
    # 0..23, and a complete graph is trivially connected) but produces
    # C(24, 2) = 276 links, each claiming its own addressing subnet -- one
    # more than AddressingScheme.host_ip's 3rd octet has room for.
    links = [list(pair) for pair in itertools.combinations(range(24), 2)]
    assert len(links) == 276
    errors = validate_config({"hosts": 24, "links": links})
    assert errors == [
        "links must contain at most 255 entries (got 276); each link uses "
        "one addressing subnet and the scheme has 255 available"
    ]


def test_validate_links_rejects_host_index_beyond_addressing_max():
    # Exact regression for the review finding: a 255-host line
    # ([0,1],[1,2],...,[253,254]) is shape/range/connectivity-valid relative
    # to `hosts`, but host index 254 overflows host_ip's 4th octet
    # (host_idx + 1 must stay <= 254).
    links = [[i, i + 1] for i in range(254)]
    errors = validate_config({"hosts": 255, "links": links})
    assert errors == [
        "links[253] contains host index 254 which exceeds the addressing "
        "scheme's maximum host index (253)"
    ]


def test_validate_links_at_addressing_capacity_boundary_is_valid():
    # The boundary itself must stay accepted: exactly 255 links (one more
    # than a spanning line needs) and a maximum host index of exactly 253
    # are both still in range.
    links = [[i, i + 1] for i in range(253)]  # spanning line, hosts 0..253
    links += [[0, 2], [0, 3]]  # 2 extra edges -- 255 total, still connected
    assert len(links) == 255
    assert validate_config({"hosts": 254, "links": links}) == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("switches", 99),
        ("node_per_switch", 3),
        ("host_degree_min", 2),
        ("host_degree_max", 3),
        ("switch_use_all", True),
    ],
)
def test_validate_links_rejects_non_default_mesh_randomization_option(key, value):
    # These knobs only mean something to MeshTopo's random build; a
    # non-default value alongside `links` is very likely a leftover from a
    # config that used to request the random mesh.
    errors = validate_config(
        {"hosts": 3, "links": [[0, 1], [1, 2]], key: value}
    )
    assert errors == [
        f"links cannot be combined with a non-default {key} "
        "(mesh-randomization options have no effect once links is set)"
    ]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("switches", 10),
        ("node_per_switch", 2),
        ("host_degree_min", 1),
        ("host_degree_max", 2),
        ("switch_use_all", False),
    ],
)
def test_validate_links_accepts_default_mesh_randomization_option(key, value):
    # Mirrors the real bootstrap flow: validate_merged_args always includes
    # these keys (argparse gives each a real default), so an unset option
    # reaching validate_config at its default value must not be rejected.
    errors = validate_config(
        {"hosts": 3, "links": [[0, 1], [1, 2]], key: value}
    )
    assert errors == []


def test_validate_merged_args_links_with_all_mesh_knobs_at_default_is_valid():
    # The scenario the parametrized default-value test above checks one key
    # at a time: in the real CLI flow (bootstrap_scenario ->
    # validate_merged_args) all five mesh-randomization keys are present on
    # the merged args SIMULTANEOUSLY, each at its argparse default, because
    # every one of them has a real (non-None) default (see
    # cli/args._add_args_for_block). A presence-only contradiction check
    # (`"switches" in config`) would reject `links` on every ordinary run;
    # this pins that it does not.
    args = SimpleNamespace(
        hosts=3,
        links=[[0, 1], [1, 2]],
        switches=10,
        node_per_switch=2,
        host_degree_min=1,
        host_degree_max=2,
        switch_use_all=False,
    )

    assert validate_merged_args(args) == []


# ── prefix_routes (static prefix-to-host FIB route announcement) ──


def test_validate_prefix_routes_absent_is_valid():
    assert validate_config({"hosts": 3}) == []


def test_validate_prefix_routes_valid_mapping_is_valid():
    assert (
        validate_config(
            {"hosts": 3, "prefix_routes": {"ccnx:/test/a": 2, "ccnx:/test/b": 0}}
        )
        == []
    )


def test_validate_prefix_routes_not_a_dict():
    errors = validate_config({"hosts": 3, "prefix_routes": [["ccnx:/test/a", 2]]})
    assert errors == ["prefix_routes must be a mapping of ccnx:/ prefix to host index"]


def test_validate_prefix_routes_key_not_a_string():
    errors = validate_config({"hosts": 3, "prefix_routes": {1: 2}})
    assert errors == ["prefix_routes key 1 must be a non-empty ccnx:/ URI string"]


def test_validate_prefix_routes_key_missing_ccnx_prefix():
    errors = validate_config({"hosts": 3, "prefix_routes": {"test/a": 2}})
    assert errors == [
        "prefix_routes key 'test/a' must be a non-empty ccnx:/ URI string"
    ]


def test_validate_prefix_routes_bare_root_key_rejected():
    """2026-10-22 fix: "ccnx:/" passed startswith("ccnx:/") and was
    accepted, but it names every prefix in the namespace, not one usable
    route target -- must be rejected like any other malformed key.
    """
    errors = validate_config({"hosts": 3, "prefix_routes": {"ccnx:/": 2}})
    assert errors == [
        "prefix_routes key 'ccnx:/' must be a non-empty ccnx:/ URI string"
    ]


def test_validate_prefix_routes_value_not_an_integer():
    errors = validate_config({"hosts": 3, "prefix_routes": {"ccnx:/test/a": "h2"}})
    assert errors == ["prefix_routes['ccnx:/test/a'] must be an integer host index"]


def test_validate_prefix_routes_value_bool_rejected():
    # bool is an int subclass in Python; _is_int excludes it explicitly, the
    # same way every other index field in this validator does.
    errors = validate_config({"hosts": 3, "prefix_routes": {"ccnx:/test/a": True}})
    assert errors == ["prefix_routes['ccnx:/test/a'] must be an integer host index"]


def test_validate_prefix_routes_out_of_range_host_index():
    errors = validate_config({"hosts": 3, "prefix_routes": {"ccnx:/test/a": 5}})
    assert errors == [
        "prefix_routes['ccnx:/test/a'] contains out-of-range host index 5"
    ]


def test_validate_prefix_routes_out_of_range_at_hosts_boundary():
    """2026-10-22 fix: a `>= host_count` -> `> host_count` mutant survived
    the suite because the existing out-of-range test uses idx 5, which
    stays green under either operator. idx == host_count is the boundary
    that distinguishes them: valid indices are 0..host_count-1, so 3 with
    hosts=3 must already be out of range.
    """
    errors = validate_config({"hosts": 3, "prefix_routes": {"ccnx:/test/a": 3}})
    assert errors == [
        "prefix_routes['ccnx:/test/a'] contains out-of-range host index 3"
    ]


def test_validate_prefix_routes_negative_host_index_is_out_of_range():
    errors = validate_config({"hosts": 3, "prefix_routes": {"ccnx:/test/a": -1}})
    assert errors == [
        "prefix_routes['ccnx:/test/a'] contains out-of-range host index -1"
    ]


def test_validate_prefix_routes_range_not_checked_without_known_host_count():
    # hosts missing/invalid: range can't be judged, so only the key/value
    # shape rules apply -- mirrors _validate_links' same-named test.
    assert validate_config({"prefix_routes": {"ccnx:/test/a": 5}}) == []


def test_validate_prefix_routes_rejects_host_index_beyond_addressing_max():
    # AddressingScheme.host_ip's 4th octet (host_idx + 1) overflows past
    # 253 regardless of the declared `hosts` -- same hard limit _validate_
    # links enforces for `links[i]` host indices.
    errors = validate_config({"prefix_routes": {"ccnx:/test/a": 254}})
    assert errors == [
        "prefix_routes['ccnx:/test/a'] contains host index 254 which exceeds "
        "the addressing scheme's maximum host index (253)"
    ]


def test_validate_merged_args_prefix_routes_valid_mapping():
    args = SimpleNamespace(hosts=3, prefix_routes={"ccnx:/test/a": 2})
    assert validate_merged_args(args) == []
