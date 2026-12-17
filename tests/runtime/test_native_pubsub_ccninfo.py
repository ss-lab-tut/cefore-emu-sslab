"""pub, sub and ccninfo events on ceforeemu-runner, seen from ContentOperationRunner.

Each test spawns the fake runner (tests/fixtures/fake_ceforeemu_runner.py) as
a real child process. Where a native record must read like a CLI one, the
reference is the CLI path's own record for the same event, built from a
FakeCommandRunner run that ends the way the matching Cefore tool would.
"""

import functools
import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.core.artifacts import content_log_name, safe_uri_label
from src.core.flap_state import FlapState
from src.core.verdict import from_log
from src.runtime import content_ops
from src.runtime.command_runner import FakeCommandRunner
from src.runtime.content_ops import ContentOperationRunner
from src.runtime.native_runner import NativeRunnerClient
from src.runtime.results_sink import RecordingSink
from tests.core.test_records import CCNINFO_KEYS, CONTENT_KEYS

URI = "ccnx:/native/feed"
LABEL = safe_uri_label(URI)
# The session file the fake runner's sub writes (its pubs' rnp).
RNP_FILE = "RNP0x1d7c97651e3b4fdccd28f05974aaf2ec.out"
CCNINFO_FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "ccninfo"
    / "reply_named_cache.out"
)

# Record fields that say when or where a record was written, not what was
# judged; they differ between two runs of one event by construction.
_PLACE = ("ts", "out_file", "log_file")


def _runner(run_dir, runner_bin=None, *, fake=None, startup_grace=0.0, lifetimes=None):
    run_dir.mkdir(parents=True, exist_ok=True)
    sink = RecordingSink()
    runner = ContentOperationRunner(
        MagicMock(),
        run_dir=str(run_dir),
        sink=sink,
        flap_state=FlapState(),
        startup_grace=startup_grace,
        pub_lifetime_by_uri=lifetimes,
        phase="event",
        runner=fake or FakeCommandRunner(),
        native_runner=runner_bin,
    )
    return runner, sink


def _run(runner, *ops, timeout=10):
    runner.start()
    for op_type, event in ops:
        runner.submit(op_type, event)
    completed = runner.wait_all(timeout=timeout)
    runner.stop()
    return completed


