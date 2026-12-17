"""Cefore daemon control functions."""

import os
import threading
import time
from pathlib import Path

from mininet.log import info

from .cef_argv import (
    build_ccninfo_argv,
    build_cefgetfile_argv,
    build_cefpubfile_argv,
    build_cefputfile_argv,
    build_cefsubfile_argv,
)
from .command_runner import MininetCommandRunner, map_bounded
from .cefore_conf import read_port_num
from .daemon_logs import (
    HostLogScope,
    cleanup_stale_cefnetd_log,
    cleanup_stale_csmgrd_log,
    tmp_daemon_log_paths,
)

# ccninfo self-terminates on its own once it gets a reply or hits
# CCNINFO_REPLY_TIMEOUT+1 (cefnetd.conf default 4s + 1s grace = ~5s), so this
# guard is not the primary bound — it exists to cap a *hung* binary (e.g. a
# wedged cefnetd never replying and never letting ccninfo's own timer fire)
# so a caller's run() call cannot block forever.
CCNINFO_GUARD_TIMEOUT = 10


def cefore_env_prefix(env_dir: str) -> list[str]:
    """Build the ``env CEFORE_DIR=<dir>`` argv prefix.

    Shared between ``run_ccninfo`` (event-driven, log-file mode) and
    monitoring (periodic, stdout mode).

    Why this prefix is necessary: ccninfo parses ``-d`` AFTER
    ``cef_client_init()``, so without ``CEFORE_DIR`` it reads
    ``/usr/local/cefore/cefnetd.conf``'s ``LOCAL_SOCK_ID`` and connects
    to the wrong cefnetd in multi-node Mininet runs.
    """
    return ["env", f"CEFORE_DIR={env_dir}"]


def _expected_daemon_log_path(idx: int, *, has_csmgrd: bool) -> Path:
    """Return the /tmp daemon log path that the Cefore daemon will open."""
    paths = tmp_daemon_log_paths(HostLogScope(idx, Path(f"h{idx}"), has_csmgrd))
    return paths[-1]


def cleanup_cefnetd_socket(node_dir, idx):
    """Remove stale cefnetd socket file."""
    port = read_port_num(node_dir)
    sock_path = f"/tmp/cef_{port}.{idx}"
    if os.path.exists(sock_path):
        try:
            os.remove(sock_path)
            info(f"removed stale socket {sock_path}\n")
        except OSError:
            info(f"failed to remove stale socket {sock_path}\n")


# cefctrl prints this line only once cefnetd's event loop has answered the
# status request, so its presence (not cefctrl's exit code) is the proof that
# cefnetd is serving clients. See wait_for_cefnetd for why the exit code is not.
CEFSTATUS_READY_MARKER = "CCNx Version"

# Longest pause between probes of a host whose cefnetd is not answering yet.
# Each probe spawns a process in the host, so the pause doubles from
# ``interval`` up to this cap instead of polling at the initial rate.
CEFNETD_PROBE_MAX_PAUSE = 0.5

# How long a status probe that has connected may wait for cefnetd's answer.
# cefctrl itself would wait 600 s. The readiness deadline only limits starting
# (connecting) a probe, so this is what bounds a cefnetd that accepted the
# connection and then stalls. 60 s is twice the slowest answer seen (29 s,
# 12 cefnetds starting on one core, 2026-12-08); a cefnetd silent that long
# after accepting is treated as wedged rather than slow.
CEFNETD_ANSWER_CAP = 60.0

# A status probe still running this long after it started has connected to
# cefnetd's socket. cefctrl gives up without a connection in 2-60 ms (2 ms
# when the socket file is missing, 60 ms when nothing listens on it; measured
# 2026-12-08), so 1 s leaves a wide margin for a loaded host.
CEFNETD_CONNECT_WINDOW = 1.0


