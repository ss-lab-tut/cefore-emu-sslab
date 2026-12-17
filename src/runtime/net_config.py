"""Network configuration application (Mininet-dependent)."""

from dataclasses import dataclass

from mininet.log import info

from ..core.addressing import AddressingScheme, LINK_NETMASK
from ..core.fib import get_routing_strategy
from ..core.protocols import normalize_route_protocol
from ..core.topology import TopologyModel
from .command_runner import MininetCommandRunner, map_bounded


def apply_ip_addr(net, mesh_links, scheme=None, runner=None):
    """Assign IP addresses to all host interfaces.

    The explicit ``netmask`` is mandatory: ``ifconfig <iface> <ip>`` with no
    netmask applies the classful default (/8 for 10.x, /16 for 172.x), which
    collapses every interface onto one flat network and breaks per-link
    routing. Each Cefore link is a /24 (see AddressingScheme).

    Args:
        net: Mininet network instance.
        mesh_links: List of link definitions.
        scheme: AddressingScheme for IP generation (defaults to 192.168.0.0/16).
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """
    if scheme is None:
        scheme = AddressingScheme()
    runner = runner or MininetCommandRunner(net)
    for link in TopologyModel(mesh_links).links:
        for host_idx in link.hosts:
            eth_idx = link.eth_of(host_idx)
            node_name = f"h{host_idx}"
            ip = scheme.host_ip(link.subnet, host_idx)
            argv = ["ifconfig", f"{node_name}-eth{eth_idx}", str(ip), "netmask", LINK_NETMASK]
            print(node_name, "command:", argv)
            runner.run(node_name, argv)


@dataclass(frozen=True)
class RouteApplyFailure:
    """One ``cefroute add`` that did not succeed, identified by its Route."""

    source: int
    prefix: str
    next_hop_ip: str
    returncode: int | None


def _cefroute_add_command(host_idx, prefix, protocol, next_hop, node_dir=None):
    """Return (node name, argv) of the ``cefroute add`` for one FIB entry."""
    node_name = f"h{host_idx}"
    if node_dir is None:
        node_dir = f"./{node_name}"
    argv = [
        "cefroute", "add", prefix, normalize_route_protocol(protocol), next_hop,
        "-d", node_dir,
    ]
    return node_name, argv


def _report_cefroute_add(node_name, prefix, next_hop, result):
    """Log one finished ``cefroute add``: its output, and a failure.

    Kept apart from running the command so that a batch run on several
    hosts at once can still log each route in the batch's own order, with
    the same lines a one-at-a-time run prints. The argv echo is the
    caller's: a lone add prints it before running, so a hung cefroute
    still shows what it was running.
    """
    info(result.stdout)
    if result.returncode != 0:
        info(
            f"[fib] warning: cefroute add failed on {node_name} "
            f"prefix={prefix} next_hop={next_hop} "
            f"exit={result.returncode}\n"
        )


def cefroute_add(net, host_idx, prefix, protocol, next_hop, node_dir=None, runner=None):
    """Add a FIB entry via cefroute add.

    Args:
        net: Mininet network instance.
        host_idx: Host index.
        prefix: Content name prefix (e.g. "ccnx:/test/sample").
        protocol: Protocol (defaults to udp when None).
        next_hop: Next hop IP address.
        node_dir: Node directory (defaults to ./h{host_idx}).
        runner: Optional CommandRunner (defaults to a Mininet-backed one).

    Returns:
        The CommandResult. A failed add is logged as a warning here, so
        callers may ignore the return value without the failure becoming
        silent.
    """
    node_name, argv = _cefroute_add_command(host_idx, prefix, protocol, next_hop, node_dir)
    print(node_name, "command:", argv)
    runner = runner or MininetCommandRunner(net)
    result = runner.run(node_name, argv)
    _report_cefroute_add(node_name, prefix, next_hop, result)
    return result


