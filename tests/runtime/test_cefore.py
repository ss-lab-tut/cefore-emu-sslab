"""Unit tests for cefore runtime command construction."""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import src.runtime.cefore as cefore_mod
from src.runtime.cefore import (
    run_ccninfo,
    run_cefgetfile,
    run_cefpubfile,
    run_cefputfile,
    run_cefstatus,
    run_cefstatus_all,
    run_csmgrstatus,
    start_cefsubfile,
    status_output,
)
from src.runtime.command_runner import (
    CommandResult,
    FakeCommandRunner,
    MininetCommandRunner,
    NetnsHost,
)


def _argv_str(argv):
    return " ".join(str(a) for a in argv)


# ---------------------------------------------------------------------------
# run_cefputfile — now argv + CommandRunner based
# ---------------------------------------------------------------------------


class TestRunCefputfile:
    def test_log_path_owns_redirect_not_argv(self):
        fake = FakeCommandRunner()
        run_cefputfile(fake, 2, "ccnx:/test/sample", log_name="/tmp/put.log")
        rec = fake.runs[0]
        assert rec["node"] == "h2"
        assert rec["log_path"] == "/tmp/put.log"
        # Redirection is owned by the seam, never present in argv.
        assert "2>&1" not in _argv_str(rec["argv"])
        assert ">" not in _argv_str(rec["argv"])

    def test_builds_expected_argv(self):
        fake = FakeCommandRunner()
        run_cefputfile(
            fake, 2, "ccnx:/test/sample", "/data/in.bin", log_name="/tmp/put.log"
        )
        argv = fake.runs[0]["argv"]
        assert argv[:4] == ["cefputfile", "ccnx:/test/sample", "-f", "/data/in.bin"]
        assert argv[-2:] == ["-d", "./h2"]

    def test_log_name_is_required(self):
        fake = FakeCommandRunner()
        # 2026-07-03 artifact-layout contract: callers must provide canonical
        # content_log_name paths; cefore no longer invents legacy fallbacks.
        with pytest.raises(TypeError):
            run_cefputfile(fake, 2, "ccnx:/test/sample")

    def test_returns_returncode(self):
        fake = FakeCommandRunner()
        fake.script_run(returncode=-15, cancelled=True)
        assert (
            run_cefputfile(fake, 2, "ccnx:/test/sample", log_name="/tmp/put.log") == -15
        )

    def test_passes_timeout_and_cancel_event(self):
        fake = FakeCommandRunner()
        sentinel = object()
        run_cefputfile(
            fake,
            2,
            "ccnx:/test/sample",
            log_name="/tmp/put.log",
            timeout=7,
            cancel_event=sentinel,
        )
        assert fake.runs[0]["timeout"] == 7
        assert fake.runs[0]["cancel_event"] is sentinel


# ---------------------------------------------------------------------------
# run_cefgetfile
# ---------------------------------------------------------------------------


class TestRunCefgetfile:
    def test_builds_expected_argv_and_log(self):
        fake = FakeCommandRunner()
        run_cefgetfile(
            fake, 0, "ccnx:/test/sample", "/tmp/recv", log_name="/tmp/get.log"
        )
        rec = fake.runs[0]
        assert rec["node"] == "h0"
        assert rec["argv"][:4] == ["cefgetfile", "ccnx:/test/sample", "-f", "/tmp/recv"]
        assert rec["log_path"] == "/tmp/get.log"
        assert "2>&1" not in _argv_str(rec["argv"])

    def test_log_name_is_required(self):
        fake = FakeCommandRunner()
        with pytest.raises(TypeError):
            run_cefgetfile(fake, 0, "ccnx:/test/sample", "/tmp/recv")

    def test_timeout_returncode(self):
        fake = FakeCommandRunner()
        fake.script_run(returncode=-15, timed_out=True)
        assert (
            run_cefgetfile(
                fake,
                0,
                "ccnx:/test/sample",
                "/tmp/recv",
                log_name="/tmp/get.log",
                timeout=0,
            )
            == -15
        )
        assert fake.runs[0]["timeout"] == 0


# ---------------------------------------------------------------------------
# run_ccninfo
# ---------------------------------------------------------------------------