def wait_for_cefnetd(
    net,
    idx,
    timeout=10,
    interval=0.05,
    runner=None,
    *,
    deadline=None,
    cancel_event=None,
    answer_cap=None,
    probe_connected=None,
):
    """Wait until cefnetd on host ``idx`` answers a status request.

    Readiness signal: a ``cefctrl status`` whose stdout carries the status
    report (``CEFSTATUS_READY_MARKER``). Prototyped against Cefore 0.12.0
    (a9564bb):

    - cefnetd binds its AF_UNIX socket ``/tmp/cef_<port>.<idx>`` ~40 ms after
      launch but enters its event loop ~0.5 s later (it first touches a ~1 GB
      TX mempool and loads the forwarding plugin, and can still exit, e.g.
      when ``$USER`` is unset). A bare connect() therefore says "ready" half a
      second early, and cefroute's 1 s response wait can then expire under
      load. So a socket probe is not used.
    - cefctrl exits 0 whenever connect() succeeded, even when cefnetd closes
      the connection without answering ("cefnetd does not send response" on
      stderr), so the exit code is the same weak connect check. The report on
      stdout is the signal, whatever the exit code: a report that arrived
      just as the probe was killed at its bound still exits -15.
    - While the socket is missing cefctrl fails in a few ms; once connected
      it blocks until cefnetd answers. Failed probes back off (see
      ``CEFNETD_PROBE_MAX_PAUSE``) because each spawns a process.

    The probe runs ``cefctrl status`` itself, the command the
    ``/usr/local/bin/cefstatus`` sh wrapper runs with the same arguments.

    The deadline limits starting a probe, not waiting for an answer: a probe
    started before the deadline runs until cefnetd answers or closes the
    connection, the wait is cancelled, or ``answer_cap`` passes; a probe
    killed at ``answer_cap`` gives the host up, with no further probe. A
    probe that cannot connect ends on its own within milliseconds, so only a
    probe that has connected ever runs past the deadline. 2026-12-08 review fix: each
    probe used to be killed at the deadline, so a cefnetd that bound its
    socket and then stalled (CPU starvation) had to answer inside the window,
    where the old serial wait (an unbounded ``cefstatus``) only needed it to
    accept the connection there and was ready when it answered at 13.5 s.

    Args:
        net: Mininet network instance.
        idx: Host index.
        timeout: Maximum time in seconds to keep starting probes when
            ``deadline`` is None.
        interval: First pause after a failed probe, in seconds.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
        deadline: Optional callable returning the current time after which no
            new probe starts, as a ``time.monotonic()`` value. It is re-read
            before every probe, so a caller waiting on many hosts can move it
            while this waits.
        cancel_event: Optional event; once set, the probe in flight is
            killed and this returns False without logging.
        answer_cap: Longest any single probe may run, in seconds; defaults to
            the larger of ``CEFNETD_ANSWER_CAP`` and ``timeout``. cefctrl
            would otherwise wait 600 s on a wedged cefnetd; the runner kills
            the probe's whole process group at this bound.
        probe_connected: Optional callable. Called with True once a probe has
            outlived ``CEFNETD_CONNECT_WINDOW`` (it has connected and is
            waiting for the answer) and with ``(False, capped)`` when that
            probe ends, ``capped`` True when it was killed at ``answer_cap``,
            so a caller can hold other hosts' deadlines while an answer is
            pending.

    Returns:
        True if ready, False if the deadline passed, a probe reached
        ``answer_cap``, or the wait was cancelled.
    """
    node_name = f"h{idx}"
    runner = runner or MininetCommandRunner(net)
    if answer_cap is None:
        answer_cap = max(CEFNETD_ANSWER_CAP, timeout)
    if deadline is None:
        fixed_deadline = time.monotonic() + timeout

        def deadline():
            return fixed_deadline

    pause = interval
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if deadline() - time.monotonic() <= 0:
            break
        result = _probe_cefnetd(
            runner, node_name, answer_cap, cancel_event, probe_connected
        )
        if CEFSTATUS_READY_MARKER in result.stdout:
            return True
        if result.timed_out:
            # 2026-12-08 review fix: a probe killed at the answer cap means
            # cefnetd accepted and stayed silent that long, so the host is
            # given up. Re-probing connected again and held the other hosts'
            # deadline for another cap, until the fleet's ceiling.
            break
        if cancel_event is not None:
            if cancel_event.wait(pause):
                return False
        else:
            time.sleep(pause)
        pause = min(pause * 2, CEFNETD_PROBE_MAX_PAUSE)
    log_path = _expected_daemon_log_path(idx, has_csmgrd=False)
    info(f"{node_name} cefnetd not ready; check {log_path}\n")
    return False


