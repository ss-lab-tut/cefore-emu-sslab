"""DaemonFleet: lifecycle of the Cefore daemons for one experiment.

Owns the csmgrd -> cefnetd startup order, the readiness policy
(warn vs raise), stop-failure aggregation, and started-daemon tracking,
so scenarios do not replicate the daemon loops.

cefnetd is launched on every host first and then awaited on all hosts
together, so setup pays one cefnetd startup rather than one per host.
"""

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mininet.log import info

from .cefore import (
    CEFNETD_ANSWER_CAP,
    start_cefnetd,
    start_csmgrd,
    stop_cefnetd,
    stop_csmgrd,
    wait_for_cefnetd,
    wait_for_csmgrd,
)
from .command_runner import MininetCommandRunner


def _host_idx(node_name):
    """Host index of a Node name ("h3" -> 3)."""
    return int(node_name[1:])


def build_fleet(
    net,
    host_num,
    csmgrd_host_ids,
    run_dir,
    *,
    cefnetd_timeout=10,
    readiness_policy="warn",
):
    """Build a DaemonFleet from host-count and decided csmgrd host ids.

    start_all()/wait_ready() remain caller-owned so teardown fallback can build
    the same fleet shape without starting anything.
    """
    run_dir = Path(run_dir)
    log_dir = str(run_dir) if run_dir != Path(".") else None
    return DaemonFleet(
        net,
        node_names=[f"h{idx}" for idx in range(host_num)],
        csmgrd_nodes={f"h{idx}" for idx in csmgrd_host_ids},
        log_dir=log_dir,
        cefnetd_timeout=cefnetd_timeout,
        readiness_policy=readiness_policy,
    )


class _ReadinessClock:
    """When the concurrent cefnetd wait stops starting probes, for all hosts.

    Rule: no new status probe starts once ``per_host_timeout`` x (hosts still
    waiting) seconds pass with no progress, where progress is a host
    answering or a connected probe ending before the answer cap. While any
    host's probe is connected and waiting for cefnetd's answer, the clock
    holds and no host gives up. The deadline is re-read before each probe, so
    it moves as hosts answer. A probe that already connected is never cut
    short by it; only the answer cap bounds that probe, and a probe killed at
    the cap gives its host up (see ``wait_for_cefnetd``).

    Why (2026-12-08 review fixes): the old wait went host by host. Each host
    got its own timeout, starting when the previous host's wait ended, to get
    a ``cefstatus`` connected, and that ``cefstatus`` then waited without a
    bound for the answer. One fixed timeout for all hosts failed every host
    when 12 cefnetds on one core took up to 29 s, and killing probes at the
    deadline failed a cefnetd that bound its socket and then stalled, where
    the old wait was ready when it answered.

    Guarantee against the old wait, for any times at which hosts would
    connect and answer: if every host that connects answers within the
    answer cap of connecting, every host the old wait marked ready is marked
    ready here (checked by simulating both rules over random connect and
    answer times). The old wait could only reach past the last progress by
    one timeout per host still to wait for, plus the full answer time of a
    host it was connected to; this rule allows the first and holds for the
    second. The one case where it is stricter: a host that connects and
    stays silent past the cap is given up there, where the old wait held
    everything for cefctrl's 600 s and was ready if the answer came by then.
    Its probe's end is not progress, so it holds the others for one cap at
    most. A probe counts as connected only after ``CEFNETD_CONNECT_WINDOW``,
    so a deadline that expires within that first second of a connection does
    not hold.

    Cost: a host that never connects (crashed, or never bound its socket)
    costs about one timeout after the last progress. Holds that end before
    the cap are progress, so cefnetds that keep accepting and closing without
    answering could hold the clock forever; ``DaemonFleet.wait_ready`` ends
    every wait at a hard ceiling for that.
    """

    def __init__(self, per_host_timeout, waiting):
        self._per_host_timeout = per_host_timeout
        self._waiting = waiting
        self._last_progress = time.monotonic()
        self._held = 0
        self._lock = threading.Lock()

    def deadline(self):
        """The time after which no probe starts, as ``time.monotonic()``."""
        with self._lock:
            if self._held:
                return math.inf
            return self._last_progress + self._per_host_timeout * self._waiting

    def host_ready(self):
        """Record that one more host answered just now."""
        with self._lock:
            self._waiting -= 1
            self._last_progress = time.monotonic()

    def probe_connected(self, connected, capped=False):
        """Hold the clock while a probe waits for its answer (True), or end
        that hold (False). Ending a hold before the cap is progress: the old
        wait started the next host's timeout when the previous host's probe
        returned, answered or not. It also keeps the deadline up in the
        moment between an answered probe ending and its host being recorded
        ready. A hold ``capped`` (killed at the answer cap) is not progress:
        that host is given up, and counting it would let it hold the others
        for another timeout."""
        with self._lock:
            if connected:
                self._held += 1
            else:
                self._held -= 1
                if not capped:
                    self._last_progress = time.monotonic()