def _requests(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def _judged(record):
    return {k: v for k, v in record.items() if k not in _PLACE}


def _wait_for_requests(path, count, timeout=5.0):
    give_up = time.monotonic() + timeout
    while time.monotonic() < give_up:
        if path.exists() and len(path.read_text().splitlines()) >= count:
            return
        time.sleep(0.01)
    raise AssertionError(f"runner did not receive {count} requests")


# ---------------------------------------------------------------------------
# routing
# ---------------------------------------------------------------------------


def test_pub_sub_and_ccninfo_run_on_the_runner_with_cli_shaped_records(
    tmp_path, runner_bin, requests_file
):
    fake = FakeCommandRunner()
    runner, sink = _runner(tmp_path, runner_bin, fake=fake)
    assert (
        _run(
            runner,
            ("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.3}}),
            ("pubsub_pub", {"host": 2, "uri": URI}),
            ("ccninfo", {"host": 1, "uri": URI}),
        )
        is True
    )

    assert (fake.runs, fake.starts) == ([], [])
    assert sorted(r["op"] for r in _requests(requests_file)) == [
        "ccninfo",
        "pub",
        "sub",
    ]
    (sub,) = sink.of_type("sub")
    (pub,) = sink.of_type("pub")
    (ccninfo,) = sink.of_type("ccninfo")
    assert (list(sub), list(pub), list(ccninfo)) == (
        CONTENT_KEYS,
        CONTENT_KEYS,
        CCNINFO_KEYS,
    )
    assert (sub["out_file"], sub["log_file"]) == (
        str(tmp_path / f"event_recvdir_h0_{LABEL}" / RNP_FILE),
        str(tmp_path / content_log_name("cefsubfile", "event", 0, URI)),
    )
    assert (pub["out_file"], pub["log_file"]) == (
        None,
        str(tmp_path / content_log_name("cefpubfile", "event", 2, URI)),
    )
    assert ccninfo["log_file"] == str(
        tmp_path / content_log_name("ccninfo", "event", 1, URI)
    )
    assert [(r["success"], r["exit_code"]) for r in (sub, pub, ccninfo)] == [
        (True, -15),
        (True, 0),
        (True, 0),
    ]


def test_options_only_the_cli_tools_have_keep_the_cli_path(
    tmp_path, runner_bin, requests_file
):
    fake = FakeCommandRunner()
    runner, sink = _runner(tmp_path, runner_bin, fake=fake)
    assert (
        _run(
            runner,
            (
                "pubsub_sub",
                {
                    "host": 0,
                    "uri": URI,
                    "sub_opts": {"wait": 0.1, "td_valid_algo": "crc32c"},
                },
            ),
            ("pubsub_pub", {"host": 2, "uri": URI, "pub_opts": {"port_num": 9896}}),
            ("ccninfo", {"host": 1, "uri": URI, "valid_algo": "rsa-sha256"}),
            ("ccninfo", {"host": 1, "uri": "ccnx:/other", "valid_algo": "crc32c"}),
        )
        is True
    )

    assert sorted(handle.argv[0] for handle in fake.starts) == [
        "cefpubfile",
        "cefsubfile",
    ]
    assert [run["argv"][2] for run in fake.runs] == ["ccninfo"]
    assert [(r["op"], r["uri"]) for r in _requests(requests_file)] == [
        ("ccninfo", "ccnx:/other")
    ]
    assert sorted(r["op_type"] for r in sink.records) == [
        "ccninfo",
        "ccninfo",
        "pub",
        "sub",
    ]


def test_cli_path_runs_pub_sub_and_ccninfo_without_a_runner(tmp_path):
    fake = FakeCommandRunner()
    runner, sink = _runner(tmp_path, fake=fake)
    assert (
        _run(
            runner,
            ("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.1}}),
            ("pubsub_pub", {"host": 2, "uri": URI}),
            ("ccninfo", {"host": 1, "uri": URI}),
        )
        is True
    )
    assert [handle.argv[0] for handle in fake.starts] == ["cefsubfile", "cefpubfile"]
    assert [run["argv"][2] for run in fake.runs] == ["ccninfo"]


# ---------------------------------------------------------------------------
# requests: the CLI flags' meaning, the CLI path's deadlines
# ---------------------------------------------------------------------------


def test_requests_carry_what_the_cli_flags_carry(tmp_path, runner_bin, requests_file):
    pub_opts = {
        "rate": 2.5,
        "block_size": 1000,
        # cefpubfile reads -e, -t and -l with atoi: "10.5" is 10, "3.7" is 3.
        "expiry": 10.5,
        "cache_time": 20.0,
        "lifetime": 3.7,
        "retry_limit": 2,
        "target": "trg",
    }
    runner, _ = _runner(tmp_path, runner_bin)
    assert (
        _run(
            runner,
            (
                "pubsub_sub",
                {"host": 0, "uri": URI, "sub_opts": {"wait": 0.2, "pipeline": 4}},
            ),
            ("pubsub_pub", {"host": 2, "uri": URI, "file": "f", "pub_opts": pub_opts}),
            (
                "ccninfo",
                {
                    "host": 1,
                    "uri": URI,
                    "cache_info": True,
                    "owner_only": True,
                    "hop_count": 5,
                    "skip_hop": 2,
                    "valid_algo": "crc32c",
                },
            ),
        )
        is True
    )

    by_op = {r["op"]: r for r in _requests(requests_file)}
    assert by_op["sub"] == {
        "id": "event-1",
        "op": "sub",
        "node": "h0",
        "conf_dir": os.path.abspath("h0"),
        "uri": URI,
        "deadline_ms": 200,
        "out_dir": str((tmp_path / f"event_recvdir_h0_{LABEL}").resolve()),
        "pipeline": 4,
    }
    assert by_op["pub"] == {
        "id": "event-2",
        "op": "pub",
        "node": "h2",
        "conf_dir": os.path.abspath("h2"),
        "uri": URI,
        # max(remaining sub wait 0.2 s, lifetime 3.7 s) + 5 s, as on the CLI.
        "deadline_ms": 8700,
        "file": os.path.abspath("f"),
        "rate": 2.5,
        "block_size": 1000,
        "expiry": 10,
        "cache_time": 20,
        "lifetime": 3,
        "retry_limit": 2,
        "target": "trg",
    }
    assert by_op["ccninfo"] == {
        "id": "event-3",
        "op": "ccninfo",
        "node": "h1",
        # The cefnetd.conf mirror the ccninfo CLI reads through CEFORE_DIR.
        "conf_dir": os.path.abspath("h1/.cefore_env/cefore"),
        "uri": URI,
        "deadline_ms": 10000,
        "cache": True,
        "publisher": True,
        "hop_limit": 5,
        "skip_hop": 2,
        "valid_algo": "crc32c",
    }


def test_deadlines_are_the_ones_the_cli_path_sets(tmp_path, runner_bin, requests_file):
    runner, _ = _runner(tmp_path, runner_bin, lifetimes={"ccnx:/fallback": 8})
    runner.start()
    runner.submit("pubsub_sub", {"host": 0, "uri": "ccnx:/fallback"})
    runner.submit("pubsub_sub", {"host": 1, "uri": "ccnx:/default"})
    runner.submit(
        "pubsub_sub", {"host": 2, "uri": "ccnx:/now", "sub_opts": {"wait": 0}}
    )
    runner.submit(
        "pubsub_pub", {"host": 3, "uri": "ccnx:/default", "pub_opts": {"lifetime": 4}}
    )
    runner.submit("pubsub_pub", {"host": 3, "uri": "ccnx:/default"})
    _wait_for_requests(requests_file, 5)
    assert runner.wait_all(timeout=0) is False
    runner.stop()

    deadlines = {r["id"]: r["deadline_ms"] for r in _requests(requests_file)}
    first_pub = deadlines.pop("event-4")
    assert deadlines == {
        "event-1": 13000,  # the URI's pub lifetime + 5 s
        "event-2": 30000,  # no wait, no lifetime
        "event-3": 1,  # wait: 0 ends the sub at once
        "event-5": 35000,  # the first pub claimed the sub: max(30, 3) + 5
    }
    # The sub's 30 s, less the moments between its submit and the pub's, + 5 s.
    assert 34000 < first_pub <= 35000


# ---------------------------------------------------------------------------
# startup grace
# ---------------------------------------------------------------------------


def test_startup_grace_holds_back_only_the_pub(tmp_path, runner_bin, requests_file):
    runner, sink = _runner(tmp_path, runner_bin, startup_grace=0.5)
    runner.start()
    submitted_ms = time.time() * 1000
    runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.8}})
    runner.submit("pubsub_pub", {"host": 2, "uri": URI})
    runner.submit("ccninfo", {"host": 1, "uri": URI})
    assert runner.wait_all(timeout=10) is True
    runner.stop()

    requests = _requests(requests_file)
    assert [r["op"] for r in requests] == ["sub", "ccninfo", "pub"]
    # The pub still sees the sub it waited for: max(0.8 - 0.5, 3) + 5 s.
    assert requests[2]["deadline_ms"] == 8000
    (sub,) = sink.of_type("sub")
    (pub,) = sink.of_type("pub")
    received_ms = {
        record["op_type"]: json.loads(
            Path(record["log_file"]).read_text().splitlines()[0]
        )["received_at_ms"]
        - submitted_ms
        for record in (sub, pub)
    }
    assert received_ms["sub"] < 250
    assert received_ms["pub"] >= 500
    assert (sub["success"], pub["success"]) == (True, True)