def _probe_cefnetd(runner, node_name, answer_cap, cancel_event, probe_connected):
    """Run one ``cefctrl status`` probe; report it as connected if it lingers.

    "Connected" is inferred from the probe still running after
    ``CEFNETD_CONNECT_WINDOW``: cefctrl without a connection exits in
    milliseconds, so a probe alive past the window is waiting for cefnetd's
    answer. ``probe_connected(False, capped)`` always follows a ``True``
    call, even when the probe is cancelled or raises, so a caller's hold is
    released.
    """
    argv = ["cefctrl", "status", "-d", f"./{node_name}"]
    if probe_connected is None:
        return runner.run(
            node_name, argv, timeout=answer_cap, cancel_event=cancel_event
        )
    connected = threading.Event()

    def mark_connected():
        connected.set()
        probe_connected(True)

    timer = threading.Timer(CEFNETD_CONNECT_WINDOW, mark_connected)
    timer.daemon = True
    timer.start()
    result = None
    try:
        result = runner.run(
            node_name, argv, timeout=answer_cap, cancel_event=cancel_event
        )
        return result
    finally:
        # join() after cancel(): a timer already firing finishes its True
        # call before the False below, so the two never arrive out of order.
        timer.cancel()
        timer.join()
        if connected.is_set():
            probe_connected(False, result is not None and result.timed_out)


def wait_for_csmgrd(net, idx, timeout=10, interval=0.05, runner=None):
    """Wait for csmgrd to become ready.

    Readiness signal: ``csmgrstatus`` exits 0, which needs a full TCP
    request/response round trip with csmgrd (it exits non-zero on connect
    failure or its own 10 s reply timeout). csmgrd answers within ~10 ms of
    launch, so the poll interval, not csmgrd, bounded this wait at the old
    0.5 s interval.

    Args:
        net: Mininet network instance.
        idx: Host index.
        timeout: Maximum wait time in seconds.
        interval: Check interval in seconds.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).

    Returns:
        True if ready, False if timeout.
    """
    node_name = f"h{idx}"
    runner = runner or MininetCommandRunner(net)
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = runner.run(node_name, ["csmgrstatus"], log_path=os.devnull)
        if result.returncode == 0:
            return True
        time.sleep(interval)
    log_path = _expected_daemon_log_path(idx, has_csmgrd=True)
    info(f"{node_name} csmgrd not ready after {timeout}s; check {log_path}\n")
    return False


def start_csmgrd(net, idx, log_dir=None, runner=None):
    """Launch the cache manager daemon for a host; do not wait for it.

    ``csmgrdstart`` backgrounds csmgrd and returns at once, so this returns
    before csmgrd listens. Callers wait with :func:`wait_for_csmgrd` before
    starting another csmgrd (see DaemonFleet.start_all for why csmgrds must
    not start together) and before that host's cefnetd, which connects to
    csmgrd during its own startup.

    Args:
        net: Mininet network instance.
        idx: Host index.
        log_dir: Command working directory. Cefore writes daemon logs under /tmp.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """
    node_name = f"h{idx}"
    cleanup_stale_csmgrd_log(node_name, idx)
    runner = runner or MininetCommandRunner(net)
    if log_dir is not None:
        abs_node_dir = os.path.abspath(f"./{node_name}")
        argv = ["csmgrdstart", "-d", abs_node_dir]
        cwd = str(log_dir)
    else:
        argv = ["csmgrdstart", "-d", f"./{node_name}"]
        cwd = None
    info(f"{node_name} command: {argv} cwd: {cwd}\n")
    runner.run(node_name, argv, cwd=cwd, log_path=os.devnull)


def stop_csmgrd(net, idx, runner=None):
    """Stop cache manager daemon for a host.

    Args:
        net: Mininet network instance.
        idx: Host index.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """
    node_name = f"h{idx}"
    argv = ["csmgrdstop", "-d", f"./{node_name}"]
    info("hosts[", idx, "]:", argv, "\n")
    runner = runner or MininetCommandRunner(net)
    runner.run(node_name, argv)


def start_cefnetd(net, idx, log_dir=None, runner=None):
    """Launch the cefnetd forwarding daemon for a host; do not wait for it.

    ``cefnetdstart`` backgrounds cefnetd and returns at once. Clients that
    connect before cefnetd listens fail, so callers must wait with
    :func:`wait_for_cefnetd` before running any Cefore client on the host.

    Args:
        net: Mininet network instance.
        idx: Host index.
        log_dir: Command working directory. Cefore writes daemon logs under /tmp.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """
    node_name = f"h{idx}"
    cleanup_cefnetd_socket(node_name, idx)
    cleanup_stale_cefnetd_log(node_name, idx)
    runner = runner or MininetCommandRunner(net)
    if log_dir is not None:
        abs_node_dir = os.path.abspath(f"./{node_name}")
        argv = ["cefnetdstart", "-d", abs_node_dir]
        cwd = str(log_dir)
    else:
        argv = ["cefnetdstart", "-d", f"./{node_name}"]
        cwd = None
    info(f"{node_name} command: {argv} cwd: {cwd}\n")
    # 2026-12-08 setup-time fix: a fixed time.sleep(1) used to follow this
    # launch, serialising setup at ~1 s per host (12 hosts: 20 s configure()).
    # Readiness is now wait_for_cefnetd's status round trip, run for every
    # host at once by DaemonFleet.wait_ready.
    runner.run(node_name, argv, cwd=cwd, log_path=os.devnull)


