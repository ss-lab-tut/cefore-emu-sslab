"""Behavior tests for the DaemonFleet lifecycle seam."""

import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import src.runtime.cefore as cefore_mod
from src.runtime.command_runner import CommandResult, FakeCommandRunner
from src.runtime.daemon_fleet import DaemonFleet, build_fleet


# What a cefnetd that answered the status request prints (abridged).
STATUS_REPORT = "CCNx Version     : 1\nPort             : 9695\n"


def _ready_fake():
    """FakeCommandRunner whose status probe answers like a running cefnetd."""
    fake = FakeCommandRunner()
    fake.on_run = _not_ready_on()
    return fake


def _fleet(fake, **kwargs):
    defaults = dict(
        node_names=["h0", "h1", "h2"],
        csmgrd_nodes={"h1"},
        runner=fake,
    )
    defaults.update(kwargs)
    return DaemonFleet(None, **defaults)


class TestBuildFleet:
    def test_builds_node_names_and_csmgrd_nodes_from_host_ids(self):
        fleet = build_fleet(None, 4, {1, 3}, Path("."))

        assert fleet.node_names == ["h0", "h1", "h2", "h3"]
        assert fleet.csmgrd_nodes == {"h1", "h3"}
        assert fleet._log_dir is None

    def test_uses_run_dir_as_log_dir_when_not_current_directory(self):
        run_dir = Path("/tmp/cefore-run")
        fleet = build_fleet(None, 2, [], run_dir)

        assert fleet.node_names == ["h0", "h1"]
        assert fleet.csmgrd_nodes == set()
        assert fleet._log_dir == str(run_dir)


class TestStartAll:
    def test_starts_csmgrd_before_cefnetd_through_the_runner(self):
        fake = FakeCommandRunner()
        fleet = _fleet(fake)
        with patch.object(cefore_mod.time, "sleep"):
            fleet.start_all()
        commands = [(run["node"], run["argv"][0]) for run in fake.runs]
        assert commands == [
            ("h1", "csmgrdstart"),
            ("h1", "csmgrstatus"),  # wait_for_csmgrd before any cefnetd starts
            ("h0", "cefnetdstart"),
            ("h1", "cefnetdstart"),
            ("h2", "cefnetdstart"),
        ]
        assert fleet.started_csmgrd == {"h1"}

    def test_each_csmgrd_answers_before_the_next_starts(self):
        # Cefore 0.12 csmgrds rebind shared /tmp worker sockets, so a second
        # csmgrd must not start before the first has answered csmgrstatus.
        fake = FakeCommandRunner()
        fleet = _fleet(fake, csmgrd_nodes={"h2", "h0"})
        fleet.start_all()
        commands = [(run["node"], run["argv"][0]) for run in fake.runs]
        assert commands == [
            ("h0", "csmgrdstart"),
            ("h0", "csmgrstatus"),
            ("h2", "csmgrdstart"),
            ("h2", "csmgrstatus"),
            ("h0", "cefnetdstart"),
            ("h1", "cefnetdstart"),
            ("h2", "cefnetdstart"),
        ]
        assert fleet.started_csmgrd == {"h0", "h2"}


def _not_ready_on(*nodes):
    """on_run hook: the status probe fails on the given nodes, answers elsewhere."""

    def hook(node, argv):
        if argv[:2] != ["cefctrl", "status"]:
            return None
        if node in nodes:
            return CommandResult(returncode=1)
        return CommandResult(returncode=0, stdout=STATUS_REPORT)

    return hook


class _CefnetdSim:
    """Runner whose status probe behaves like cefctrl against a real cefnetd.

    Each host is ``(connect_at, answer_at)`` in seconds after construction
    (None = never). Before ``connect_at`` a probe fails at once, as cefctrl
    does on a missing socket. After it, a probe blocks until the host
    answers, the probe's timeout expires, or the probe is cancelled; a probe
    with no timeout hangs for 30 s, as cefctrl does for up to 600 s on a
    cefnetd that never answers.
    """

    def __init__(self, hosts, *, interrupt=None):
        self._t0 = time.monotonic()
        self._hosts = hosts
        self._interrupt = interrupt
        self.timeouts = []

    def run(self, node, argv, *, timeout=None, cancel_event=None, **_):
        self.timeouts.append(timeout)
        if node == self._interrupt:
            raise KeyboardInterrupt
        connect_at, answer_at = self._hosts[node]
        if connect_at is None or time.monotonic() - self._t0 < connect_at:
            return CommandResult(returncode=1)
        block = 30.0 if timeout is None else timeout
        if answer_at is not None:
            block = min(block, max(0.0, answer_at - (time.monotonic() - self._t0)))
        if (cancel_event or threading.Event()).wait(block):
            return CommandResult(returncode=None, cancelled=True)
        if answer_at is not None and time.monotonic() - self._t0 >= answer_at:
            return CommandResult(returncode=0, stdout=STATUS_REPORT)
        return CommandResult(returncode=None, timed_out=True)