def test_wait_all_waits_for_a_pub_still_in_its_grace(tmp_path, runner_bin):
    runner, sink = _runner(tmp_path, runner_bin, startup_grace=0.3)
    assert _run(runner, ("pubsub_pub", {"host": 2, "uri": URI})) is True
    assert [(r["success"], r["exit_code"]) for r in sink.of_type("pub")] == [(True, 0)]


def test_a_pub_stopped_in_its_grace_never_starts(tmp_path, runner_bin, requests_file):
    runner, sink = _runner(tmp_path, runner_bin, startup_grace=0.3)
    runner.start()
    runner.submit("pubsub_pub", {"host": 2, "uri": URI})
    runner.stop()
    time.sleep(0.6)
    assert not requests_file.exists()
    assert sink.records == []


# ---------------------------------------------------------------------------
# records judged as the CLI path judges them
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode, sub, cli_returncode, cli_timed_out, success",
    [
        # A session completed before the deadline ended the sub.
        ("ok", "ok", -15, True, True),
        # The deadline cut a session short: the runner says ok false, but a
        # non-empty RNP file is what CeforeEmu's sub verdict counts.
        ("ok", "partial", -15, True, True),
        # Nothing arrived before the deadline.
        ("ok", "empty", -15, True, False),
        # The face never opened; cefsubfile exits 1 on that.
        ("fail", "ok", 1, False, False),
    ],
)
def test_sub_records_match_the_cefsubfile_runs_they_stand_for(
    tmp_path, runner_bin, monkeypatch, mode, sub, cli_returncode, cli_timed_out, success
):
    monkeypatch.setenv("FAKE_RUNNER_MODE", mode)
    monkeypatch.setenv("FAKE_RUNNER_SUB", sub)
    event = {"host": 0, "uri": URI, "sub_opts": {"wait": 0.2}}
    runner, sink = _runner(tmp_path / "native", runner_bin)
    assert _run(runner, ("pubsub_sub", event)) is True
    (record,) = sink.of_type("sub")

    leaves_a_file = mode == "ok" and sub != "empty"
    fake = FakeCommandRunner()

    def write_session(handle):
        if leaves_a_file:
            out_dir = Path(handle.argv[handle.argv.index("-f") + 1])
            (out_dir / RNP_FILE).write_text("payload")

    fake.on_start = write_session
    fake.script_wait(returncode=cli_returncode, timed_out=cli_timed_out)
    cli, cli_sink = _runner(tmp_path / "cli", fake=fake)
    assert _run(cli, ("pubsub_sub", event)) is True
    (reference,) = cli_sink.of_type("sub")

    assert _judged(record) == _judged(reference)
    assert (record["success"], record["exit_code"]) == (success, cli_returncode)
    out_dir = tmp_path / "native" / f"event_recvdir_h0_{LABEL}"
    assert record["out_file"] == str(out_dir / RNP_FILE if leaves_a_file else out_dir)


