"""ceforeemu-net backend: builds the experiment network without Mininet.

``ceforeemu-net`` (ferrocef repo, ``crates/net``) builds the same topology
Mininet builds (named netns ``hN``, Linux bridges ``sM``, veth ``hN-ethK``)
from a topo.json, in milliseconds instead of seconds, and changes it later
through short subcommands (``up``, ``down``, ``link``, ``bw``, ``exec``) that
print JSON lines and put the reason for a failure on stderr's last line.

:class:`CeforeEmuNet` stands where a Mininet ``net`` stood. It keeps
Mininet's names for the calls it answers with Mininet's meaning, so
everything that only runs host commands or flips one link works unchanged:
``start()``, ``stop()``, ``get(name)``, ``hosts`` and ``configLinkStatus()``.
The two calls whose Mininet form walks Link/Intf objects
(``bandwidth.set_link_bandwidth``, ``links.set_node_links_state``) check the
backend at their call site and use :meth:`CeforeEmuNet.set_bw` /
:meth:`CeforeEmuNet.switches_of`, instead of this class faking those objects.

Opt-in through the ``ceforeemu_net`` config key (CLI ``--ceforeemu-net``);
Mininet stays the default until every smoke config passes on both.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from mininet.log import info

from .command_runner import (
    ROOT_SENTINEL,
    MininetCommandRunner,
    NetnsHost,
    run_interactive,
)

# One experiment name for every CeforeEmu run. Host namespace names (hN) are
# global in the kernel anyway, so two CeforeEmu runs could not be up at once
# under different experiment names either; a fixed name lets `up` tear down
# the leftovers of a crashed run before building the new one.
EXPERIMENT = "ceforeemu"

# The end-of-run shell is looked up beside the ceforeemu-net binary, because
# both come out of the same `cargo build --release` into one target dir.
SHELL_BINARY = "ceforeemu-shell"


class CeforeEmuNetError(RuntimeError):
    """A ceforeemu-net subcommand failed; the message carries its reason."""


@dataclass(frozen=True)
class PlannedLink:
    """One host-switch link and the interface names Mininet would give it.

    ``node_port`` / ``switch_port`` are the port numbers Mininet's
    ``Topo.addPort`` stored in the link info, which is what Mininet names
    interfaces from (``<node>-eth<port>``).
    """

    node: str
    switch: str
    node_port: int
    switch_port: int

    @property
    def node_intf(self) -> str:
        """The host-side interface name, ``hN-ethK``."""
        return f"{self.node}-eth{self.node_port}"

    @property
    def switch_intf(self) -> str:
        """The switch-side interface name, ``sM-ethJ``."""
        return f"{self.switch}-eth{self.switch_port}"


def plan_links(topo) -> list[PlannedLink]:
    """List a Mininet Topo's links in an order ceforeemu-net names identically.

    Mininet names an interface from the port number ``addPort`` stored when
    ``addLink`` ran; ceforeemu-net derives it from the order links appear in
    topo.json (each node counts its links, hosts from 0, switches from 1).
    ``Topo.links()`` does not return call order, so this rebuilds an order in
    which every node's ports come out 0, 1, 2... (1, 2... for a switch): it
    repeatedly takes a link that is the next port on both of its ends. The
    real ``addLink`` call order is such an order, so one always exists for a
    Topo that numbered its own ports, and ``hN-ethK`` stays exactly what
    ``net_config.apply_ip_addr`` addresses.

    Raises:
        ValueError: for a host-host or switch-switch link (CeforeEmu builds
            neither, and ceforeemu-net does not offer them), or for ports that
            leave a gap, which no link order can reproduce.
    """
    pending: list[PlannedLink] = []
    for node1, node2, link_info in topo.links(withInfo=True):
        is_switch1 = topo.isSwitch(node1)
        if is_switch1 == topo.isSwitch(node2):
            raise ValueError(
                f"link {node1}-{node2}: ceforeemu-net links a host to a switch only"
            )
        if is_switch1:
            pending.append(
                PlannedLink(node2, node1, link_info["port2"], link_info["port1"])
            )
        else:
            pending.append(
                PlannedLink(node1, node2, link_info["port1"], link_info["port2"])
            )

    next_port: dict[str, int] = {}
    ordered: list[PlannedLink] = []
    while pending:
        for idx, link in enumerate(pending):
            if (
                next_port.get(link.node, 0) == link.node_port
                and next_port.get(link.switch, 1) == link.switch_port
            ):
                break
        else:
            stuck = ", ".join(f"{p.node_intf}/{p.switch_intf}" for p in pending)
            raise ValueError(f"no link order reproduces these port numbers: {stuck}")
        link = pending.pop(idx)
        next_port[link.node] = link.node_port + 1
        next_port[link.switch] = link.switch_port + 1
        ordered.append(link)
    return ordered


def topo_json(topo, links: Sequence[PlannedLink]) -> dict[str, Any]:
    """Build the topo.json document ``ceforeemu-net up`` reads.

    Links carry no ``addrs``: ``net_config.apply_ip_addr`` assigns every
    address after ``up`` on both backends, so the one function that computes
    them stays the only one. They carry no ``bw_mbit`` either, because
    CeforeEmu's Topos set no link options; ``--bw`` and ``bw_set`` events
    shape links after ``up`` through :meth:`CeforeEmuNet.set_bw`.
    """
    return {
        "hosts": [{"name": name} for name in topo.hosts()],
        "switches": [{"name": name} for name in topo.switches()],
        "links": [{"node": link.node, "switch": link.switch} for link in links],
    }


class CeforeEmuNet:
    """A ceforeemu-net experiment, used where CeforeEmu used Mininet's ``net``.

    Construction only plans the topology; :meth:`start` builds it and
    :meth:`stop` removes it. Every subcommand runs through the CommandRunner
    seam in the root namespace, and host commands run behind
    ``ceforeemu-net exec`` (see ``command_runner.NetnsHost``).
    """

    def __init__(
        self,
        topo,
        binary: str | Path,
        topo_json_path: str | Path,
        *,
        experiment: str = EXPERIMENT,
        runner: MininetCommandRunner | None = None,
    ):
        self.binary = str(binary)
        self.experiment = experiment
        self.topo_json_path = Path(topo_json_path)
        self.links = plan_links(topo)
        self._document = topo_json(topo, self.links)
        self._runner = runner or MininetCommandRunner(None)
        self.hosts = [
            NetnsHost(name, (self.binary, "exec", name, "--"))
            for name in topo.hosts()
        ]
        self._hosts_by_name = {host.name: host for host in self.hosts}
        # Filled by start() from the `up` summary line: ceforeemu-net's own
        # measurement of how long building the network took.
        self.setup_ms: float | None = None

    def _run(self, *args: str) -> list[dict[str, Any]]:
        """Run one subcommand and return its stdout JSON lines.

        ceforeemu-net promises that a failing command exits non-zero and its
        last stderr line says why, so that line is the whole error message.
        """
        result = self._runner.run(
            ROOT_SENTINEL, [self.binary, *args], capture_stderr=True
        )
        if result.returncode != 0 or result.timed_out:
            lines = [line for line in result.stderr.splitlines() if line.strip()]
            reason = lines[-1] if lines else "no reason on stderr"
            raise CeforeEmuNetError(
                f"ceforeemu-net {args[0]} failed (rc={result.returncode}): {reason}"
            )
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]

    def start(self) -> None:
        """Build the network (``ceforeemu-net up``), as ``Mininet.start()`` does.

        The topo.json is written to ``topo_json_path`` first, so a run's
        artifacts show exactly what was built. After ``up``, every reported
        interface name is checked against the planned one: CeforeEmu
        addresses interfaces by name, so a naming drift between the two tools
        must stop the run here rather than leave hosts unaddressed.
        """
        self.topo_json_path.write_text(
            json.dumps(self._document, indent=2) + "\n", encoding="utf-8"
        )
        lines = self._run(
            "up", str(self.topo_json_path), "--experiment", self.experiment
        )
        reported = [
            (line["intf"], line["switch_intf"])
            for line in lines
            if line.get("kind") == "link"
        ]
        planned = [(link.node_intf, link.switch_intf) for link in self.links]
        if reported != planned:
            raise CeforeEmuNetError(
                f"ceforeemu-net up named interfaces {reported}, expected {planned}"
            )
        summary = lines[-1] if lines else {}
        self.setup_ms = summary.get("setup_ms")
        info(
            f"*** ceforeemu-net up: {len(self.hosts)} hosts, "
            f"{len(self._document['switches'])} switches, "
            f"{len(self.links)} links in {self.setup_ms} ms\n"
        )

    def stop(self) -> None:
        """Remove the network (``ceforeemu-net down``), as ``Mininet.stop()`` does.

        ``down`` also kills any process still inside the experiment's
        namespaces, and is idempotent, so it is safe after a failed ``up``.
        """
        self._run("down", "--experiment", self.experiment)

    def get(self, name: str) -> NetnsHost:
        """Return host ``name``; an unknown name raises KeyError, as in Mininet."""
        return self._hosts_by_name[name]

    def configLinkStatus(self, src: str, dst: str, status: str) -> None:  # noqa: N802
        """Set both ends of every src-dst link up or down (Mininet's name).

        Unlike Mininet, which logs and carries on, a missing link raises: an
        event record should say the link_down did nothing.
        """
        self._run("link", src, dst, status, "--experiment", self.experiment)

    def set_bw(self, node: str, switch: str, mbit: float) -> None:
        """Limit both ends of every node-switch link to ``mbit`` Mbit/s."""
        # 2026-12-08 review fix: `:g` rounded to 6 significant digits.
        # repr(float) is the shortest text that parses back to the same
        # float, and Rust's f64 parser reads every form it prints.
        self._run(
            "bw", node, switch, repr(float(mbit)), "--experiment", self.experiment
        )

    def switches_of(self, node: str) -> list[str]:
        """The switches ``node`` links to, each once, in port order."""
        return list(dict.fromkeys(x.switch for x in self.links if x.node == node))

    def shell_binary(self) -> Path:
        """Where the end-of-run shell is expected: beside ceforeemu-net."""
        return Path(self.binary).with_name(SHELL_BINARY)

    def interact(self) -> None:
        """Open ``ceforeemu-shell`` on this experiment, as ``CLI(net)`` did.

        The shell's default ``--cefore-dir`` is ``{host}`` relative to its
        working directory, which it inherits from this process: the same
        ``./hN`` node directories ``cefnetdstart -d ./hN`` used. A missing
        shell binary only skips the shell; the run's results are unaffected.
        """
        shell = self.shell_binary()
        if not shell.is_file():
            info(f"*** {shell} not found; skipping the interactive shell\n")
            return
        run_interactive([str(shell), "--experiment", self.experiment])
