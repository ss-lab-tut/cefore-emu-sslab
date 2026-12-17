"""Tests for the ceforeemu-net backend (src/runtime/ceforeemu_net.py).

No ceforeemu-net binary runs here: subcommands go through a
FakeCommandRunner, so the assertions are on the argv CeforeEmu sends and on
what it does with the JSON lines and stderr it gets back. The live path is
gated by the cefore-run-tests smoke matrix with ``--ceforeemu-net``.
"""

import json
import random
from unittest.mock import MagicMock, patch

import pytest

from src.runtime.bandwidth import set_link_bandwidth
from src.runtime.ceforeemu_net import (
    CeforeEmuNet,
    CeforeEmuNetError,
    PlannedLink,
    plan_links,
    topo_json,
)
from src.runtime.cleanup import cleanup_all
from src.runtime.command_runner import (
    ROOT_SENTINEL,
    FakeCommandRunner,
    MininetCommandRunner,
    NetnsHost,
)
from src.runtime.links import set_node_links_state
from src.runtime.topo import ExplicitLinksTopo, LineTopo, MeshTopo
from mininet.topo import Topo

BIN = "/opt/ferrocef/ceforeemu-net"


def _ports_ascend_per_node(links):
    """ceforeemu-net's naming rule: each node's links, in list order, are
    ports 0, 1, 2... for a host and 1, 2, 3... for a switch."""
    seen = {}
    for link in links:
        if link.node_port != seen.get(link.node, 0):
            return False
        if link.switch_port != seen.get(link.switch, 1):
            return False
        seen[link.node] = link.node_port + 1
        seen[link.switch] = link.switch_port + 1
    return True


def _up_lines(links, setup_ms=6.0):
    """The stdout `ceforeemu-net up` prints for these links (the fields used)."""
    lines = [
        {"kind": "link", "node": lk.node, "intf": lk.node_intf,
         "switch": lk.switch, "switch_intf": lk.switch_intf, "addrs": []}
        for lk in links
    ]
    lines.append({"kind": "up", "experiment": "ceforeemu", "setup_ms": setup_ms})
    return "".join(json.dumps(line) + "\n" for line in lines)


class TestPlanLinks:
    def test_line_topo_names_match_mininet_ports(self):
        """LineTopo links switch-first (addLink(s, h)); the host end still
        becomes `node`, and each name is the port Mininet assigned."""
        links = plan_links(LineTopo(hosts=3))
        assert links == [
            PlannedLink("h0", "s0", 0, 1),
            PlannedLink("h1", "s0", 0, 2),
            PlannedLink("h1", "s1", 1, 1),
            PlannedLink("h2", "s1", 0, 2),
        ]
        assert [lk.node_intf for lk in links] == [
            "h0-eth0", "h1-eth0", "h1-eth1", "h2-eth0",
        ]

    def test_mesh_topo_host_ports_equal_mesh_links_host_eth(self):
        """apply_ip_addr addresses h{idx}-eth{host_eth[idx]}; the planned
        host port for each (host, switch) must be that same number."""
        topo = MeshTopo(
            hosts=8, swhich_num=12, rng=random.Random(42),
            node_per_switch=3, host_degree_min=2, host_degree_max=3,
        )
        links = plan_links(topo)
        planned = {(lk.node, lk.switch): lk.node_port for lk in links}
        expected = {
            (f"h{h}", entry["switch"]): eth
            for entry in topo.mesh_links
            for h, eth in entry["host_eth"].items()
        }
        assert planned == expected
        assert _ports_ascend_per_node(links)

    def test_explicit_links_topo_order_is_reproducible(self):
        topo = ExplicitLinksTopo(hosts=4, links=[[0, 1], [1, 2], [2, 3], [3, 0]])
        links = plan_links(topo)
        assert _ports_ascend_per_node(links)
        assert {(lk.node, lk.switch): lk.node_port for lk in links} == {
            (f"h{h}", entry["switch"]): eth
            for entry in topo.mesh_links
            for h, eth in entry["host_eth"].items()
        }

    def test_host_to_host_link_is_rejected(self):
        topo = Topo()
        topo.addHost("h0")
        topo.addHost("h1")
        topo.addLink("h0", "h1")
        with pytest.raises(ValueError) as exc_info:
            plan_links(topo)
        assert str(exc_info.value) == (
            "link h0-h1: ceforeemu-net links a host to a switch only"
        )

    def test_port_gap_is_rejected(self):
        """A port number no link order can produce (h0-eth1 with no eth0)."""
        topo = Topo()
        topo.addHost("h0")
        topo.addSwitch("s0")
        topo.addLink("h0", "s0", port1=1, port2=1)
        with pytest.raises(ValueError) as exc_info:
            plan_links(topo)
        assert str(exc_info.value) == (
            "no link order reproduces these port numbers: h0-eth1/s0-eth1"
        )