def stop_cefnetd(net, idx, runner=None):
    """Stop cefnetd forwarding daemon for a host.

    Args:
        net: Mininet network instance.
        idx: Host index.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """
    node_name = f"h{idx}"
    argv = ["cefnetdstop", "-F", "-d", f"./{node_name}"]
    info("hosts[", idx, "]:", argv, "\n")
    runner = runner or MininetCommandRunner(net)
    runner.run(node_name, argv)


def run_cefputfile(
    runner,
    host_idx,
    uri,
    file_path="./sample-putfile",
    rate=None,
    block_size=None,
    expiry=None,
    cache_time=None,
    valid_algo=None,
    port_num=None,
    *,
    log_name,
    timeout=None,
    cancel_event=None,
):
    """Run cefputfile to publish content.

    Args:
        runner: CommandRunner used to execute the command.
        host_idx: Publisher host index.
        uri: Content URI.
        file_path: Path to the file to publish (default: ./sample-putfile).
        rate: Transfer rate to cefnetd (Mbps).
        block_size: Max payload length (bytes) of the Content Object.
        expiry: Lifetime (seconds) of the Content Object.
        cache_time: Period (seconds) after which cached Content Objects are deleted.
        valid_algo: Validation algorithm (crc32c or rsa-sha256).
        port_num: Port number.
        log_name: Name of the log file.
        timeout: Optional maximum number of seconds to wait.
        cancel_event: Optional threading event used to cancel the command.

    Returns:
        exit_code: Exit code of the command.
    """
    node_name = f"h{host_idx}"
    argv = build_cefputfile_argv(
        uri,
        file_path,
        node_name=node_name,
        rate=rate,
        block_size=block_size,
        expiry=expiry,
        cache_time=cache_time,
        valid_algo=valid_algo,
        port_num=port_num,
    )
    info(f"{node_name} command: {argv}\n")
    result = runner.run(
        node_name,
        argv,
        log_path=log_name,
        timeout=timeout,
        cancel_event=cancel_event,
    )
    return result.returncode


def run_cefgetfile(
    runner,
    host_idx,
    uri,
    output_path,
    owner_only=False,
    chunk=None,
    pipeline=None,
    valid_algo=None,
    port_num=None,
    sg: bool = False,
    *,
    log_name,
    timeout=None,
    cancel_event=None,
):
    """Run cefgetfile to retrieve content.

    Args:
        runner: CommandRunner used to execute the command.
        host_idx: Consumer host index.
        uri: Content URI.
        output_path: Path to save retrieved file.
        owner_only: If True, add -o flag for owner-only mode.
        chunk: Maximum number of chunks to retrieve.
        pipeline: Number of pipeline.
        valid_algo: Validation algorithm (crc32c or rsa-sha256).
        port_num: Port number.
        sg (bool): If True, pass -z sg (Send Long Life Interest) flag.
        log_name: Name of the log file.
        timeout: Optional maximum number of seconds to wait.
        cancel_event: Optional threading event used to cancel the command.

    Returns:
        exit_code: Exit code of the command.
    """
    node_name = f"h{host_idx}"
    argv = build_cefgetfile_argv(
        uri,
        output_path,
        node_name=node_name,
        owner_only=owner_only,
        chunk=chunk,
        pipeline=pipeline,
        valid_algo=valid_algo,
        port_num=port_num,
        sg=sg,
    )
    info(f"{node_name} command: {argv}\n")
    result = runner.run(
        node_name,
        argv,
        log_path=log_name,
        timeout=timeout,
        cancel_event=cancel_event,
    )
    return result.returncode