class TestRunCcninfo:
    def test_builds_expected_argv_and_log(self):
        fake = FakeCommandRunner()
        run_ccninfo(
            fake, 0, "ccnx:/test/sample", log_name="/tmp/ccninfo.log"
        )
        rec = fake.runs[0]
        assert rec["node"] == "h0"
        assert rec["argv"] == ["ccninfo", "ccnx:/test/sample", "-d", "./h0"]
        assert rec["log_path"] == "/tmp/ccninfo.log"
        assert "2>&1" not in _argv_str(rec["argv"])

    def test_forwards_all_option_kwargs_into_argv(self):
        # port_num removed from run_ccninfo (Cefore 0.12.0 parse-order bug
        # makes -p ineffective); kept in build_ccninfo_argv only.
        fake = FakeCommandRunner()
        run_ccninfo(
            fake,
            0,
            "ccnx:/test/sample",
            log_name="/tmp/ccninfo.log",
            cache_info=True,
            owner_only=True,
            hop_count=5,
            skip_hop=1,
            valid_algo="crc32c",
        )
        argv = fake.runs[0]["argv"]
        assert argv[:5] == ["ccninfo", "ccnx:/test/sample", "-c", "-o", "-r"]
        assert argv[argv.index("-r") + 1] == "5"
        assert argv[argv.index("-s") + 1] == "1"
        assert argv[argv.index("-v") + 1] == "crc32c"
        assert "-p" not in argv
        assert argv[-2:] == ["-d", "./h0"]

    def test_log_name_is_required(self):
        fake = FakeCommandRunner()
        with pytest.raises(TypeError):
            run_ccninfo(fake, 0, "ccnx:/test/sample")

    def test_default_timeout_is_ccninfo_guard_timeout(self):
        fake = FakeCommandRunner()
        run_ccninfo(fake, 0, "ccnx:/test/sample", log_name="/tmp/ccninfo.log")
        # No explicit timeout kwarg: the module's CCNINFO_GUARD_TIMEOUT
        # constant must be what actually reaches the runner, not None —
        # ccninfo self-terminates but a hung binary must still be bounded.
        assert fake.runs[0]["timeout"] == cefore_mod.CCNINFO_GUARD_TIMEOUT

    def test_passes_timeout_and_cancel_event(self):
        fake = FakeCommandRunner()
        sentinel = object()
        run_ccninfo(
            fake,
            0,
            "ccnx:/test/sample",
            log_name="/tmp/ccninfo.log",
            timeout=7,
            cancel_event=sentinel,
        )
        assert fake.runs[0]["timeout"] == 7
        assert fake.runs[0]["cancel_event"] is sentinel

    def test_cefore_env_dir_prepends_env_prefix_to_argv(self):
        fake = FakeCommandRunner()
        run_ccninfo(
            fake, 0, "ccnx:/test/sample",
            log_name="/tmp/ccninfo.log",
            cefore_env_dir="/abs/path/h0/.cefore_env",
        )
        argv = fake.runs[0]["argv"]
        assert argv[0] == "env"
        assert argv[1] == "CEFORE_DIR=/abs/path/h0/.cefore_env"
        assert argv[2] == "ccninfo"

    def test_cefore_env_dir_none_has_no_env_prefix(self):
        fake = FakeCommandRunner()
        run_ccninfo(
            fake, 0, "ccnx:/test/sample",
            log_name="/tmp/ccninfo.log",
            cefore_env_dir=None,
        )
        argv = fake.runs[0]["argv"]
        assert argv[0] == "ccninfo"

    def test_returns_full_command_result_not_just_returncode(self):
        # Unlike run_cefputfile/run_cefgetfile (legacy contract: bare exit
        # code), ccninfo verdict interpretation needs timed_out/cancelled —
        # a timeout and a "no cache found" reply are both exit-code-ish but
        # mean very different things, so the caller needs the full result.
        # Scripting timed_out=True (a non-default value distinct from a
        # plain-success result) is the discriminating case: a caller that
        # reconstructed a partial CommandResult from just the returncode
        # would silently drop this flag and this assertion would catch it.
        #
        # Note: run_ccninfo always passes log_path=log_name, so on the real
        # MininetCommandRunner stdout is redirected to that log file and
        # CommandResult.stdout comes back empty (see MininetCommandRunner
        # .wait()/._spawn()) — the reply text lives in the log file, not in
        # this field. FakeCommandRunner clones scripted stdout regardless of
        # log_path, so the stdout assertion below is Fake-only fiction kept
        # for documentation; it does not hold against the real runner.
        fake = FakeCommandRunner()
        fake.script_run(
            returncode=-15,
            stdout="cache info\n",
            timed_out=True,
            cancelled=False,
        )
        result = run_ccninfo(
            fake, 0, "ccnx:/test/sample", log_name="/tmp/ccninfo.log"
        )
        assert isinstance(result, CommandResult)
        assert result.returncode == -15
        assert result.stdout == "cache info\n"
        assert result.timed_out is True
        assert result.cancelled is False


