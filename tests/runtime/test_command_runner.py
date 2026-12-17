"""Contract tests for the CommandRunner seam.

The MininetCommandRunner tests use the root sentinel with real, deterministic
shell utilities (echo / sleep / printf) so the real adapter's wait, deadline,
cancellation, and redirect behaviour is exercised without Mininet or sudo.
"""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from src.runtime.command_runner import (
    ROOT_SENTINEL,
    FakeCommandRunner,
    MininetCommandRunner,
    map_bounded,
    run_interactive,
)


# ---------------------------------------------------------------------------
# map_bounded
# ---------------------------------------------------------------------------


def test_map_bounded_keeps_item_order_and_never_exceeds_its_bound():
    lock = threading.Lock()
    running = 0
    peak = 0

    def work(item):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02)
        with lock:
            running -= 1
        return item * 10

    assert map_bounded(work, list(range(8)), max_workers=3) == [
        0, 10, 20, 30, 40, 50, 60, 70,
    ]
    assert peak == 3


def test_map_bounded_of_nothing_is_empty():
    assert map_bounded(lambda item: item, []) == []


def test_map_bounded_ctrl_c_does_not_wait_for_running_items():
    # A real SIGINT, as a terminal sends it: the main thread is blocked
    # waiting on a result, and only a signal wakes it there.
    release = threading.Event()
    threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGINT)).start()

    def work(item):
        release.wait(5)
        return item

    start = time.monotonic()
    try:
        map_bounded(work, [0, 1], max_workers=2)
    except KeyboardInterrupt:
        elapsed = time.monotonic() - start
    else:
        raise AssertionError("KeyboardInterrupt did not propagate")
    finally:
        release.set()
    assert elapsed < 2


# ---------------------------------------------------------------------------
# FakeCommandRunner
# ---------------------------------------------------------------------------


class TestFakeCommandRunner:
    def test_run_records_call_and_returns_default_success(self):
        fake = FakeCommandRunner()
        result = fake.run("h2", ["cefputfile", "ccnx:/x"], log_path="/tmp/a.log")
        assert result.returncode == 0
        assert result.log_path == "/tmp/a.log"
        assert fake.runs[0]["node"] == "h2"
        assert fake.runs[0]["argv"] == ["cefputfile", "ccnx:/x"]
        assert fake.runs[0]["log_path"] == "/tmp/a.log"

    def test_run_consumes_scripted_results_in_order(self):
        fake = FakeCommandRunner()
        fake.script_run(returncode=3)
        fake.script_run(returncode=0)
        assert fake.run("h0", ["a"]).returncode == 3
        assert fake.run("h0", ["b"]).returncode == 0
        # Exhausted script falls back to default success.
        assert fake.run("h0", ["c"]).returncode == 0

    def test_wait_uses_scripted_flags(self):
        fake = FakeCommandRunner()
        fake.script_wait(returncode=-15, timed_out=True)
        handle = fake.start("h1", ["cefsubfile", "ccnx:/s"], log_path="/tmp/s.log")
        result = fake.wait(handle)
        assert result.returncode == -15
        assert result.timed_out is True
        assert result.log_path == "/tmp/s.log"

    def test_on_start_hook_can_create_artifacts(self, tmp_path):
        fake = FakeCommandRunner()

        def make_artifact(handle):
            # output dir is the argument after -f in the argv
            out_dir = tmp_path
            (out_dir / "RNP0xabc.out").write_bytes(b"data")

        fake.on_start = make_artifact
        fake.start("h1", ["cefsubfile", "ccnx:/s", "-f", str(tmp_path)])
        assert (tmp_path / "RNP0xabc.out").read_bytes() == b"data"

    def test_terminate_and_kill_mark_handle(self):
        fake = FakeCommandRunner()
        handle = fake.start("h1", ["sleep", "5"])
        fake.terminate(handle)
        fake.kill(handle)
        assert handle.terminated is True
        assert handle.killed is True


# ---------------------------------------------------------------------------
# MininetCommandRunner via root sentinel (real subprocesses)
# ---------------------------------------------------------------------------