class DaemonFleet:
    """Start, readiness-check, and stop csmgrd/cefnetd across all hosts.

    Args:
        net: Mininet network instance.
        node_names: Node names of every host in the experiment.
        csmgrd_nodes: Node names that run a cache manager (csmgrd).
        log_dir: Directory for daemon log files (None = CWD).
        cefnetd_timeout: cefnetd readiness timeout per host in seconds; see
            :class:`_ReadinessClock` for how the concurrent wait spends it.
        readiness_policy: "warn" logs not-ready hosts and continues;
            "raise" raises RuntimeError before FIB programming.
        runner: Optional CommandRunner (defaults to a Mininet-backed one).
    """

    def __init__(
        self,
        net,
        *,
        node_names,
        csmgrd_nodes=(),
        log_dir=None,
        cefnetd_timeout=10,
        readiness_policy="warn",
        runner=None,
    ):
        if readiness_policy not in ("warn", "raise"):
            raise ValueError("readiness_policy must be 'warn' or 'raise'")
        self._net = net
        self.node_names = list(node_names)
        self.csmgrd_nodes = set(csmgrd_nodes)
        self._log_dir = log_dir
        self._cefnetd_timeout = cefnetd_timeout
        self._readiness_policy = readiness_policy
        self._runner = runner or MininetCommandRunner(net)
        self.started_csmgrd = set()

    def start_all(self):
        """Start csmgrd host by host, then launch cefnetd on every host.

        cefnetd connects to its host's csmgrd while it starts up and drops
        to no-cache mode when csmgrd is not listening, so every csmgrd must
        answer before any cefnetd launches. cefnetd itself is only launched
        here; :meth:`wait_ready` waits for all of them at once.

        csmgrd stays one host at a time, each awaited before the next starts:
        Cefore 0.12's csmgrd hands status (and other TCP) requests to worker
        threads through two fixed, machine-wide sockets
        (``/tmp/csmgr_status_process_thread``, ``/tmp/csmgr_other_process_thread``),
        and each csmgrd that starts rebinds them. Started together, the
        csmgrds race for those paths and a host's csmgrstatus can be answered
        by another host's csmgrd or not at all (2026-12-08: 4 of 6 csmgrds
        never answered in a 12-host run). Started in order, each readiness
        probe runs while its own csmgrd owns the paths, and the last-started
        csmgrd ends up owning them, exactly as before. csmgrd answers ~10 ms
        after launch, so this costs little.

        2026-12-08 setup-time fix: cefnetd used to be started host by host
        with a fixed 1 s sleep after each (~1 s per host); see wait_ready.
        """
        for name in sorted(self.csmgrd_nodes, key=_host_idx):
            idx = _host_idx(name)
            start_csmgrd(self._net, idx, log_dir=self._log_dir, runner=self._runner)
            self.started_csmgrd.add(name)
            # A csmgrd that does not answer keeps the old policy: the host and
            # its log path are logged and the run continues (that cefnetd
            # then runs without a cache, which its own log records).
            wait_for_csmgrd(self._net, idx, runner=self._runner)
        for name in self.node_names:
            start_cefnetd(
                self._net, _host_idx(name), log_dir=self._log_dir,
                runner=self._runner,
            )

    def wait_ready(self):
        """Wait for cefnetd on every host at once; apply the readiness policy.

        Hosts stop starting probes once ``cefnetd_timeout`` x (hosts still
        waiting) seconds pass with no host answering and no probe waiting for
        an answer; a probe that has connected runs on until cefnetd answers
        or ``CEFNETD_ANSWER_CAP`` passes, and a host whose probe reaches the
        cap is given up. Nothing runs past ``(cefnetd_timeout + cap)`` x
        hosts. :class:`_ReadinessClock` states how this compares with the old
        host-by-host wait.

        Returns:
            Node names that did not become ready. With the "raise" policy a
            RuntimeError is raised instead when any host is not ready.
        """
        answer_cap = max(CEFNETD_ANSWER_CAP, self._cefnetd_timeout)
        clock = _ReadinessClock(self._cefnetd_timeout, len(self.node_names))
        # Set when wait_ready is leaving early (Ctrl-C, a failed probe, the
        # ceiling): each host's wait kills its probe and returns, so leaving
        # does not first sit out every other host's remaining timeout.
        stop = threading.Event()
        # Hard ceiling: one timeout plus one answer cap per host, the old
        # worst case with cefctrl's 600 s replaced by the cap. Only chains of
        # holds that each end before the cap reach it (cefnetds that accept
        # and close without answering, or hosts that each answer just inside
        # the cap one after another); at it every probe in flight is killed
        # and every host not yet ready is given up, so no wait runs past it.
        ceiling = threading.Timer(
            len(self.node_names) * (self._cefnetd_timeout + answer_cap), stop.set
        )
        ceiling.daemon = True
        ceiling.start()

        def wait_one(name):
            ready = wait_for_cefnetd(
                self._net, _host_idx(name), timeout=self._cefnetd_timeout,
                runner=self._runner, deadline=clock.deadline, cancel_event=stop,
                answer_cap=answer_cap, probe_connected=clock.probe_connected,
            )
            if ready:
                clock.host_ready()
            return ready

        # One thread per host: each wait mostly blocks in a cefctrl process,
        # not in Python. Results keep node_names order.
        pool = ThreadPoolExecutor(max_workers=max(1, len(self.node_names)))
        try:
            ready = list(pool.map(wait_one, self.node_names))
        finally:
            ceiling.cancel()
            stop.set()
            pool.shutdown(wait=True)
        not_ready = [name for name, ok in zip(self.node_names, ready) if not ok]
        if self._readiness_policy == "warn":
            for name in not_ready:
                info(f"WARNING: {name} cefnetd not ready\n")
        if not_ready and self._readiness_policy == "raise":
            hosts = ", ".join(not_ready)
            raise RuntimeError(
                f"cefnetd not ready on {hosts}; aborting before FIB programming"
            )
        return not_ready

    def stop_all(self):
        """Stop cefnetd on every host, then csmgrd on started cache nodes.

        Each stop is attempted independently; failures are logged and
        returned as (stage, exception) pairs so teardown can aggregate them.
        BaseException is caught so SystemExit/KeyboardInterrupt during one
        stop cannot abort the remaining stops.
        """
        failures: list[tuple[str, BaseException]] = []
        for name in self.node_names:
            try:
                stop_cefnetd(self._net, _host_idx(name), runner=self._runner)
            except BaseException as exc:
                failures.append((f"stop_cefnetd {name}", exc))
        for name in sorted(self.started_csmgrd, key=_host_idx):
            try:
                stop_csmgrd(self._net, _host_idx(name), runner=self._runner)
            except BaseException as exc:
                failures.append((f"stop_csmgrd {name}", exc))
        # 変数名が exc でないのは意図的: `except ... as exc` が束縛した名前は
        # block 終了時に削除され、mypy は block 外での同名再代入を misc error
        # として拒否する。
        for stage, failure_exc in failures:
            info(f"[daemon-fleet] warning: {stage} failed: {failure_exc}\n")
        return failures