# ---------------------------------------------------------------------------
# start_cefsubfile — non-blocking, returns a CommandHandle
# ---------------------------------------------------------------------------


class TestStartCefsubfile:
    def test_starts_and_records_handle(self):
        fake = FakeCommandRunner()
        handle = start_cefsubfile(
            fake,
            0,
            "ccnx:/test/stream",
            output_path="/tmp/recvdir",
            log_name="/tmp/sub.log",
        )
        assert handle is fake.starts[0]
        assert handle.node == "h0"
        assert handle.log_path == "/tmp/sub.log"
        assert "2>&1" not in _argv_str(handle.argv)

    def test_log_name_is_required(self):
        fake = FakeCommandRunner()
        with pytest.raises(TypeError):
            start_cefsubfile(fake, 0, "ccnx:/test/stream")


# ---------------------------------------------------------------------------
# run_cefpubfile — non-blocking, returns a CommandHandle
# ---------------------------------------------------------------------------


class TestRunCefpubfile:
    def test_starts_and_records_handle(self):
        fake = FakeCommandRunner()
        handle = run_cefpubfile(
            fake, 2, "ccnx:/test/stream", "/tmp/pub.bin", log_name="/tmp/pub.log"
        )
        assert handle is fake.starts[0]
        assert handle.node == "h2"
        assert handle.argv[:4] == [
            "cefpubfile",
            "ccnx:/test/stream",
            "-f",
            "/tmp/pub.bin",
        ]
        assert handle.log_path == "/tmp/pub.log"

    def test_log_name_is_required(self):
        fake = FakeCommandRunner()
        with pytest.raises(TypeError):
            run_cefpubfile(fake, 2, "ccnx:/test/stream", "/tmp/pub.bin")


# ---------------------------------------------------------------------------
# run_csmgrstatus — now argv + CommandRunner based
# ---------------------------------------------------------------------------


class TestRunCsmgrstatus:
    def test_default_runs_argv_and_emits_output(self):
        fake = FakeCommandRunner()
        fake.script_run(stdout="status output")
        with (
            patch.object(cefore_mod, "MininetCommandRunner", return_value=fake),
            patch.object(cefore_mod, "info") as mock_info,
        ):
            out = run_csmgrstatus(MagicMock(), 1, uri="ccnx:/", host="127.0.0.1")
        assert out.stdout == "status output"
        rec = fake.runs[0]
        assert rec["node"] == "h1"
        assert rec["argv"] == ["csmgrstatus", "ccnx:/", "-h", "127.0.0.1"]
        assert ">" not in _argv_str(rec["argv"])
        mock_info.assert_any_call("status output")

    def test_quiet_suppresses_print_and_info(self, capsys):
        fake = FakeCommandRunner()
        fake.script_run(stdout="status output")
        with (
            patch.object(cefore_mod, "MininetCommandRunner", return_value=fake),
            patch.object(cefore_mod, "info") as mock_info,
        ):
            out = run_csmgrstatus(
                MagicMock(), 1, uri="ccnx:/", host="127.0.0.1", quiet=True
            )
        assert out.stdout == "status output"
        mock_info.assert_not_called()
        assert "command:" not in capsys.readouterr().out

    def test_log_name_redirects_stdout_only(self):
        fake = FakeCommandRunner()
        with patch.object(cefore_mod, "MininetCommandRunner", return_value=fake):
            run_csmgrstatus(
                MagicMock(), 1, host="127.0.0.1", log_name="/tmp/c.log", quiet=True
            )
        rec = fake.runs[0]
        assert rec["log_path"] == "/tmp/c.log"
        # stdout-only-to-log: stderr kept separate so the log stays stdout-only.
        assert rec["capture_stderr"] is True

    def test_timeout_forwarded(self):
        fake = FakeCommandRunner()
        with patch.object(cefore_mod, "MininetCommandRunner", return_value=fake):
            run_csmgrstatus(MagicMock(), 1, host="127.0.0.1", quiet=True, timeout=10)
        assert fake.runs[0]["timeout"] == 10

    def test_port_num_builds_two_token_argv(self):
        fake = FakeCommandRunner()
        with patch.object(cefore_mod, "MininetCommandRunner", return_value=fake):
            run_csmgrstatus(MagicMock(), 1, port_num=9799, host="127.0.0.1", quiet=True)
        argv = fake.runs[0]["argv"]
        assert argv == ["csmgrstatus", "-p", "9799", "-h", "127.0.0.1"]

    def test_timeout_returns_command_result_with_timed_out_flag(self):
        fake = FakeCommandRunner()
        fake.script_run(timed_out=True)
        with patch.object(cefore_mod, "MininetCommandRunner", return_value=fake):
            out = run_csmgrstatus(MagicMock(), 1, host="127.0.0.1", quiet=True)
        assert out.timed_out is True
        assert status_output(out) == "error: command timeout"