@pytest.mark.parametrize(
    "mode, delivered, error, exit_code, timed_out, success, log_judged",
    [
        # Trigger Data ended the publication.
        ("ok", "1", None, 0, False, True, True),
        # retry_limit ran out: cefpubfile exits 0, and prints no marker.
        ("ok", "0", None, 0, False, True, None),
        # An unreadable file or a lost face: cefpubfile exits 1.
        ("fail", "1", "read file: fake failure", 1, False, False, None),
        # No Trigger Data before the deadline: CeforeEmu kills cefpubfile.
        ("fail", "1", "deadline", -15, True, False, None),
    ],
)
def test_pub_records_match_the_cefpubfile_runs_they_stand_for(
    tmp_path,
    runner_bin,
    monkeypatch,
    mode,
    delivered,
    error,
    exit_code,
    timed_out,
    success,
    log_judged,
):
    monkeypatch.setenv("FAKE_RUNNER_MODE", mode)
    monkeypatch.setenv("FAKE_RUNNER_PUB_DELIVERED", delivered)
    if error is not None:
        monkeypatch.setenv("FAKE_RUNNER_ERROR", error)
    event = {"host": 2, "uri": URI, "pub_opts": {"retry_limit": 1}}
    runner, sink = _runner(tmp_path / "native", runner_bin)
    assert _run(runner, ("pubsub_pub", event)) is True
    (record,) = sink.of_type("pub")

    fake = FakeCommandRunner()
    fake.script_wait(returncode=exit_code, timed_out=timed_out)
    cli, cli_sink = _runner(tmp_path / "cli", fake=fake)
    assert _run(cli, ("pubsub_pub", event)) is True
    (reference,) = cli_sink.of_type("pub")

    assert _judged(record) == _judged(reference)
    assert (record["success"], record["exit_code"]) == (success, exit_code)
    log_lines = Path(record["log_file"]).read_text().splitlines()
    assert json.loads(log_lines[0])["op"] == "pub"
    assert log_lines[1:] == (
        ["[ceforeemu-runner] Receive Trigger Data, finish application."]
        if log_judged
        else []
    )
    assert from_log("cefpubfile", "\n".join(log_lines)).success is log_judged


