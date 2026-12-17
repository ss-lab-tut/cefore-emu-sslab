"""Shared cleanup helpers for Mininet/Cefore scenario shutdown."""

from mininet.clean import cleanup as mn_cleanup
from mininet.log import info

from .ceforeemu_net import CeforeEmuNet
from .command_runner import MininetCommandRunner
from .daemon_logs import cleanup_stale_cefnetd_log, cleanup_stale_csmgrd_log
from .template import cleanup_node_dirs

_CEF_PATTERNS = (
    "cefnetd",
    "csmgrd",
    "cefsubfile",
    "cefpubfile",
    "cefputfile",
    "cefgetfile",
    "cefroute",
    "cefstatus",
    "conpubd",
)


def kill_cef_processes(net) -> None:
    """Force-kill remaining Cefore commands while host namespaces still exist."""
    info("*** Killing remaining Cefore processes\n")
    runner = MininetCommandRunner(net)
    for host in net.hosts:
        for pattern in _CEF_PATTERNS:
            try:
                # pkill exits non-zero when nothing matched; that is fine here
                # (the old shell used "|| true"), so the returncode is ignored.
                runner.run(host.name, ["pkill", "-9", "-f", pattern])
            except AssertionError:
                info(
                    f"[warn] kill_cef_processes: {host.name} shell busy, skipping {pattern}\n"
                )


def cleanup_all(net, generated_dirs) -> None:
    """Run the common scenario cleanup sequence."""
    kill_cef_processes(net)
    net.stop()
    # mn -c sweeps Mininet's own leftovers (OVS bridges, controllers, stray
    # veths). A ceforeemu-net run left none: its stop() is `down`, which
    # already removed every namespace, bridge and veth the run claimed.
    if isinstance(net, CeforeEmuNet):
        # mn -c's `rm -f /tmp/*.log` is what removed this run's cefnetd/csmgrd
        # logs on Mininet (BaseScenario copies them into run_dir first). Remove
        # just those, by the names the node dirs' confs give them, before the
        # dirs themselves go.
        for idx, node_dir in enumerate(generated_dirs):
            cleanup_stale_cefnetd_log(node_dir, idx)
            cleanup_stale_csmgrd_log(node_dir, idx)
    else:
        mn_cleanup()
    cleanup_node_dirs(generated_dirs)