# ---------------------------------------------------------------------------
# run_cefstatus — 2026-07-12: quiet/timeout/timed_out->"error: command
# timeout" shape aligned with run_csmgrstatus (run_csmgrstatus itself has
# no runner= parameter; that injection seam is run_cefstatus-only).
# ---------------------------------------------------------------------------


class TestRunCefstatus:
    def test_default_runs_argv_and_emits_output(self):
        fake = FakeCommandRunner()
        fake.script_run(stdout="fib output")
        with (
            patch.object(cefore_mod, "MininetCommandRunner", return_value=fake),
            patch.object(cefore_mod, "info") as mock_info,
        ):
            out = run_cefstatus(MagicMock(), 1)
        assert out.stdout == "fib output"
        rec = fake.runs[0]
        assert rec["node"] == "h1"
        assert rec["argv"] == ["cefstatus", "-d", "./h1"]
        mock_info.assert_any_call("h1 command: ['cefstatus', '-d', './h1']\n")
        mock_info.assert_any_call("fib output")

    def test_quiet_suppresses_print_and_info(self, capsys):
        fake = FakeCommandRunner()
        fake.script_run(stdout="fib output")
        with (
            patch.object(cefore_mod, "MininetCommandRunner", return_value=fake),
            patch.object(cefore_mod, "info") as mock_info,
        ):
            out = run_cefstatus(MagicMock(), 1, quiet=True)
        assert out.stdout == "fib output"
        mock_info.assert_not_called()
        assert "command:" not in capsys.readouterr().out

    def test_timeout_forwarded(self):
        fake = FakeCommandRunner()
        with patch.object(cefore_mod, "MininetCommandRunner", return_value=fake):
            run_cefstatus(MagicMock(), 1, quiet=True, timeout=10)
        assert fake.runs[0]["timeout"] == 10

    def test_timeout_returns_command_result_with_timed_out_flag(self):
        fake = FakeCommandRunner()
        fake.script_run(timed_out=True)
        with patch.object(cefore_mod, "MininetCommandRunner", return_value=fake):
            out = run_cefstatus(MagicMock(), 1, quiet=True)
        assert out.timed_out is True
        assert status_output(out) == "error: command timeout"

    def test_runner_injection_skips_mininet_command_runner_construction(self):
        fake = FakeCommandRunner()
        fake.script_run(stdout="fib output")
        with patch.object(cefore_mod, "MininetCommandRunner") as mock_ctor:
            out = run_cefstatus(MagicMock(), 1, quiet=True, runner=fake)
        mock_ctor.assert_not_called()
        assert out.stdout == "fib output"
        assert fake.runs[0]["node"] == "h1"
        assert fake.runs[0]["argv"] == ["cefstatus", "-d", "./h1"]