def apply_fib_routes(net, routes, source: int | None = None, runner=None):
    """Apply precomputed FIB route entries.

    Each host's routes run one after another in ``routes`` order, and
    different hosts run at the same time (see ``map_bounded``). Hosts share
    nothing: every cefnetd keeps its own FIB, so only the order within one
    host can change what that host ends up with (the order of a prefix's
    faces, and the face ids handed out).

    Args:
        net: Mininet network instance.
        routes: Iterable of Route objects.
        source: Optional host index filter. When provided, only routes for that
            source host are applied.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).

    Returns:
        List of RouteApplyFailure, in ``routes`` order — empty when every
        route applied cleanly. Failures are also logged as warnings here, so
        callers may ignore the return value without the failure becoming
        silent.
    """
    # 2026-12-08 perf: serial cefroute adds cost ~8 ms each, 4851 of them
    # (38-41 s) at 50 hosts, the largest setup step once cefnetd started on
    # all hosts at once. cefctrl takes one prefix per call and has no batch
    # mode in Cefore 0.12, so the saving is running hosts side by side.
    runner = runner or MininetCommandRunner(net)
    selected = [r for r in routes if source is None or r.source == source]
    commands = [
        _cefroute_add_command(r.source, r.prefix, "udp", r.next_hop_ip) for r in selected
    ]
    # Each worker fills only the slots of its own host's routes, so the
    # threads never write the same slot and need no lock.
    results: list = [None] * len(selected)
    by_host: dict[int, list[int]] = {}
    for i, route in enumerate(selected):
        by_host.setdefault(route.source, []).append(i)

    def program_host(indices):
        for i in indices:
            node_name, argv = commands[i]
            results[i] = runner.run(node_name, argv)

    try:
        map_bounded(program_host, list(by_host.values()))
    finally:
        # Logged after the batch, in routes order, so the log reads as a
        # serial run did. A route with no result never ran: its host's
        # sequence stopped at an exception, which still propagates.
        for (node_name, argv), route, result in zip(commands, selected, results):
            if result is not None:
                print(node_name, "command:", argv)
                _report_cefroute_add(node_name, route.prefix, route.next_hop_ip, result)
    return [
        RouteApplyFailure(
            source=route.source,
            prefix=route.prefix,
            next_hop_ip=route.next_hop_ip,
            returncode=result.returncode,
        )
        for route, result in zip(selected, results)
        if result.returncode != 0
    ]


def apply_fib(
    net,
    mesh_links,
    k_paths,
    strategy="dijkstra",
    uri_publishers=None,
    prefix_routes=None,
    scheme=None,
    runner=None,
):
    """Apply FIB entries using the specified routing strategy.

    Args:
        net: Mininet network instance.
        mesh_links: List of link definitions.
        k_paths: Number of best next hops per destination.
        strategy: Routing strategy name (dijkstra, shortest_path, ecmp).
        uri_publishers: Optional dict mapping URI prefix to publisher host ID.
        prefix_routes: Optional dict mapping a ccnx:/ prefix to a host index
            -- a static route announcement independent of uri_publishers
            (see core.fib.compute_fib_for_uris). Routed into the same
            returned list as every other FIB entry so that host_up FIB
            restore (which replays entries by source host) carries these
            too.
        scheme: AddressingScheme for IP generation (defaults to 192.168.0.0/16).
        runner: Optional CommandRunner (defaults to a Mininet-backed one).

    Returns:
        The computed routes. Application failures are logged (and surfaced)
        by apply_fib_routes.
    """
    strat = get_routing_strategy(strategy)
    routes = strat.compute_routes(
        mesh_links, k_paths, uri_publishers, scheme=scheme, prefix_routes=prefix_routes
    )
    apply_fib_routes(net, routes, runner=runner)
    return routes


def cefroute_del(net, host_idx, prefix, protocol, next_hop, node_dir=None, runner=None):
    """Delete a FIB entry via cefroute del.

    Args:
        net: Mininet network instance.
        host_idx: Host index.
        prefix: Content name prefix (e.g. "ccnx:/test/sample").
        protocol: Protocol (e.g. "udp").
        next_hop: Next hop IP address.
        node_dir: Node directory (defaults to ./h{host_idx}).
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """
    node_name = f"h{host_idx}"
    if node_dir is None:
        node_dir = f"./{node_name}"
    argv = [
        "cefroute", "del", prefix, normalize_route_protocol(protocol), next_hop,
        "-d", node_dir,
    ]
    print(node_name, "command:", argv)
    runner = runner or MininetCommandRunner(net)
    result = runner.run(node_name, argv)
    info(result.stdout)
    return result.returncode == 0


def cefroute_enable(net, host_idx, prefix, protocol, next_hop, node_dir=None, runner=None):
    """Enable a FIB entry via cefroute enable.

    Args:
        net: Mininet network instance.
        host_idx: Host index.
        prefix: Content name prefix (e.g. "ccnx:/test/sample").
        protocol: Protocol (e.g. "udp").
        next_hop: Next hop IP address.
        node_dir: Node directory (defaults to ./h{host_idx}).
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """
    node_name = f"h{host_idx}"
    if node_dir is None:
        node_dir = f"./{node_name}"
    argv = [
        "cefroute", "enable", prefix, normalize_route_protocol(protocol), next_hop,
        "-d", node_dir,
    ]
    print(node_name, "command:", argv)
    runner = runner or MininetCommandRunner(net)
    result = runner.run(node_name, argv)
    info(result.stdout)
    return result.returncode == 0