# A host whose cefnetd never binds its socket (crashed, or never launched).
DOWN = (None, None)


@pytest.fixture
def short_connect_window():
    """Count a probe as connected after 20 ms, to fit sub-second timeouts."""
    with patch.object(cefore_mod, "CEFNETD_CONNECT_WINDOW", 0.02):
        yield


class TestWaitReady:
    def test_all_ready_returns_empty_list(self):
        fleet = _fleet(_ready_fake())
        assert fleet.wait_ready() == []

    def test_hosts_are_awaited_concurrently(self):
        # Every host's status probe blocks until all three are in flight: a
        # host-by-host wait would never get past h0 and time out instead.
        barrier = threading.Barrier(3, timeout=5)
        fake = FakeCommandRunner()

        def hook(node, argv):
            barrier.wait()
            return CommandResult(returncode=0, stdout=STATUS_REPORT)

        fake.on_run = hook
        assert _fleet(fake).wait_ready() == []

    def test_host_ready_one_timeout_behind_a_dead_host_is_ready(self):
        # The old host-by-host wait gave h1 its own timeout after h0's ran
        # out, so a cefnetd answering at 1.5 timeouts was ready. The
        # concurrent wait must not be stricter.
        sim = _CefnetdSim({"h0": DOWN, "h1": (0.3, 0.3), "h2": (0.0, 0.0)})
        fleet = _fleet(sim, cefnetd_timeout=0.2)
        assert fleet.wait_ready() == ["h0"]

    def test_slow_staggered_startup_is_ready_while_hosts_keep_answering(self):
        # CPU contention (12 cefnetds on one core answered over 29 s): each
        # binds its socket at once, and they answer one after another, the
        # last well past one timeout.
        sim = _CefnetdSim({"h0": (0.0, 0.15), "h1": (0.0, 0.3), "h2": (0.0, 0.45)})
        fleet = _fleet(sim, cefnetd_timeout=0.2)
        assert fleet.wait_ready() == []

    def test_connected_host_that_answers_after_the_timeout_is_ready(self):
        # h2's cefnetd accepts the probe's connection at once but stalls
        # (CPU starvation) and answers at 5 timeouts. The old wait's
        # cefstatus blocked until that answer, so the host was ready.
        sim = _CefnetdSim({"h0": (0.0, 0.0), "h1": (0.0, 0.0), "h2": (0.0, 0.5)})
        fleet = _fleet(sim, cefnetd_timeout=0.1)
        assert fleet.wait_ready() == []

    def test_host_connecting_while_another_awaits_its_answer_is_ready(
        self, short_connect_window
    ):
        # h1 connects at once and answers at 0.8 s; h2 only binds its socket
        # at 0.7 s, past the first give-up time (3 x 0.2 s). The old wait sat
        # in h1's cefstatus until 0.8 s and then gave h2 its own timeout, so
        # h2 was ready; a probe waiting for an answer must hold the others.
        sim = _CefnetdSim({"h0": DOWN, "h1": (0.0, 0.8), "h2": (0.7, 0.7)})
        fleet = _fleet(sim, cefnetd_timeout=0.2)
        assert fleet.wait_ready() == ["h0"]

    def test_host_that_never_connects_gives_up_after_one_timeout(self):
        # A missing socket fails each probe at once, so the 60 s answer cap
        # never applies. h2's first probes start while all three hosts are
        # still waiting (give-up time 0.9 s); it must not keep that bound
        # once h0 and h1 answer at 0.1 s and pull the give-up time to 0.4 s.
        sim = _CefnetdSim({"h0": (0.1, 0.1), "h1": (0.1, 0.1), "h2": DOWN})
        fleet = _fleet(sim, cefnetd_timeout=0.3)
        started = time.monotonic()
        assert fleet.wait_ready() == ["h2"]
        assert time.monotonic() - started < 0.9

    def test_wedged_cefnetd_is_given_up_at_the_answer_cap(self, short_connect_window):
        # h2's probe blocks like cefctrl on a cefnetd that accepted and never
        # answers. Killed at the cap, h2 is given up then: no re-probe, and
        # that ending is not progress that would hold the others again. The
        # wait used to re-probe until its ceiling, 3 x (0.1 + 0.4) s.
        sim = _CefnetdSim({"h0": (0.0, 0.0), "h1": (0.0, 0.0), "h2": (0.0, None)})
        fleet = _fleet(sim, cefnetd_timeout=0.1)
        started = time.monotonic()
        with patch("src.runtime.daemon_fleet.CEFNETD_ANSWER_CAP", 0.4):
            assert fleet.wait_ready() == ["h2"]
        assert 0.4 <= time.monotonic() - started < 0.6
        assert set(sim.timeouts) == {0.4}

    def test_no_wait_runs_past_the_ceiling(self, short_connect_window):
        # Every cefnetd accepts and closes without answering after 50 ms, so
        # each probe ends connected but before the cap: progress, which on
        # its own would keep all three probing forever (the 0.6 s give-up
        # window outlasts the 0.5 s pause between probes). The ceiling,
        # 3 x (0.2 + 0.4) s, kills them.
        fake = FakeCommandRunner()

        def hook(node, argv):
            time.sleep(0.05)
            return CommandResult(returncode=0, stdout="")

        fake.on_run = hook
        fleet = _fleet(fake, cefnetd_timeout=0.2)
        started = time.monotonic()
        with patch("src.runtime.daemon_fleet.CEFNETD_ANSWER_CAP", 0.4):
            assert fleet.wait_ready() == ["h0", "h1", "h2"]
        assert 1.8 <= time.monotonic() - started < 2.0

    def test_interrupt_stops_every_host_wait_promptly(self):
        # Ctrl-C must not wait out the other hosts' (long) timeouts.
        sim = _CefnetdSim(
            {"h0": (0.0, None), "h1": (0.0, None), "h2": (0.0, None)},
            interrupt="h0",
        )
        fleet = _fleet(sim, cefnetd_timeout=30)
        started = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            fleet.wait_ready()
        assert time.monotonic() - started < 2.0

    def test_warn_policy_reports_not_ready_hosts_and_continues(self):
        fake = FakeCommandRunner()
        fake.on_run = _not_ready_on("h1")
        fleet = _fleet(fake, cefnetd_timeout=0.05)
        with patch.object(cefore_mod.time, "sleep"):
            assert fleet.wait_ready() == ["h1"]

    def test_raise_policy_aborts_with_not_ready_hosts(self):
        fake = FakeCommandRunner()
        fake.on_run = _not_ready_on("h0", "h2")
        fleet = _fleet(fake, cefnetd_timeout=0.05, readiness_policy="raise")
        with patch.object(cefore_mod.time, "sleep"):
            with pytest.raises(RuntimeError) as exc:
                fleet.wait_ready()
        assert "h0, h2" in str(exc.value)
        assert "aborting before FIB programming" in str(exc.value)