def test_topo_json_lists_names_only():
    topo = LineTopo(hosts=3)
    assert topo_json(topo, plan_links(topo)) == {
        "hosts": [{"name": "h0"}, {"name": "h1"}, {"name": "h2"}],
        "switches": [{"name": "s0"}, {"name": "s1"}],
        "links": [
            {"node": "h0", "switch": "s0"},
            {"node": "h1", "switch": "s0"},
            {"node": "h1", "switch": "s1"},
            {"node": "h2", "switch": "s1"},
        ],
    }


@pytest.fixture
def runner():
    return FakeCommandRunner()


@pytest.fixture
def net(tmp_path, runner):
    return CeforeEmuNet(
        LineTopo(hosts=3), BIN, tmp_path / "topo.json", runner=runner
    )


class TestCeforeEmuNet:
    def test_start_writes_topo_json_and_runs_up(self, net, runner, tmp_path):
        runner.script_run(stdout=_up_lines(net.links, setup_ms=6.5))
        with patch("src.runtime.ceforeemu_net.info"):
            net.start()
        assert runner.runs[0]["node"] == ROOT_SENTINEL
        assert runner.runs[0]["argv"] == [
            BIN, "up", str(tmp_path / "topo.json"), "--experiment", "ceforeemu",
        ]
        written = json.loads((tmp_path / "topo.json").read_text())
        assert written == topo_json(LineTopo(hosts=3), net.links)
        assert net.setup_ms == 6.5

    def test_start_stops_on_interface_name_drift(self, net, runner):
        drifted = [
            PlannedLink(lk.node, lk.switch, lk.node_port, lk.switch_port)
            for lk in net.links
        ]
        drifted[0], drifted[1] = drifted[1], drifted[0]
        runner.script_run(stdout=_up_lines(drifted))
        with pytest.raises(CeforeEmuNetError) as exc_info:
            net.start()
        reported = [(lk.node_intf, lk.switch_intf) for lk in drifted]
        planned = [(lk.node_intf, lk.switch_intf) for lk in net.links]
        assert str(exc_info.value) == (
            f"ceforeemu-net up named interfaces {reported}, expected {planned}"
        )

    def test_failure_reports_last_stderr_line(self, net, runner):
        runner.script_run(
            returncode=1,
            stderr="ceforeemu-net: waiting for the lock\nup: h0 already exists\n",
        )
        with pytest.raises(CeforeEmuNetError) as exc_info:
            net.start()
        assert str(exc_info.value) == (
            "ceforeemu-net up failed (rc=1): up: h0 already exists"
        )

    def test_stop_runs_down_for_its_experiment(self, net, runner):
        net.stop()
        assert runner.runs[-1]["argv"] == [BIN, "down", "--experiment", "ceforeemu"]

    def test_config_link_status_runs_link(self, net, runner):
        net.configLinkStatus("h1", "s0", "down")
        assert runner.runs[-1]["argv"] == [
            BIN, "link", "h1", "s0", "down", "--experiment", "ceforeemu",
        ]

    def test_set_bw_sends_mbit_without_losing_digits(self, net, runner):
        """2026-12-08 review fix: `:g` kept 6 significant digits, so
        123.4567891 Mbit was sent as 123.457."""
        net.set_bw("h1", "s1", 10)
        net.set_bw("h1", "s1", 0.5)
        net.set_bw("h1", "s1", 123.4567891)
        assert [r["argv"][1:5] for r in runner.runs] == [
            ["bw", "h1", "s1", "10.0"],
            ["bw", "h1", "s1", "0.5"],
            ["bw", "h1", "s1", "123.4567891"],
        ]

    def test_get_returns_netns_host_and_unknown_raises_key_error(self, net):
        assert net.get("h2") == NetnsHost("h2", (BIN, "exec", "h2", "--"))
        assert [h.name for h in net.hosts] == ["h0", "h1", "h2"]
        with pytest.raises(KeyError):
            net.get("h9")

    def test_switches_of_lists_each_switch_once(self, net):
        assert net.switches_of("h1") == ["s0", "s1"]
        assert net.switches_of("h0") == ["s0"]

    def test_interact_skips_when_shell_is_missing(self, tmp_path, runner):
        net = CeforeEmuNet(
            LineTopo(hosts=3), tmp_path / "ceforeemu-net", tmp_path / "t.json",
            runner=runner,
        )
        with patch("src.runtime.ceforeemu_net.run_interactive") as run_i, patch(
            "src.runtime.ceforeemu_net.info"
        ) as info:
            net.interact()
        run_i.assert_not_called()
        info.assert_called_once_with(
            f"*** {tmp_path / 'ceforeemu-shell'} not found; "
            "skipping the interactive shell\n"
        )

    def test_interact_runs_shell_beside_the_binary(self, tmp_path, runner):
        shell = tmp_path / "ceforeemu-shell"
        shell.write_text("")
        net = CeforeEmuNet(
            LineTopo(hosts=3), tmp_path / "ceforeemu-net", tmp_path / "t.json",
            runner=runner,
        )
        with patch("src.runtime.ceforeemu_net.run_interactive") as run_i:
            net.interact()
        run_i.assert_called_once_with([str(shell), "--experiment", "ceforeemu"])