@pytest.mark.parametrize("mode", ["ok", "fail"])
def test_ccninfo_records_match_a_ccninfo_run_that_printed_the_same(
    tmp_path, runner_bin, monkeypatch, mode
):
    monkeypatch.setenv("FAKE_RUNNER_MODE", mode)
    monkeypatch.setenv("FAKE_RUNNER_CCNINFO_STDOUT", str(CCNINFO_FIXTURE))
    uri = "ccnx:/test/event_sample"
    event = {
        "host": 1,
        "uri": uri,
        "expected_responder": "h1",
        "expected_route": ["h1"],
    }
    runner, sink = _runner(tmp_path / "native", runner_bin)
    assert _run(runner, ("ccninfo", event)) is True
    (record,) = sink.of_type("ccninfo")
    printed = Path(record["log_file"]).read_text()

    # ccninfo exits 0 whether or not a reply came; its log is what it printed.
    cli, cli_sink = _runner(tmp_path / "cli")
    (tmp_path / "cli" / content_log_name("ccninfo", "event", 1, uri)).write_text(
        printed
    )
    assert _run(cli, ("ccninfo", event)) is True
    (reference,) = cli_sink.of_type("ccninfo")

    assert _judged(record) == _judged(reference)
    if mode == "ok":
        assert printed == CCNINFO_FIXTURE.read_text()
        assert (record["success"], record["responder"], record["route_matched"]) == (
            True,
            "h1",
            True,
        )
    else:
        assert printed == (
            f"ccninfo to {uri} with HopLimit=32, SkipHopCount=0, Flag=0x0000, "
            "Request ID=35532 and node ID=h1\n"
        )
        assert (record["success"], record["reply_received"], record["exit_code"]) == (
            False,
            False,
            0,
        )


# ---------------------------------------------------------------------------
# per-host cap
# ---------------------------------------------------------------------------


def test_a_sub_holds_its_hosts_slot_until_its_deadline(
    tmp_path, runner_bin, journal, monkeypatch
):
    # A sub keeps its face to cefnetd open until its deadline, so it counts
    # against its host's in-flight cap all that time.
    monkeypatch.setattr(
        content_ops,
        "NativeRunnerClient",
        functools.partial(NativeRunnerClient, max_in_flight_per_host=1),
    )
    runner, _ = _runner(tmp_path, runner_bin)
    assert (
        _run(
            runner,
            ("pubsub_sub", {"host": 1, "uri": URI, "sub_opts": {"wait": 0.3}}),
            ("ccninfo", {"host": 1, "uri": URI}),
        )
        is True
    )
    order = [" ".join(line.split()[:2]) for line in journal.read_text().splitlines()]
    assert order == ["recv event-1", "done event-1", "recv event-2", "done event-2"]