class TestRunCefstatusAll:
    def test_logs_every_host_report_in_host_order_even_when_answers_arrive_out_of_order(self):
        """Hosts are asked at once; the log must still read h0, h1, h2."""
        h0_may_answer = threading.Event()
        fake = FakeCommandRunner()

        def answer(node, argv):
            if node == "h0":
                # h0 answers only after h2 did, so a log written in answer
                # order would start with h2.
                assert h0_may_answer.wait(timeout=5)
            if node == "h2":
                h0_may_answer.set()
            return CommandResult(returncode=0, stdout=f"{node} fib")

        fake.on_run = answer
        with patch.object(cefore_mod, "info") as mock_info:
            run_cefstatus_all(MagicMock(), 3, runner=fake)
        assert [c.args[0] for c in mock_info.call_args_list] == [
            "\nFIB status per host:\n",
            "h0 command: ['cefstatus', '-d', './h0']\n",
            "h0 fib",
            "h1 command: ['cefstatus', '-d', './h1']\n",
            "h1 fib",
            "h2 command: ['cefstatus', '-d', './h2']\n",
            "h2 fib",
        ]

    def test_a_timed_out_host_logs_the_timeout_sentinel(self):
        fake = FakeCommandRunner()
        fake.script_run(timed_out=True)
        with patch.object(cefore_mod, "info") as mock_info:
            run_cefstatus_all(MagicMock(), 1, runner=fake)
        assert mock_info.call_args_list[-1].args[0] == "error: command timeout"


def test_start_cefnetd_removes_stale_socket_and_cefnetd_log_before_start():
    fake = FakeCommandRunner()
    calls = []

    def cleanup_socket(node_dir, idx):
        calls.append(("socket", node_dir, idx))

    def cleanup_log(node_dir, idx):
        calls.append(("cefnetd_log", node_dir, idx))

    with (
        patch.object(cefore_mod, "cleanup_cefnetd_socket", side_effect=cleanup_socket),
        patch.object(cefore_mod, "cleanup_stale_cefnetd_log", side_effect=cleanup_log),
        patch.object(cefore_mod.time, "sleep"),
    ):
        cefore_mod.start_cefnetd(MagicMock(), 2, runner=fake)

    assert ("socket", "h2", 2) in calls
    assert ("cefnetd_log", "h2", 2) in calls
    assert fake.runs[0]["node"] == "h2"


def test_start_csmgrd_removes_only_stale_csmgrd_log_before_start():
    fake = FakeCommandRunner()

    with (
        patch.object(cefore_mod, "cleanup_stale_csmgrd_log") as cleanup_csmgrd_log,
        patch.object(cefore_mod, "cleanup_stale_cefnetd_log") as cleanup_cefnetd_log,
        patch.object(cefore_mod, "wait_for_csmgrd"),
    ):
        cefore_mod.start_csmgrd(MagicMock(), 1, runner=fake)

    cleanup_csmgrd_log.assert_called_once_with("h1", 1)
    cleanup_cefnetd_log.assert_not_called()
    assert fake.runs[0]["node"] == "h1"


# ---------------------------------------------------------------------------
# Daemon control — runner DI (N: DaemonFleet)
# ---------------------------------------------------------------------------