class TestCallSitesOnCeforeEmuNet:
    def test_host_down_flips_every_switch_link_of_the_host(self, net, runner):
        set_node_links_state(net, "h1", "down")
        assert [r["argv"][1:5] for r in runner.runs] == [
            ["link", "h1", "s0", "down"],
            ["link", "h1", "s1", "down"],
        ]

    def test_set_link_bandwidth_runs_bw_once(self, net, runner):
        with patch("src.runtime.bandwidth.info"):
            set_link_bandwidth(net, "h0", "s0", 5.0)
        assert [r["argv"][1:5] for r in runner.runs] == [["bw", "h0", "s0", "5.0"]]

    def test_cleanup_all_runs_down_and_skips_mn_cleanup(self, net, runner, tmp_path):
        with patch("src.runtime.cleanup.mn_cleanup") as mn_cleanup, patch(
            "src.runtime.cleanup.info"
        ), patch("src.runtime.cleanup.MininetCommandRunner", return_value=runner):
            cleanup_all(net, [])
        mn_cleanup.assert_not_called()
        assert runner.runs[-1]["argv"] == [BIN, "down", "--experiment", "ceforeemu"]

    def test_cleanup_all_still_runs_mn_cleanup_for_mininet(self):
        mininet_net = MagicMock(hosts=[])
        with patch("src.runtime.cleanup.mn_cleanup") as mn_cleanup, patch(
            "src.runtime.cleanup.info"
        ):
            cleanup_all(mininet_net, [])
        mininet_net.stop.assert_called_once_with()
        mn_cleanup.assert_called_once_with()


def test_runner_runs_netns_host_commands_behind_its_exec_prefix():
    """The seam prepends the host's exec prefix; `env` stands in for
    `ceforeemu-net exec hN --` so a real process runs without a netns."""
    fake_net = MagicMock()
    fake_net.get.return_value = NetnsHost("h0", ("env",))
    result = MininetCommandRunner(fake_net).run("h0", ["echo", "on h0"])
    assert result.returncode == 0
    assert result.stdout == "on h0\n"
    fake_net.get.assert_called_once_with("h0")


