"""Tests for the ceforeemu-runner adapter, driven by a fake runner process.

tests/fixtures/fake_ceforeemu_runner.py speaks the runner's JSON-lines
protocol; FAKE_RUNNER_* environment variables pick its behaviour. Each test
spawns a real child process, so the pipes, threads and exit handling under
test are the ones production uses.
"""

import json
import os
import resource
import signal
import time
from argparse import Namespace
from collections import defaultdict
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.core.artifacts import content_log_name, safe_uri_label
from src.core.config.validator import validate_config, validate_merged_args
from src.core.flap_state import FlapState
from src.runtime.command_runner import FakeCommandRunner
from src.runtime import native_runner
from src.runtime.content_ops import ContentOperationRunner
from src.runtime.native_runner import (
    NativeOp,
    NativeRunnerClient,
    build_request,
)
from src.runtime.results_sink import RecordingSink
from tests.core.test_records import CONTENT_KEYS

URI = "ccnx:/native/obj"


def _content_runner(tmp_path, runner_bin, *, fake=None, sink=None, flap_state=None):
    sink = sink or RecordingSink()
    runner = ContentOperationRunner(
        MagicMock(),
        run_dir=str(tmp_path),
        sink=sink,
        flap_state=flap_state or FlapState(),
        phase="event",
        runner=fake or FakeCommandRunner(),
        native_runner=runner_bin,
    )
    return runner, sink


def _journal_entries(path):
    return [line.split() for line in path.read_text().splitlines()]


class _Outcomes:
    """Collects (op_id, outcome) pairs from NativeRunnerClient callbacks, and
    the ids of ops it dropped unsent."""

    def __init__(self):
        self.items = []
        self.dropped = []

    def op(self, op_id, host, *, deadline_ms=20000, tmp_path):
        event = {"host": host, "uri": URI}
        request = build_request(
            "get",
            event,
            op_id=op_id,
            conf_dir=f"/nonexistent/h{host}",
            deadline_ms=deadline_ms,
            out_file=str(tmp_path / f"out-{op_id}"),
        )
        return NativeOp(
            op_id=op_id,
            host=host,
            request=request,
            on_outcome=lambda outcome: self.items.append((op_id, outcome)),
            on_drop=lambda: self.dropped.append(op_id),
        )


# ---------------------------------------------------------------------------
# records
# ---------------------------------------------------------------------------


def test_get_and_put_records_keep_the_cli_shape_and_paths(tmp_path, runner_bin):
    runner, sink = _content_runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("put", {"host": 0, "uri": URI, "file": "sample-putfile"})
    runner.submit("get", {"host": 1, "uri": URI, "publisher_host": 2})
    assert runner.wait_all(timeout=10) is True
    runner.stop()

    (get,) = sink.of_type("get")
    (put,) = sink.of_type("put")
    assert list(get.keys()) == CONTENT_KEYS
    assert list(put.keys()) == CONTENT_KEYS

    label = safe_uri_label(URI)
    assert get["out_file"] == str(tmp_path / f"event_recvfile_h1_{label}")
    assert get["log_file"] == str(
        tmp_path / content_log_name("cefgetfile", "event", 1, URI)
    )
    assert put["log_file"] == str(
        tmp_path / content_log_name("cefputfile", "event", 0, URI)
    )
    assert put["out_file"] is None

    assert {
        k: get[k]
        for k in ("success", "exit_code", "has_completed_log", "has_output_file")
    } == {
        "success": True,
        "exit_code": 0,
        "has_completed_log": True,
        "has_output_file": True,
    }
    assert {k: put[k] for k in ("success", "exit_code", "publisher_host")} == {
        "success": True,
        "exit_code": 0,
        "publisher_host": 0,
    }
    assert get["publisher_host"] == 2

    # The log file holds the runner's result line, plus cefgetfile's
    # completion line for an ok get (see native_runner.op_log_text).
    log_lines = Path(get["log_file"]).read_text().splitlines()
    assert len(log_lines) == 2
    result = json.loads(log_lines[0])
    assert {k: result[k] for k in ("id", "op", "node", "uri", "ok", "error")} == {
        "id": "event-2",
        "op": "get",
        "node": "h1",
        "uri": URI,
        "ok": True,
        "error": None,
    }
    assert log_lines[1] == "[ceforeemu-runner] Completed to get all the chunks."