def run_ccninfo(
    runner,
    host_idx,
    uri,
    *,
    log_name,
    cache_info=False,
    owner_only=False,
    hop_count=None,
    skip_hop=None,
    valid_algo=None,
    timeout=CCNINFO_GUARD_TIMEOUT,
    cancel_event=None,
    cefore_env_dir=None,
):
    """Run ccninfo to query cache/path information for a content prefix.

    Args:
        runner: CommandRunner used to execute the command.
        host_idx: Querying host index.
        uri: Content name prefix to query.
        cache_info: If True, add -c flag to request cache info/RTT.
        owner_only: If True, add -o flag for owner-only query.
        hop_count: Max number of routers to trace.
        skip_hop: Number of upstream routers to skip.
        valid_algo: Validation algorithm (crc32c or rsa-sha256).
        log_name: Name of the log file.
        timeout: Maximum number of seconds to wait (default:
            CCNINFO_GUARD_TIMEOUT — bounds a hung binary; ccninfo itself
            self-terminates well before this under normal operation).
        cancel_event: Optional threading event used to cancel the command.
        cefore_env_dir: When set, prepend ``env CEFORE_DIR=<path>`` to the
            command so ccninfo reads the correct node's cefnetd.conf.

    Returns:
        CommandResult: the full result, not just the exit code. Unlike
        run_cefputfile/run_cefgetfile (which return a bare returncode — a
        legacy contract this function does not copy), interpreting a ccninfo
        run requires timed_out/cancelled: a real reply, a timeout, and a
        cancellation can all surface as similar-looking exit codes, and the
        verdict layer needs to tell them apart.
    """
    node_name = f"h{host_idx}"
    argv = build_ccninfo_argv(
        uri,
        node_name=node_name,
        cache_info=cache_info,
        owner_only=owner_only,
        hop_count=hop_count,
        skip_hop=skip_hop,
        valid_algo=valid_algo,
    )
    # 2026-07-27 upstream bug workaround — see cefore_env_prefix docstring.
    if cefore_env_dir is not None:
        argv = [*cefore_env_prefix(cefore_env_dir), *argv]
    info(f"{node_name} command: {argv}\n")
    return runner.run(
        node_name,
        argv,
        log_path=log_name,
        timeout=timeout,
        cancel_event=cancel_event,
    )


def status_output(result) -> str:
    """Return a display-safe output string from a CommandResult.

    Preserves the ``"error: command timeout"`` sentinel so that the
    monitor.json output field and debug FIB dumps show the same
    timeout diagnostic as the pre-S7 string-returning wrappers did.
    """
    if result.timed_out:
        return "error: command timeout"
    return result.stdout


# Hosts asked at once by run_cefstatus_all. Not the CPU count: a cefstatus
# spends its time asleep in cefctrl's fixed 200 ms wait (CefC_StatusRspWait)
# before it reads the answer, so the cores are not what limits it. The cap
# only keeps a large topology from starting a cefctrl per host in one burst.
CEFSTATUS_ALL_WORKERS = 16


def _cefstatus_command(host_idx):
    """Return (node name, argv) of the ``cefstatus`` for one host."""
    node_name = f"h{host_idx}"
    return node_name, ["cefstatus", "-d", f"./{node_name}"]


def run_cefstatus(net, host_idx, *, quiet=False, timeout=None, runner=None):
    """Run cefstatus to display FIB state.

    Returns:
        CommandResult with returncode, stdout, and timeout/cancel flags.
    """
    node_name, argv = _cefstatus_command(host_idx)
    if not quiet:
        info(f"{node_name} command: {argv}\n")
    runner = runner or MininetCommandRunner(net)
    result = runner.run(node_name, argv, timeout=timeout)
    if not quiet:
        info(status_output(result))
    return result


def run_cefstatus_all(net, host_num, runner=None):
    """Run cefstatus for all hosts and log each host's report in host order.

    Args:
        net: Mininet network instance.
        host_num: Total number of hosts.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """
    # 2026-12-08 perf: each cefstatus sits in cefctrl's ~200 ms reply wait,
    # so one host after another cost 2.6 s at 12 hosts and 10.9 s at 50.
    # The hosts' cefnetds are independent, so they are asked side by side;
    # the reports are logged afterwards, in host order, as a serial pass
    # printed them.
    runner = runner or MininetCommandRunner(net)
    results = map_bounded(
        lambda host_idx: run_cefstatus(net, host_idx, quiet=True, runner=runner),
        list(range(host_num)),
        max_workers=CEFSTATUS_ALL_WORKERS,
    )
    info("\nFIB status per host:\n")
    for host_idx, result in enumerate(results):
        node_name, argv = _cefstatus_command(host_idx)
        info(f"{node_name} command: {argv}\n")
        info(status_output(result))