def test_cleanup_all_removes_only_this_runs_daemon_logs(net, runner, tmp_path):
    """mn -c's rm of /tmp/*.log removed these on Mininet; on ceforeemu-net
    cleanup_all removes exactly the daemon logs the node dirs name."""
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    node_dir = tmp_path / "h0"
    node_dir.mkdir()
    (node_dir / "cefnetd.conf").write_text("PORT_NUM=9999\nLOCAL_SOCK_ID=3\n")
    (node_dir / "csmgrd.conf").write_text("PORT_NUM=9800\nLOCAL_SOCK_ID=4\n")
    for name in ("cefnetd_9999_3.log", "csmgrd_9800_4.log", "other.log"):
        (tmp_dir / name).write_text("x")
    with patch("src.runtime.daemon_logs._TMP_DIR", tmp_dir), patch(
        "src.runtime.cleanup.cleanup_node_dirs"
    ) as cleanup_node_dirs, patch("src.runtime.cleanup.info"), patch(
        "src.runtime.cleanup.MininetCommandRunner", return_value=runner
    ):
        cleanup_all(net, [node_dir])
    assert sorted(p.name for p in tmp_dir.iterdir()) == ["other.log"]
    cleanup_node_dirs.assert_called_once_with([node_dir])


# ---------------------------------------------------------------------------
# config and scenario wiring
# ---------------------------------------------------------------------------


def test_config_key_accepts_a_path_or_null_and_rejects_empty():
    from src.core.config.validator import validate_config

    assert validate_config({"ceforeemu_net": None}) == []
    assert validate_config({"ceforeemu_net": BIN}) == []
    assert "ceforeemu_net must be a string or null" in validate_config(
        {"ceforeemu_net": 5}
    )
    # "" would otherwise validate and quietly mean Mininet.
    assert "ceforeemu_net must be a non-empty path or null" in validate_config(
        {"ceforeemu_net": " "}
    )


@pytest.mark.parametrize("key", ["bridges", "ext"])
def test_config_rejects_what_the_backend_cannot_build_yet(key):
    from src.core.config.validator import validate_config

    value = [{"switch": 0, "root_ip": "10.9.0.1/24"}] if key == "bridges" else ["h0,eth9"]
    errors = validate_config({"ceforeemu_net": BIN, key: value})
    assert f"{key} is not supported with ceforeemu_net yet" in errors
    # Mininet runs keep both.
    assert f"{key} is not supported with ceforeemu_net yet" not in validate_config(
        {key: value}
    )


def test_bootstrap_rejects_cli_bridge_with_ceforeemu_net(tmp_path, capsys):
    from tests.cli.test_bootstrap import _parse_disaster_args, _run_bootstrap

    args = _parse_disaster_args(
        tmp_path,
        "hosts: 3\nswitches: 4\n",
        ["--no-script-log", "--ceforeemu-net", BIN,
         "--bridge", "s0,10.9.0.1/24,10.0.0.0/16"],
    )
    with pytest.raises(SystemExit) as exc_info:
        _run_bootstrap(args)
    assert exc_info.value.code == 1
    assert (
        "config error: bridge is not supported with ceforeemu_net yet"
        in capsys.readouterr().err.splitlines()
    )


def _mesh_scenario(tmp_path, ceforeemu_net):
    from argparse import Namespace

    from src.scenarios.config_driven_mesh import ConfigDrivenMeshScenario

    class _Scenario(ConfigDrivenMeshScenario):
        def configure(self, net): ...
        def run_experiment(self, net): ...
        def teardown(self, net): ...

    return _Scenario(Namespace(ceforeemu_net=ceforeemu_net), run_dir=tmp_path)


def test_scenario_builds_ceforeemu_net_when_configured(tmp_path):
    net = _mesh_scenario(tmp_path, BIN).create_mininet(LineTopo(hosts=3))
    assert isinstance(net, CeforeEmuNet)
    assert net.binary == BIN
    assert net.topo_json_path == tmp_path / "ceforeemu-net-topo.json"