class TestMininetCommandRunnerRoot:
    def test_run_capture_returns_stdout(self):
        runner = MininetCommandRunner(net=None)
        result = runner.run(ROOT_SENTINEL, ["echo", "hello"])
        assert result.returncode == 0
        assert result.stdout.strip() == "hello"
        assert result.timed_out is False

    def test_run_redirects_to_log_file(self, tmp_path):
        log = tmp_path / "out.log"
        runner = MininetCommandRunner(net=None)
        result = runner.run(ROOT_SENTINEL, ["printf", "hi"], log_path=str(log))
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.log_path == str(log)
        assert log.read_text() == "hi"

    def test_run_combines_stderr_into_log(self, tmp_path):
        log = tmp_path / "err.log"
        runner = MininetCommandRunner(net=None)
        # Write to stderr via sh; combined redirect must capture it.
        result = runner.run(
            ROOT_SENTINEL,
            ["sh", "-c", "echo oops 1>&2"],
            log_path=str(log),
        )
        assert result.returncode == 0
        assert "oops" in log.read_text()

    def test_run_timeout_sets_timed_out_and_terminates(self, tmp_path):
        log = tmp_path / "slow.log"
        runner = MininetCommandRunner(net=None)
        start = time.monotonic()
        result = runner.run(
            ROOT_SENTINEL, ["sleep", "10"], log_path=str(log), timeout=0.2
        )
        assert time.monotonic() - start < 5
        assert result.timed_out is True
        assert result.cancelled is False
        assert result.returncode != 0

    def test_captured_run_honours_cancel_and_keeps_output(self):
        runner = MininetCommandRunner(net=None)
        cancel = threading.Event()
        threading.Timer(0.2, cancel.set).start()
        start = time.monotonic()
        result = runner.run(
            ROOT_SENTINEL, ["sh", "-c", "echo early; exec sleep 10"],
            cancel_event=cancel,
        )
        assert time.monotonic() - start < 3
        assert result.cancelled is True
        assert result.stdout == "early\n"

    def test_captured_run_with_cancel_event_returns_stdout(self):
        runner = MininetCommandRunner(net=None)
        result = runner.run(ROOT_SENTINEL, ["echo", "hi"], cancel_event=threading.Event())
        assert result.returncode == 0
        assert result.stdout == "hi\n"
        assert result.cancelled is False

    def test_start_wait_cancel_sets_cancelled(self, tmp_path):
        log = tmp_path / "cancel.log"
        runner = MininetCommandRunner(net=None)
        cancel = threading.Event()
        handle = runner.start(ROOT_SENTINEL, ["sleep", "10"], log_path=str(log))
        cancel.set()
        result = runner.wait(handle, cancel_event=cancel)
        assert result.cancelled is True
        assert result.timed_out is False

    def test_start_wait_completes_before_deadline(self, tmp_path):
        log = tmp_path / "fast.log"
        runner = MininetCommandRunner(net=None)
        handle = runner.start(ROOT_SENTINEL, ["true"], log_path=str(log))
        result = runner.wait(handle, deadline=time.monotonic() + 5)
        assert result.returncode == 0
        assert result.timed_out is False
        assert result.cancelled is False

    def test_poll_returns_none_then_code(self, tmp_path):
        log = tmp_path / "poll.log"
        runner = MininetCommandRunner(net=None)
        handle = runner.start(ROOT_SENTINEL, ["sleep", "0.3"], log_path=str(log))
        assert runner.poll(handle) is None
        runner.wait(handle, deadline=time.monotonic() + 5)
        assert runner.poll(handle) == 0


class TestMininetCommandRunnerSeparateStderr:
    def test_capture_stderr_splits_streams(self):
        runner = MininetCommandRunner(net=None)
        result = runner.run(
            ROOT_SENTINEL,
            ["sh", "-c", "echo out; echo err 1>&2"],
            capture_stderr=True,
        )
        assert result.returncode == 0
        assert result.stdout.strip() == "out"
        assert result.stderr.strip() == "err"

    def test_capture_stderr_keeps_log_stdout_only(self, tmp_path):
        log = tmp_path / "split.log"
        runner = MininetCommandRunner(net=None)
        result = runner.run(
            ROOT_SENTINEL,
            ["sh", "-c", "echo out; echo err 1>&2"],
            log_path=str(log),
            capture_stderr=True,
        )
        # Log holds stdout only; stderr is returned separately, not merged.
        assert log.read_text().strip() == "out"
        assert result.stdout == ""
        assert result.stderr.strip() == "err"

    def test_capture_stderr_propagates_returncode(self):
        runner = MininetCommandRunner(net=None)
        result = runner.run(
            ROOT_SENTINEL, ["sh", "-c", "exit 3"], capture_stderr=True
        )
        assert result.returncode == 3

    def test_capture_stderr_honours_timeout(self):
        runner = MininetCommandRunner(net=None)
        start = time.monotonic()
        result = runner.run(
            ROOT_SENTINEL, ["sleep", "10"], capture_stderr=True, timeout=0.2
        )
        assert time.monotonic() - start < 5
        assert result.timed_out is True


# ---------------------------------------------------------------------------
# run_interactive (the end-of-run shell)
# ---------------------------------------------------------------------------

_REPO = Path(__file__).resolve().parents[2]

# A shell that, like ceforeemu-shell, handles Ctrl-C and keeps running.
_SHELL_SURVIVING_CTRL_C = (
    "trap 'echo shell-got-int; got=1' INT; echo ready; "
    "while [ -z \"$got\" ]; do sleep 0.05; done; echo shell-done"
)

_DRIVER = f"""
import signal, sys
sys.path.insert(0, {str(_REPO)!r})
from src.runtime.command_runner import run_interactive
before = signal.getsignal(signal.SIGINT)
rc = run_interactive(["sh", "-c", {_SHELL_SURVIVING_CTRL_C!r}])
print("returned", rc, flush=True)
print("handler restored", signal.getsignal(signal.SIGINT) is before, flush=True)
"""


def test_run_interactive_leaves_ctrl_c_to_the_shell(tmp_path):
    """2026-12-08 review fix: Ctrl-C reaches every process in the terminal's
    foreground group, Python included. Python raised KeyboardInterrupt,
    killed the shell and tore the experiment down while the shell still
    owned the terminal. Now Python waits for the shell to exit on its own."""
    driver = subprocess.Popen(
        [sys.executable, "-c", _DRIVER],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,  # its own group stands in for the terminal's
    )
    assert driver.stdout.readline() == "ready\n"
    os.killpg(driver.pid, signal.SIGINT)
    out, err = driver.communicate(timeout=10)
    assert (driver.returncode, err) == (0, "")
    assert out.splitlines() == [
        "shell-got-int",
        "shell-done",
        "returned 0",
        "handler restored True",
    ]


def test_run_interactive_does_not_pass_an_ignored_sigint_to_the_shell(capfd):
    """An ignored SIGINT survives exec, and a non-interactive sh cannot undo
    it, so Ctrl-C would no longer stop the commands the shell runs."""
    before = signal.getsignal(signal.SIGINT)
    assert run_interactive(["sh", "-c", "grep '^SigIgn:' /proc/self/status"]) == 0
    sig_ign_mask = int(capfd.readouterr().out.split()[1], 16)
    assert sig_ign_mask & (1 << (signal.SIGINT - 1)) == 0
    assert signal.getsignal(signal.SIGINT) is before