def start_cefsubfile(
    runner,
    host_idx,
    uri,
    output_path=None,
    pipeline=None,
    ri_valid_algo=None,
    td_valid_algo=None,
    port_num=None,
    *,
    log_name,
):
    """Start cefsubfile in the background (non-blocking).

    Builds the same cefsubfile argv but returns a CommandHandle immediately
    without waiting. The caller waits on it through the runner.

    Args:
        runner: CommandRunner used to start the command.
        host_idx: Subscriber host index.
        uri: Content URI.
        output_path: Directory path to output content. cefsubfile creates files
            named ``RNP0x<hex>.out`` under this directory (use "-" for stdout).
        pipeline: Number of pipeline.
        ri_valid_algo: Validation algorithm for Reflexive Interest.
        td_valid_algo: Validation algorithm for Trigger Data.
        port_num: Port number.
        log_name: Name of the log file.

    Returns:
        CommandHandle for the running cefsubfile process.
    """
    node_name = f"h{host_idx}"
    argv = build_cefsubfile_argv(
        uri,
        node_name=node_name,
        output_path=output_path,
        pipeline=pipeline,
        ri_valid_algo=ri_valid_algo,
        td_valid_algo=td_valid_algo,
        port_num=port_num,
    )
    info(f"{node_name} command: {argv}\n")
    return runner.start(node_name, argv, log_path=log_name)


def run_cefpubfile(
    runner,
    host_idx,
    uri,
    file_path,
    rate=None,
    block_size=None,
    expiry=None,
    cache_time=None,
    lifetime=None,
    retry_limit=None,
    target=None,
    ti_valid_algo=None,
    rd_valid_algo=None,
    port_num=None,
    *,
    log_name,
):
    """Start cefpubfile in the background (non-blocking).

    Returns a CommandHandle immediately; the caller waits on it through the
    runner (cefpubfile is long-running in the pub/sub model).

    Args:
        runner: CommandRunner used to start the command.
        host_idx: Publisher host index.
        uri: Content URI.
        file_path: Path to the file to publish.
        rate: Transfer rate to cefnetd (Mbps).
        block_size: Max payload length (bytes) of the Content Object.
        expiry: Lifetime (seconds) of the Content Object.
        cache_time: Period (seconds) after which cached Content Objects are deleted.
        lifetime: Lifetime of Trigger Interest.
        retry_limit: Retry limit of Trigger Interest.
        target: Use Long Life Interest for Trigger Interest or/and Reflexive Interest (trg | ref | both).
        ti_valid_algo: Validation algorithm for Trigger Interest (crc32c or rsa-sha256).
        rd_valid_algo: Validation algorithm for Reflexive Data (crc32c or rsa-sha256).
        port_num: Port number.
        log_name: Name of the log file.

    Returns:
        CommandHandle for the running cefpubfile process.
    """
    node_name = f"h{host_idx}"
    argv = build_cefpubfile_argv(
        uri,
        file_path,
        node_name=node_name,
        rate=rate,
        block_size=block_size,
        expiry=expiry,
        cache_time=cache_time,
        lifetime=lifetime,
        retry_limit=retry_limit,
        target=target,
        ti_valid_algo=ti_valid_algo,
        rd_valid_algo=rd_valid_algo,
        port_num=port_num,
    )
    info(f"{node_name} command: {argv}\n")
    return runner.start(node_name, argv, log_path=log_name)


def run_csmgrstatus(
    net,
    host_idx,
    uri=None,
    port_num=None,
    host=None,
    log_name=None,
    quiet=False,
    timeout=None,
):
    """Run csmgrstatus to query cache manager status.

    Returns:
        CommandResult with returncode, stdout, and timeout/cancel flags.
    """
    node_name = f"h{host_idx}"
    argv = ["csmgrstatus"]
    if uri is not None:
        argv.append(uri)
    if port_num is not None:
        argv.extend(["-p", str(port_num)])
    if host is not None:
        argv.extend(["-h", host])

    if not quiet:
        info(f"{node_name} command: {argv} log: {log_name}\n")

    runner = MininetCommandRunner(net)
    if log_name:
        result = runner.run(
            node_name, argv, log_path=log_name, capture_stderr=True, timeout=timeout
        )
        return result
    result = runner.run(node_name, argv, timeout=timeout)
    if not quiet:
        info(status_output(result))
    return result