class TestStopAll:
    def test_stops_cefnetd_everywhere_then_only_started_csmgrd(self):
        fake = FakeCommandRunner()
        fleet = _fleet(fake)
        with patch.object(cefore_mod.time, "sleep"):
            fleet.start_all()
        fake.runs.clear()
        assert fleet.stop_all() == []
        commands = [(run["node"], run["argv"][0]) for run in fake.runs]
        assert commands == [
            ("h0", "cefnetdstop"),
            ("h1", "cefnetdstop"),
            ("h2", "cefnetdstop"),
            ("h1", "csmgrdstop"),
        ]

    def test_unstarted_csmgrd_is_not_stopped(self):
        fake = FakeCommandRunner()
        fleet = _fleet(fake)  # start_all never called
        fleet.stop_all()
        assert all(run["argv"][0] == "cefnetdstop" for run in fake.runs)

    def test_one_stop_failure_does_not_skip_remaining_stops(self):
        fake = FakeCommandRunner()
        boom = RuntimeError("host vanished")

        def hook(node, argv):
            if argv[0] == "cefnetdstop" and node == "h1":
                raise boom
            return None

        fleet = _fleet(fake)
        with patch.object(cefore_mod.time, "sleep"):
            fleet.start_all()
        fake.runs.clear()
        fake.on_run = hook
        failures = fleet.stop_all()
        assert failures == [("stop_cefnetd h1", boom)]
        commands = [(run["node"], run["argv"][0]) for run in fake.runs]
        assert ("h2", "cefnetdstop") in commands
        assert ("h1", "csmgrdstop") in commands