class TestDaemonRunnerInjection:
    def test_start_csmgrd_runs_through_injected_runner(self):
        fake = FakeCommandRunner()
        cefore_mod.start_csmgrd(None, 1, runner=fake)
        # Launch only: DaemonFleet waits for every csmgrd together.
        assert [(r["node"], r["argv"][0]) for r in fake.runs] == [
            ("h1", "csmgrdstart")
        ]

    def test_start_cefnetd_runs_through_injected_runner(self):
        fake = FakeCommandRunner()
        with patch.object(cefore_mod.time, "sleep"):
            cefore_mod.start_cefnetd(None, 2, runner=fake)
        assert fake.runs[0]["node"] == "h2"
        assert fake.runs[0]["argv"][0] == "cefnetdstart"

    def test_stop_daemons_run_through_injected_runner(self):
        fake = FakeCommandRunner()
        cefore_mod.stop_cefnetd(None, 0, runner=fake)
        cefore_mod.stop_csmgrd(None, 0, runner=fake)
        assert fake.runs[0]["argv"][0] == "cefnetdstop"
        assert fake.runs[1]["argv"][0] == "csmgrdstop"

    def test_wait_for_cefnetd_polls_through_injected_runner(self):
        fake = FakeCommandRunner()
        fake.script_run(stdout="CCNx Version     : 1\n")
        assert cefore_mod.wait_for_cefnetd(None, 3, runner=fake) is True
        assert fake.runs[0]["node"] == "h3"
        # cefctrl itself, not the cefstatus sh wrapper: killing the wrapper
        # at the probe's deadline left cefctrl holding the output pipe.
        assert fake.runs[0]["argv"] == ["cefctrl", "status", "-d", "./h3"]

    def test_wait_for_cefnetd_needs_the_status_report_not_just_exit_0(self):
        # cefctrl exits 0 once connected even when cefnetd never answers; only
        # the report proves cefnetd's event loop is serving clients.
        fake = FakeCommandRunner()
        fake.script_run(returncode=0, stdout="")
        fake.script_run(returncode=0, stdout="CCNx Version     : 1\n")
        assert cefore_mod.wait_for_cefnetd(None, 3, runner=fake) is True
        assert len(fake.runs) == 2

    def test_wait_for_cefnetd_gives_up_at_timeout(self):
        fake = FakeCommandRunner()
        fake.on_run = lambda node, argv: CommandResult(returncode=1)
        assert (
            cefore_mod.wait_for_cefnetd(None, 3, timeout=0.1, runner=fake)
            is False
        )

    def test_wait_for_cefnetd_lets_a_connected_probe_outlast_the_timeout(self):
        # The timeout limits connecting; a probe cefnetd accepted waits for
        # the answer up to the answer cap, as the old unbounded cefstatus did.
        fake = FakeCommandRunner()
        fake.script_run(stdout="CCNx Version     : 1\n")
        assert cefore_mod.wait_for_cefnetd(None, 3, timeout=10, runner=fake) is True
        assert fake.runs[0]["timeout"] == cefore_mod.CEFNETD_ANSWER_CAP

    def test_wait_for_cefnetd_judges_the_report_not_the_exit_code(self):
        # A report that arrives just as the probe is killed exits -15.
        fake = FakeCommandRunner()
        fake.script_run(returncode=-15, stdout="CCNx Version     : 1\n")
        assert cefore_mod.wait_for_cefnetd(None, 3, runner=fake) is True

    def test_wait_for_cefnetd_backs_off_between_failed_probes(self):
        # Every probe spawns a process; a host that stays down must not be
        # probed at the initial rate for the whole timeout.
        fake = FakeCommandRunner()
        fake.on_run = lambda node, argv: CommandResult(returncode=1)
        pauses = []
        with patch.object(cefore_mod.time, "sleep", side_effect=pauses.append):
            cefore_mod.wait_for_cefnetd(None, 3, timeout=0.05, runner=fake)
        assert pauses[0] < max(pauses)

    def test_wait_for_csmgrd_polls_through_injected_runner(self):
        fake = FakeCommandRunner()
        assert cefore_mod.wait_for_csmgrd(None, 3, runner=fake) is True
        assert fake.runs[0]["argv"] == ["csmgrstatus"]


class _NetnsNet:
    """Backend stub: every host runs commands behind ``exec_prefix``."""

    def __init__(self, exec_prefix):
        self._prefix = tuple(exec_prefix)

    def get(self, name):
        return NetnsHost(name, self._prefix)


def _probe_script(tmp_path, body):
    """A stand-in for the status probe: a sh script that runs ``body``."""
    script = tmp_path / "probe.sh"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    return str(script)


class TestWaitForCefnetdRealProcesses:
    """wait_for_cefnetd through the real runner, with sh stand-ins for cefctrl.

    The stand-ins fork children the way /usr/local/bin/cefstatus (a dash
    script around ``cefctrl status``) does, so the probe bound has to reach
    the whole process group, not just the process it started.
    """

    def test_probe_with_a_hung_child_returns_at_the_answer_cap(self, tmp_path):
        net = _NetnsNet([_probe_script(tmp_path, "sleep 30; :")])
        runner = MininetCommandRunner(net)
        started = time.monotonic()
        assert (
            cefore_mod.wait_for_cefnetd(
                net, 3, timeout=0.2, runner=runner, answer_cap=0.5
            )
            is False
        )
        assert time.monotonic() - started < 3

    def test_report_that_arrived_before_the_deadline_counts(self, tmp_path):
        # The report is on the pipe, but the process lingers past the bound
        # and is killed: the answer still proves cefnetd is serving.
        body = 'echo "CCNx Version     : 1"; sleep 30; :'
        net = _NetnsNet([_probe_script(tmp_path, body)])
        runner = MininetCommandRunner(net)
        started = time.monotonic()
        assert (
            cefore_mod.wait_for_cefnetd(
                net, 3, timeout=0.5, runner=runner, answer_cap=0.5
            )
            is True
        )
        assert time.monotonic() - started < 3