def test_runner_failure_maps_to_a_failed_get(tmp_path, runner_bin, monkeypatch):
    monkeypatch.setenv("FAKE_RUNNER_MODE", "fail")
    runner, sink = _content_runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("get", {"host": 1, "uri": URI})
    assert runner.wait_all(timeout=10) is True
    runner.stop()

    (get,) = sink.of_type("get")
    assert {
        k: get[k]
        for k in ("success", "exit_code", "has_completed_log", "has_output_file")
    } == {
        "success": False,
        "exit_code": 1,
        "has_completed_log": False,
        "has_output_file": False,
    }
    assert "Completed to get all the chunks." not in Path(get["log_file"]).read_text()


def _requests(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def _cli_flag(argv, flag):
    return argv[argv.index(flag) + 1]


def test_put_without_options_publishes_like_the_cli_path(
    tmp_path, runner_bin, requests_file
):
    # A put that leaves file/expiry/cache_time out must publish the same file
    # with the same lifetimes on both paths.
    event = {"host": 2, "uri": URI}
    fake = FakeCommandRunner()
    cli = ContentOperationRunner(
        MagicMock(),
        run_dir=str(tmp_path / "cli"),
        sink=RecordingSink(),
        flap_state=FlapState(),
        runner=fake,
    )
    cli.start()
    cli.submit("put", dict(event))
    assert cli.wait_all(timeout=10) is True
    cli.stop()
    (run,) = fake.runs
    argv = run["argv"]

    runner, _ = _content_runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("put", dict(event))
    assert runner.wait_all(timeout=10) is True
    runner.stop()
    (request,) = _requests(requests_file)

    assert request == {
        "id": "event-1",
        "op": "put",
        "node": "h2",
        "conf_dir": os.path.abspath("h2"),
        "uri": URI,
        "deadline_ms": 60000,
        "file": os.path.abspath(_cli_flag(argv, "-f")),
        "expiry": int(_cli_flag(argv, "-e")),
        "cache_time": int(_cli_flag(argv, "-t")),
    }
    assert tuple(_cli_flag(argv, flag) for flag in ("-f", "-e", "-t")) == (
        "./sample-putfile",
        "3000",
        "3000",
    )


def test_integral_float_lifetimes_go_to_the_runner_as_integers(
    tmp_path, runner_bin, requests_file
):
    # YAML 3000.0 passes the validator; the runner's i64 fields reject a
    # JSON float, so the client must send 3000.
    runner, sink = _content_runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("put", {"host": 0, "uri": URI, "expiry": 3000.0, "cache_time": 60.0})
    assert runner.wait_all(timeout=10) is True
    runner.stop()
    (request,) = _requests(requests_file)
    assert (request["expiry"], request["cache_time"]) == (3000, 60)
    assert all(type(request[k]) is int for k in ("expiry", "cache_time"))
    (put,) = sink.of_type("put")
    assert (put["success"], put["exit_code"]) == (True, 0)


def test_fractional_lifetime_goes_to_the_runner_as_cefputfiles_atoi_reads_it(
    tmp_path, runner_bin, requests_file
):
    # The CLI path hands cefputfile "10.5", which its atoi reads as 10; the
    # runner refuses floats, so the client sends the 10 cefputfile would use.
    fake = FakeCommandRunner()
    runner, sink = _content_runner(tmp_path, runner_bin, fake=fake)
    runner.start()
    runner.submit("put", {"host": 0, "uri": URI, "expiry": 10.5})
    runner.submit("put", {"host": 1, "uri": URI, "cache_time": 1.5})
    assert runner.wait_all(timeout=10) is True
    runner.stop()
    assert fake.runs == []
    assert sorted(
        (r["node"], r["expiry"], r["cache_time"]) for r in _requests(requests_file)
    ) == [("h0", 10, 3000), ("h1", 3000, 1)]
    assert [p["success"] for p in sink.of_type("put")] == [True, True]


# ---------------------------------------------------------------------------
# routing between the native and CLI paths
# ---------------------------------------------------------------------------


def test_cli_path_unchanged_without_native_runner(tmp_path):
    fake = FakeCommandRunner()
    runner = ContentOperationRunner(
        MagicMock(),
        run_dir=str(tmp_path),
        sink=RecordingSink(),
        flap_state=FlapState(),
        phase="event",
        runner=fake,
    )
    runner.start()
    runner.submit("get", {"host": 1, "uri": URI})
    runner.submit("put", {"host": 0, "uri": URI, "file": "f"})
    assert runner.wait_all(timeout=10) is True
    runner.stop()
    assert [run["argv"][0] for run in fake.runs] == ["cefgetfile", "cefputfile"]


def test_cli_only_option_falls_back_to_cli(tmp_path, runner_bin, journal):
    fake = FakeCommandRunner()
    runner, sink = _content_runner(tmp_path, runner_bin, fake=fake)
    runner.start()
    runner.submit("get", {"host": 1, "uri": URI, "valid_algo": "crc32c"})
    runner.submit("get", {"host": 2, "uri": URI})
    assert runner.wait_all(timeout=10) is True
    runner.stop()
    assert [run["argv"][0] for run in fake.runs] == ["cefgetfile"]
    assert [entry[2] for entry in _journal_entries(journal) if entry[0] == "recv"] == [
        "h2"
    ]
    assert len(sink.of_type("get")) == 2


# ---------------------------------------------------------------------------
# per-host cap and ordering
# ---------------------------------------------------------------------------


def test_per_host_cap_and_submission_order(tmp_path, runner_bin, journal, monkeypatch):
    monkeypatch.setenv("FAKE_RUNNER_DELAY_MS", "100")
    outcomes = _Outcomes()
    client = NativeRunnerClient(
        runner_bin, stderr_path=str(tmp_path / "stderr.log"), max_in_flight_per_host=2
    )
    client.start()
    submitted = defaultdict(list)
    for i in range(6):
        for host in (0, 1):
            op = outcomes.op(f"h{host}-{i}", host, tmp_path=tmp_path)
            submitted[f"h{host}"].append(op.op_id)
            client.submit(op)
    assert client.wait(time.monotonic() + 10) is True
    client.close()

    in_flight = defaultdict(int)
    peak = defaultdict(int)
    received = defaultdict(list)
    for kind, op_id, node in _journal_entries(journal):
        if kind == "recv":
            in_flight[node] += 1
            peak[node] = max(peak[node], in_flight[node])
            received[node].append(op_id)
        else:
            in_flight[node] -= 1
    assert dict(peak) == {"h0": 2, "h1": 2}
    assert received == submitted
    assert len(outcomes.items) == 12
    assert all(outcome.ok for _, outcome in outcomes.items)


def test_gets_sharing_an_out_file_run_one_at_a_time(
    tmp_path, runner_bin, journal, monkeypatch
):
    # Repeated gets of one URI on one host write one out_file (CLI naming),
    # which the runner refuses to share; the second waits for the first,
    # while a get of another URI on that host does not wait.
    monkeypatch.setenv("FAKE_RUNNER_DELAY_MS", "100")
    runner, sink = _content_runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("get", {"host": 1, "uri": URI})
    runner.submit("get", {"host": 1, "uri": URI})
    runner.submit("get", {"host": 1, "uri": "ccnx:/native/other"})
    assert runner.wait_all(timeout=10) is True
    runner.stop()

    order = [" ".join(entry[:2]) for entry in _journal_entries(journal)]
    assert order.index("recv event-2") > order.index("done event-1")
    assert order.index("recv event-3") < order.index("done event-1")
    assert [r["success"] for r in sink.of_type("get")] == [True, True, True]


def test_next_get_of_an_out_file_waits_until_the_first_is_recorded(
    tmp_path, runner_bin, journal, monkeypatch
):
    # The runner deletes a get's out_file when the get starts. If the second
    # get of one URI were sent as soon as the first one's result line came,
    # it could delete the first get's file before the first record checked
    # it, and a get that succeeded would be recorded as failed. The first
    # record here waits until the second get starts (or 1 s passes), so the
    # race happens every time unless the client holds the second get back
    # until the first record is written.
    monkeypatch.setenv("FAKE_RUNNER_DELAY_MS", "300")
    record_get = ContentOperationRunner._record_get
    first = []

    def slow_record_get(self, *args, **kwargs):
        if not first:
            first.append(True)
            give_up = time.monotonic() + 1.0
            while time.monotonic() < give_up:
                if any(e[:2] == ["recv", "event-2"] for e in _journal_entries(journal)):
                    break
                time.sleep(0.01)
        return record_get(self, *args, **kwargs)

    monkeypatch.setattr(ContentOperationRunner, "_record_get", slow_record_get)
    runner, sink = _content_runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("get", {"host": 1, "uri": URI})
    runner.submit("get", {"host": 1, "uri": URI})
    assert runner.wait_all(timeout=10) is True
    runner.stop()

    assert [(r["success"], r["has_output_file"]) for r in sink.of_type("get")] == [
        (True, True),
        (True, True),
    ]


def _same_file_op(outcomes, op_id, tmp_path, *, on_send=None, on_outcome=None):
    op = outcomes.op(op_id, 1, tmp_path=tmp_path)
    op.request["out_file"] = str(tmp_path / "shared-out")
    return NativeOp(
        op_id=op.op_id,
        host=op.host,
        request=op.request,
        on_outcome=on_outcome or op.on_outcome,
        exclusive=op.request["out_file"],
        on_send=on_send,
    )


def test_a_raising_on_send_still_records_every_op_once(tmp_path, runner_bin):
    # o2 and o3 wait behind o1 for the shared out_file, so o2 is sent while
    # o1 is being settled. o2's on_send fault must not cost o1 its record,
    # drop o3, or leave wait() blocked; the request is already on its way,
    # so o2 still runs and is recorded from its result.
    outcomes = _Outcomes()
    client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
    client.start()

    def boom():
        raise RuntimeError("on_send failed")

    client.submit(_same_file_op(outcomes, "o1", tmp_path))
    client.submit(_same_file_op(outcomes, "o2", tmp_path, on_send=boom))
    client.submit(_same_file_op(outcomes, "o3", tmp_path))
    assert client.wait(time.monotonic() + 10) is True
    client.close()
    assert sorted((op_id, o.ok) for op_id, o in outcomes.items) == [
        ("o1", True),
        ("o2", True),
        ("o3", True),
    ]


def test_a_raising_record_still_frees_the_out_file(tmp_path, runner_bin):
    # A record that fails still settles its op: the next get of the same
    # out_file runs and wait() returns.
    outcomes = _Outcomes()
    client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
    client.start()

    def broken_record(outcome):
        raise RuntimeError("record failed")

    client.submit(_same_file_op(outcomes, "o1", tmp_path, on_outcome=broken_record))
    client.submit(_same_file_op(outcomes, "o2", tmp_path))
    assert client.wait(time.monotonic() + 10) is True
    client.close()
    assert [(op_id, o.ok) for op_id, o in outcomes.items] == [("o2", True)]


def test_down_hosts_are_taken_when_the_op_is_sent(tmp_path, runner_bin, monkeypatch):
    # The CLI path snapshots down_hosts when an op starts. A native op held
    # back (here by a get of the same out_file) starts when it is sent, so a
    # host that went down while it waited belongs in its record.
    monkeypatch.setenv("FAKE_RUNNER_DELAY_MS", "200")
    flap_state = FlapState()
    runner, sink = _content_runner(tmp_path, runner_bin, flap_state=flap_state)
    runner.start()
    runner.submit("get", {"host": 1, "uri": URI})
    runner.submit("get", {"host": 1, "uri": URI})
    flap_state.update([3])
    assert runner.wait_all(timeout=10) is True
    runner.stop()
    assert [r["down_hosts"] for r in sink.of_type("get")] == [[], [3]]


def _sub_op(outcomes, op_id, host, tmp_path):
    """A sub that would listen for a minute unless an end line ends it."""
    out_dir = tmp_path / f"sub-{op_id}"
    out_dir.mkdir()
    request = build_request(
        "pubsub_sub",
        {"host": host, "uri": URI},
        op_id=op_id,
        conf_dir=f"/nonexistent/h{host}",
        deadline_ms=60_000,
        out_dir=str(out_dir),
    )
    return NativeOp(
        op_id=op_id,
        host=host,
        request=request,
        on_outcome=lambda outcome: outcomes.items.append((op_id, outcome)),
        slot=False,
    )


def test_an_end_line_ends_a_sub_and_is_answered_apart_from_results(
    tmp_path, runner_bin, requests_file, monkeypatch
):
    # A listening sub must not hold wait() up when the caller says it ends
    # it later; end() then ends it well before its deadline, its answer is
    # not mistaken for a result, and an end for an op no longer in flight
    # sends nothing.
    outcomes = _Outcomes()
    client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
    client.start()
    logged = []
    monkeypatch.setattr(native_runner, "info", logged.append)
    client.submit(_sub_op(outcomes, "s1", 1, tmp_path))
    assert client.wait(time.monotonic() + 5, besides=frozenset({"s1"})) is True
    assert client.wait(time.monotonic() + 0.3) is False

    started = time.monotonic()
    client.end("s1")
    assert client.wait(time.monotonic() + 10) is True
    assert time.monotonic() - started < 10
    client.end("s1")
    client.close()

    [(op_id, outcome)] = outcomes.items
    assert (op_id, outcome.ok, outcome.result["error"]) == ("s1", True, None)
    assert [r for r in _requests(requests_file) if r["op"] == "end"] == [
        {"id": "s1/end", "op": "end", "target": "s1"}
    ]
    assert logged == []


def test_an_older_runner_refusing_end_lines_is_reported_once(
    tmp_path, runner_bin, monkeypatch
):
    # A runner built before the end op rejects its name, so no sub ends
    # before its deadline_ms; that is worth one loud line, not one per sub.
    monkeypatch.setenv("FAKE_RUNNER_END", "unknown")
    outcomes = _Outcomes()
    client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
    client.start()
    logged = []
    monkeypatch.setattr(native_runner, "info", logged.append)
    for op_id in ("s1", "s2"):
        client.submit(_sub_op(outcomes, op_id, 1, tmp_path))
        client.end(op_id)
    # Answered after both end lines, so both answers are read once it is.
    client.submit(outcomes.op("g1", 2, tmp_path=tmp_path))
    assert client.wait(time.monotonic() + 5, besides=frozenset({"s1", "s2"})) is True
    reported = list(logged)
    client.cancel()

    assert reported == [
        f"[WARN] native_runner: {runner_bin} predates the end op (bad request: "
        "unknown variant `end`, expected one of `get`, `put`, `pub`, `sub`, "
        "`ccninfo`); native subs run until their deadline_ms. Rebuild "
        "ceforeemu-runner from current ferrocef.\n"
    ]


# ---------------------------------------------------------------------------
# deadline, cancel, crash, lost lines
# ---------------------------------------------------------------------------


def test_wait_all_deadline_records_in_flight_ops_as_cancelled(
    tmp_path, runner_bin, monkeypatch
):
    monkeypatch.setenv("FAKE_RUNNER_MODE", "hang")
    runner, sink = _content_runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("get", {"host": 1, "uri": URI})
    runner.submit("put", {"host": 0, "uri": URI})
    started = time.monotonic()
    assert runner.wait_all(timeout=0.5) is False
    assert time.monotonic() - started < 5
    runner.stop()

    (get,) = sink.of_type("get")
    (put,) = sink.of_type("put")
    # A CLI op terminated by cancel_event reports -SIGTERM; so do these.
    assert (get["exit_code"], get["success"]) == (-signal.SIGTERM, False)
    assert (put["exit_code"], put["success"]) == (-signal.SIGTERM, False)
    assert Path(get["log_file"]).read_text() == (
        "[ceforeemu-runner] cancelled: wait_all deadline or stop before a result\n"
    )

    # After a cancel, later submits are dropped like the CLI worker's.
    runner.submit("get", {"host": 3, "uri": URI})
    assert len(sink.of_type("get")) == 1


def test_cancel_drops_ops_still_queued_behind_the_cap(
    tmp_path, runner_bin, monkeypatch
):
    monkeypatch.setenv("FAKE_RUNNER_MODE", "hang")
    outcomes = _Outcomes()
    client = NativeRunnerClient(
        runner_bin, stderr_path=str(tmp_path / "stderr.log"), max_in_flight_per_host=1
    )
    client.start()
    for i in range(3):
        client.submit(outcomes.op(f"op{i}", 0, tmp_path=tmp_path))
    assert client.wait(time.monotonic() + 0.3) is False
    client.cancel()
    client.submit(outcomes.op("late", 0, tmp_path=tmp_path))
    assert client.wait(time.monotonic() + 1) is True
    assert [(op_id, o.exit_code) for op_id, o in outcomes.items] == [
        ("op0", -signal.SIGTERM)
    ]
    assert outcomes.dropped == ["op1", "op2", "late"]


def test_runner_crash_fails_pending_ops_without_hanging(
    tmp_path, runner_bin, monkeypatch
):
    monkeypatch.setenv("FAKE_RUNNER_MODE", "crash")
    monkeypatch.setenv("FAKE_RUNNER_CRASH_AFTER", "1")
    runner, sink = _content_runner(tmp_path, runner_bin)
    runner.start()
    for host in (1, 2, 3):
        runner.submit("get", {"host": host, "uri": URI})
    assert runner.wait_all(timeout=10) is True

    gets = sink.of_type("get")
    assert sorted(r["host"] for r in gets) == [1, 2, 3]
    assert {(r["exit_code"], r["success"]) for r in gets} == {(None, False)}
    assert Path(gets[0]["log_file"]).read_text() == (
        "[ceforeemu-runner] no result: runner exited with status 3\n"
    )

    # The runner is gone: a later submit is recorded failed at once.
    runner.submit("put", {"host": 0, "uri": URI})
    (put,) = sink.of_type("put")
    assert (put["exit_code"], put["success"]) == (None, False)
    assert Path(put["log_file"]).read_text() == (
        "[ceforeemu-runner] no result: runner is not running\n"
    )
    runner.stop()


def test_bad_result_line_fails_the_op_after_its_deadline(
    tmp_path, runner_bin, monkeypatch
):
    monkeypatch.setenv("FAKE_RUNNER_MODE", "garbage")
    outcomes = _Outcomes()
    client = NativeRunnerClient(
        runner_bin, stderr_path=str(tmp_path / "stderr.log"), result_grace_s=0.2
    )
    client.start()
    client.submit(outcomes.op("op0", 0, deadline_ms=100, tmp_path=tmp_path))
    assert client.wait(time.monotonic() + 5) is True
    client.close()
    [(op_id, outcome)] = outcomes.items
    assert (op_id, outcome.ok, outcome.exit_code) == ("op0", False, None)
    assert outcome.detail == (
        "[ceforeemu-runner] no result: no result line within deadline_ms=100 + 0.2s"
    )


def test_missing_binary_fails_at_start(tmp_path):
    runner = ContentOperationRunner(
        MagicMock(),
        run_dir=str(tmp_path),
        sink=RecordingSink(),
        flap_state=FlapState(),
        native_runner=str(tmp_path / "no-such-runner"),
    )
    with pytest.raises(FileNotFoundError):
        runner.start()


def test_idle_close_ends_the_runner_with_eof(tmp_path, runner_bin):
    client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
    client.start()
    client.close()
    assert client._proc is not None
    assert client._proc.poll() == 0


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def test_config_key_must_be_a_string_or_null():
    assert "native_content_runner must be a string or null" in validate_config(
        {"native_content_runner": 5}
    )
    assert validate_config({"native_content_runner": None}) == []
    assert validate_config({"native_content_runner": "/opt/ceforeemu-runner"}) == []


# ---------------------------------------------------------------------------
# process plumbing: fds, reader failures, sessions
# ---------------------------------------------------------------------------


def _open_fd_count():
    return len(os.listdir("/proc/self/fd"))


def test_reader_handles_a_stdout_fd_above_1024(tmp_path, runner_bin):
    # Mininet raises RLIMIT_NOFILE and keeps pty fds per node, so on a large
    # topology the runner's stdout pipe lands past select()'s FD_SETSIZE.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 2048:
        pytest.skip(f"RLIMIT_NOFILE hard limit {hard} cannot reach fd 1024")
    resource.setrlimit(resource.RLIMIT_NOFILE, (2048, hard))
    fillers = []
    try:
        while not fillers or fillers[-1] < 1100:
            fillers.append(os.open(os.devnull, os.O_RDONLY))
        outcomes = _Outcomes()
        client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
        client.start()
        assert client._proc is not None
        assert client._proc.stdout_fd() >= 1024
        client.submit(outcomes.op("op0", 0, tmp_path=tmp_path))
        assert client.wait(time.monotonic() + 5) is True
        client.close()
    finally:
        for fd in fillers:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert [(op_id, o.ok, o.exit_code) for op_id, o in outcomes.items] == [
        ("op0", True, 0)
    ]


def test_reader_error_fails_pending_ops_and_stops_the_runner(tmp_path, runner_bin):
    # The fake answers the op; reading that answer is what fails.
    outcomes = _Outcomes()
    client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
    client.start()
    assert client._proc is not None
    stdout_fd = client._proc.stdout_fd()
    real_read = os.read

    def failing_read(fd, size):
        if fd == stdout_fd:
            raise OSError(5, "Input/output error")
        return real_read(fd, size)

    # Patched after start(): Popen's own spawn handshake uses os.read too.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(native_runner.os, "read", failing_read)
        client.submit(outcomes.op("op0", 0, tmp_path=tmp_path))
        assert client.wait(time.monotonic() + 3) is True
    client.close()
    [(op_id, outcome)] = outcomes.items
    assert (op_id, outcome.ok, outcome.exit_code) == ("op0", False, None)
    assert outcome.detail == (
        "[ceforeemu-runner] no result: reading the runner's output failed "
        "([Errno 5] Input/output error); runner terminated"
    )
    # A runner whose results can no longer be read must not keep running ops.
    assert client._proc.poll() is not None


def test_close_releases_both_pipes(tmp_path, runner_bin):
    before = _open_fd_count()
    client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
    client.start()
    client.close()
    assert _open_fd_count() == before


def test_runner_runs_in_its_own_session(tmp_path, runner_bin):
    # Terminal Ctrl-C signals the foreground process group; the runner must
    # not get it, so stop() can still record in-flight ops as cancelled.
    client = NativeRunnerClient(runner_bin, stderr_path=str(tmp_path / "stderr.log"))
    client.start()
    try:
        assert client._proc is not None
        assert os.getsid(client._proc.pid) != os.getsid(0)
    finally:
        client.close()
    assert client._proc.poll() == 0


def test_config_key_rejects_an_empty_path():
    # "" would otherwise validate and quietly mean the CLI path, though the
    # key's only purpose is to switch the runner on.
    message = "native_content_runner must be a non-empty path or null"
    assert validate_config({"native_content_runner": ""}) == [message]
    assert validate_config({"native_content_runner": "  "}) == [message]
    assert message in validate_merged_args(Namespace(native_content_runner=""))