def test_scenario_keeps_tclink_mininet_by_default(tmp_path):
    with patch(
        "src.scenarios.config_driven_mesh.create_tclink_mininet"
    ) as create_tclink:
        net = _mesh_scenario(tmp_path, None).create_mininet("topo")
    create_tclink.assert_called_once_with("topo")
    assert net is create_tclink.return_value


def test_run_cli_opens_the_shell_instead_of_mininet_cli(tmp_path, net):
    from src.scenarios import base

    scenario = _mesh_scenario(tmp_path, BIN)
    with patch.object(net, "interact") as interact, patch.object(base, "CLI") as cli:
        scenario.run_cli(net)
    interact.assert_called_once_with()
    cli.assert_not_called()


def _fake_binary(path):
    """A stand-in ceforeemu-net that echoes its argv, so `exec hN -- cmd`
    runs for real without a netns."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!/bin/sh\necho "$@"\n')
    path.chmod(0o755)
    return path


def test_relative_binary_still_runs_host_commands_from_the_run_dir(
    tmp_path, monkeypatch
):
    """2026-12-08 review fix: daemons start with cwd=run_dir, so a
    `./bin/ceforeemu-net` kept as given named a file that does not exist
    there. Bootstrap resolves it against the starting directory."""
    from tests.cli.test_bootstrap import _parse_disaster_args, _run_bootstrap

    binary = _fake_binary(tmp_path / "bin" / "ceforeemu-net")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.chdir(tmp_path)
    args = _parse_disaster_args(
        tmp_path,
        "hosts: 3\nswitches: 4\n",
        ["--no-script-log", "--ceforeemu-net", "./bin/ceforeemu-net"],
    )
    record = _run_bootstrap(args)
    assert record["args"].ceforeemu_net == str(binary)

    net = _mesh_scenario(run_dir, record["args"].ceforeemu_net).create_mininet(
        LineTopo(hosts=3)
    )
    result = MininetCommandRunner(net).run("h0", ["true"], cwd=str(run_dir))
    assert result.stdout == "exec h0 -- true\n"


def test_bare_binary_name_resolves_through_path(tmp_path, monkeypatch):
    from tests.cli.test_bootstrap import _parse_disaster_args, _run_bootstrap

    binary = _fake_binary(tmp_path / "bin" / "ceforeemu-net")
    monkeypatch.setenv("PATH", str(binary.parent))
    args = _parse_disaster_args(
        tmp_path,
        "hosts: 3\nswitches: 4\nceforeemu_net: ceforeemu-net\n",
        ["--no-script-log"],
    )
    assert _run_bootstrap(args)["args"].ceforeemu_net == str(binary)


def test_bare_binary_name_not_on_path_fails_before_the_run(
    tmp_path, monkeypatch, capsys
):
    from tests.cli.test_bootstrap import _parse_disaster_args, _run_bootstrap

    monkeypatch.setenv("PATH", str(tmp_path))
    args = _parse_disaster_args(
        tmp_path,
        "hosts: 3\nswitches: 4\n",
        ["--no-script-log", "--ceforeemu-net", "ceforeemu-net"],
    )
    with pytest.raises(SystemExit) as exc_info:
        _run_bootstrap(args)
    assert exc_info.value.code == 1
    assert (
        "config error: ceforeemu_net: ceforeemu-net not found on PATH"
        in capsys.readouterr().err.splitlines()
    )


def _start_flap(manager, net, sink):
    """Run one flapping manager on `net` long enough for two down/up rounds."""
    import time

    from src.core.flap_state import FlapState
    from src.runtime.failure_manager import FlexibleFailureManager, periodic_host_flap

    if manager == "periodic":
        stop = periodic_host_flap(
            net, 3, interval=0.05, down_time=0.02, rng=None, exclude=[],
            state=FlapState(), down_count=1, stagger=0, quiet=True, sink=sink,
        )
        time.sleep(0.3)
        stop.set()
    else:
        cycle = {"interval": 0.05, "duration": 0.02, "count": 1}
        mgr = FlexibleFailureManager(
            {"strategy": "cyclic", "cycles": [cycle, cycle]}, 3, rng=None,
            publisher_ids=set(), sink=sink,
        )
        _, thread = mgr.start(net, FlapState(), quiet=True)
        thread.join(timeout=3)
    time.sleep(0.1)  # let the last up timer fire


@pytest.mark.parametrize("manager", ["periodic", "cyclic"])
@pytest.mark.parametrize("action", ["down", "up"])
def test_failed_link_command_is_recorded_and_flapping_goes_on(
    manager, action, net, runner
):
    """2026-12-08 review fix: the flap/failure threads caught only Mininet's
    AssertionError/OSError, so a failed `ceforeemu-net link` killed the
    thread silently and later cycles never ran. It must be a failed record,
    as a Mininet failure is."""
    from src.runtime.command_runner import CommandResult
    from src.runtime.results_sink import RecordingSink

    def refuse(node, argv):
        if argv[1] == "link" and argv[4] == action:
            return CommandResult(1, stderr=f"link: {argv[2]}-{argv[3]} refused\n")
        return None

    runner.on_run = refuse
    sink = RecordingSink()
    with patch("src.runtime.failure_manager.info"):
        _start_flap(manager, net, sink)
    failed = [r for r in sink.records if r["event_type"] == f"host_{action}"]
    assert len(failed) >= 2
    first = failed[0]
    switch = net.switches_of(f"h{first['host']}")[0]
    assert (first["success"], first["error"]) == (
        False,
        f"ceforeemu-net link failed (rc=1): link: h{first['host']}-{switch} refused",
    )


_BW_RANGE = "must be between 0.001 and 1000 Mbit with ceforeemu_net"


@pytest.mark.parametrize("mbit", ["0", "0.0005", "1000.5"])
def test_config_rejects_bw_outside_ceforeemu_net_range(mbit):
    """`ceforeemu-net bw` refuses these mid-run (tc's HTB floor, TCLink's
    1000 Mbit cap); the config must fail before any network is built."""
    from src.core.config.validator import validate_config

    config = {
        "hosts": 3,
        "bw": [f"h0,s0,{mbit}"],
        "events": [
            {"at": 1, "type": "bw_set", "nodes": [0, 1], "bandwidth": float(mbit)},
            {"at": 2, "type": "bw_set", "nodes": [0, 1], "bandwidth": 5,
             "repeat": {"duration": 1, "restore": {"bandwidth": float(mbit)}}},
        ],
    }
    errors = validate_config({**config, "ceforeemu_net": BIN})
    assert f"bw h0,s0,{mbit}: bandwidth {_BW_RANGE}" in errors
    assert f"events[0].bandwidth {_BW_RANGE}" in errors
    assert f"events[1].repeat.restore.bandwidth {_BW_RANGE}" in errors
    # Mininet runs are unchanged.
    assert not [e for e in validate_config(config) if _BW_RANGE in e]


@pytest.mark.parametrize("mbit", ["0.001", "1000"])
def test_config_accepts_bw_at_ceforeemu_net_range_ends(mbit):
    from src.core.config.validator import validate_config

    assert validate_config({
        "ceforeemu_net": BIN,
        "hosts": 3,
        "bw": [f"h0,s0,{mbit}"],
        "events": [
            {"at": 1, "type": "bw_set", "nodes": [0, 1], "bandwidth": float(mbit)},
        ],
    }) == []


def test_bootstrap_rejects_cli_bw_outside_ceforeemu_net_range(tmp_path, capsys):
    from tests.cli.test_bootstrap import _parse_disaster_args, _run_bootstrap

    args = _parse_disaster_args(
        tmp_path,
        "hosts: 3\nswitches: 4\n",
        ["--no-script-log", "--ceforeemu-net", BIN, "--bw", "h0,s0,2000"],
    )
    with pytest.raises(SystemExit):
        _run_bootstrap(args)
    assert (
        f"config error: bw h0,s0,2000: bandwidth {_BW_RANGE}"
        in capsys.readouterr().err.splitlines()
    )
