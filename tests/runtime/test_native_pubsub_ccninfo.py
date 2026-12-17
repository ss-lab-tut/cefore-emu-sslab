"""pub, sub and ccninfo events on ceforeemu-runner, seen from ContentOperationRunner.

Each test spawns the fake runner (tests/fixtures/fake_ceforeemu_runner.py) as
a real child process. Where a native record must read like a CLI one, the
reference is the CLI path's own record for the same event, built from a
FakeCommandRunner run that ends the way the matching Cefore tool would.
"""

import functools
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.core.artifacts import content_log_name, safe_uri_label
from src.core.flap_state import FlapState
from src.core.verdict import from_log
from src.runtime import content_ops
from src.runtime.command_runner import CommandResult, FakeCommandRunner
from src.runtime.content_ops import ContentOperationRunner
from src.runtime.native_runner import NATIVE_SUB_DEADLINE_MS, NativeRunnerClient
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
    requests = _requests(requests_file)
    assert sorted(r["op"] for r in requests) == ["ccninfo", "end", "pub", "sub"]
    (sub_request,) = [r for r in requests if r["op"] == "sub"]
    assert requests[-1] == {
        "id": f"{sub_request['id']}/end",
        "op": "end",
        "target": sub_request["id"],
    }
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
        # Its wait (0.2 s) decides when it is ended, not deadline_ms.
        "deadline_ms": NATIVE_SUB_DEADLINE_MS,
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


def test_pub_deadlines_are_the_cli_paths_and_subs_wait_for_an_end(
    tmp_path, runner_bin, requests_file
):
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
        # Subs end when the CLI path would kill cefsubfile, never on their own.
        "event-1": NATIVE_SUB_DEADLINE_MS,
        "event-2": NATIVE_SUB_DEADLINE_MS,
        "event-3": NATIVE_SUB_DEADLINE_MS,
        "event-5": 35000,  # the first pub claimed the sub: max(30, 3) + 5
    }
    # The sub's 30 s (no wait, no lifetime), less the moments between its
    # submit and the pub's, + 5 s.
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
    # The sub is ended once its pub is done and its wait is over.
    assert [r["op"] for r in requests] == ["sub", "ccninfo", "pub", "end"]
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


class _CliNetwork(FakeCommandRunner):
    """A FakeCommandRunner where cefpubfile reaches every cefsubfile of its
    uri that has not been killed yet, as on a real network: cefpubfile exits 0
    once one heard it, else it runs until it is killed at its deadline, and a
    cefsubfile only ever ends killed, so waiting for one lasts until its
    deadline or a cancel, as MininetCommandRunner.wait's kill does."""

    def __init__(self):
        super().__init__()
        self.alive = []
        self.on_start = self._on_start

    def _on_start(self, handle):
        if handle.argv[0] == "cefsubfile":
            self.alive.append(handle)
        if handle.argv[0] == "cefpubfile":
            heard = [sub for sub in self.alive if sub.argv[1] == handle.argv[1]]
            for sub in heard:
                out_dir = Path(sub.argv[sub.argv.index("-f") + 1])
                (out_dir / RNP_FILE).write_text("payload")
            handle.result = (
                CommandResult(returncode=0)
                if heard
                else CommandResult(returncode=-15, timed_out=True)
            )

    def wait(self, handle, *, deadline=None, cancel_event=None):
        if handle.argv[0] == "cefsubfile":
            left = 0.0 if deadline is None else max(0.0, deadline - time.monotonic())
            if cancel_event is None:
                time.sleep(left)
            cancelled = cancel_event is not None and cancel_event.wait(left)
            self.alive.remove(handle)
            handle.result = CommandResult(
                returncode=-15, timed_out=not cancelled, cancelled=cancelled
            )
        return super().wait(handle, deadline=deadline, cancel_event=cancel_event)


def _run_sub_then_pub(runner, sub, pub, *, gap):
    """Run a sub, then its pub ``gap`` seconds later, then wait_all."""
    runner.start()
    runner.submit("pubsub_sub", sub)
    time.sleep(gap)
    runner.submit("pubsub_pub", pub)
    completed = runner.wait_all(timeout=10)
    runner.stop()
    return completed


def test_a_sub_whose_wait_ends_before_its_pub_fires_still_hears_it(
    tmp_path, runner_bin, monkeypatch
):
    # The CLI path kills cefsubfile only once the pub that claimed it is
    # done, whatever its wait, so this sub still receives the publication.
    monkeypatch.setenv("FAKE_RUNNER_SUB", "on_pub")
    sub = {"host": 0, "uri": URI, "sub_opts": {"wait": 0.1}}
    pub = {"host": 2, "uri": URI, "pub_opts": {"lifetime": 2}}
    native, sink = _runner(tmp_path / "native", runner_bin)
    assert _run_sub_then_pub(native, sub, pub, gap=0.4) is True
    cli, cli_sink = _runner(tmp_path / "cli", fake=_CliNetwork())
    assert _run_sub_then_pub(cli, sub, pub, gap=0.4) is True

    records = {op: sink.of_type(op) for op in ("sub", "pub")}
    references = {op: cli_sink.of_type(op) for op in ("sub", "pub")}
    assert {op: [_judged(r) for r in rows] for op, rows in records.items()} == {
        op: [_judged(r) for r in rows] for op, rows in references.items()
    }
    assert [
        (r["success"], r["exit_code"]) for r in records["sub"] + records["pub"]
    ] == [
        (True, -15),
        (True, 0),
    ]


def _ended_ms(record, since_ms):
    """When a native sub ended, from the result line in its log, in ms after
    ``since_ms`` (epoch ms)."""
    result = json.loads(Path(record["log_file"]).read_text().splitlines()[0])
    return result["finished_at_ms"] - since_ms


def test_subs_listen_until_their_wait_is_over_claimed_or_not(
    tmp_path, runner_bin, monkeypatch
):
    monkeypatch.setenv("FAKE_RUNNER_SUB", "on_pub")
    runner, sink = _runner(tmp_path, runner_bin)
    runner.start()
    submitted_ms = time.time() * 1000
    runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.6}})
    runner.submit(
        "pubsub_sub", {"host": 1, "uri": "ccnx:/nobody", "sub_opts": {"wait": 0.4}}
    )
    time.sleep(0.1)
    # Done long before the claimed sub's wait is over.
    runner.submit("pubsub_pub", {"host": 2, "uri": URI})
    assert runner.wait_all(timeout=10) is True
    runner.stop()

    claimed, unclaimed = sorted(sink.of_type("sub"), key=lambda r: r["host"])
    assert (claimed["success"], claimed["exit_code"]) == (True, -15)
    assert (unclaimed["success"], unclaimed["exit_code"]) == (False, -15)
    assert _ended_ms(claimed, submitted_ms) >= 600
    assert _ended_ms(unclaimed, submitted_ms) >= 400


def test_a_sub_ended_at_the_wait_all_deadline_still_reports(tmp_path, runner_bin):
    # The CLI path records a cefsubfile it kills at the deadline once it has
    # exited; a native sub ended then is answered a moment later, and its
    # record comes from that answer, not from cancelling the runner.
    runner, sink = _runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 5}})
    assert runner.wait_all(timeout=0.3) is False
    runner.stop()

    (sub,) = sink.of_type("sub")
    assert (sub["success"], sub["exit_code"]) == (True, -15)
    log_lines = Path(sub["log_file"]).read_text().splitlines()
    assert json.loads(log_lines[0])["id"] == "event-1"


def test_pubs_claim_the_pending_subs_of_their_uri_on_either_path(
    tmp_path, runner_bin, requests_file
):
    fake = _CliNetwork()
    runner, sink = _runner(tmp_path, runner_bin, fake=fake)
    runner.start()
    # A cefsubfile (CLI-only option), claimed by a native pub.
    cli_sub = {"wait": 0.1, "td_valid_algo": "crc32c"}
    runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": cli_sub})
    time.sleep(0.2)
    runner.submit("pubsub_pub", {"host": 2, "uri": URI})
    # A native sub, claimed by a cefpubfile (CLI-only option).
    runner.submit(
        "pubsub_sub", {"host": 1, "uri": "ccnx:/b", "sub_opts": {"wait": 0.1}}
    )
    runner.submit(
        "pubsub_pub", {"host": 2, "uri": "ccnx:/b", "pub_opts": {"port_num": 1}}
    )
    assert runner.wait_all(timeout=10) is True
    # Nothing is left pending on URI for a later pub: max(30 s, 3 s) + 5 s.
    runner.submit("pubsub_pub", {"host": 2, "uri": URI})
    assert runner.wait_all(timeout=10) is True
    runner.stop()

    assert sorted((r["op_type"], r["host"]) for r in sink.records) == [
        ("pub", 2),
        ("pub", 2),
        ("pub", 2),
        ("sub", 0),
        ("sub", 1),
    ]
    assert [h.argv[0] for h in fake.waits].count("cefsubfile") == 1
    requests = _requests(requests_file)
    (native_sub,) = [r for r in requests if r["op"] == "sub"]
    assert [r["target"] for r in requests if r["op"] == "end"] == [native_sub["id"]]
    assert [r["deadline_ms"] for r in requests if r["op"] == "pub"][1] == 35000


def test_a_pub_planned_while_a_sub_is_being_sent_still_claims_it(
    tmp_path, runner_bin, requests_file, monkeypatch
):
    # A pub's grace ends on a timer thread, so it can be planned while the
    # scheduler is still sending a sub of its URI. The runner has that sub
    # already, as a cefsubfile has started before a CLI pub looks for it,
    # so the pub must claim it: its deadline then counts the sub's wait
    # (max(0.5 s, 3 s) + 5 s) instead of 30 s + 5 s for no sub at all.
    runner, _ = _runner(tmp_path, runner_bin)
    runner.start()
    send = NativeRunnerClient.submit
    pubs = []

    def submit(client, op):
        send(client, op)
        if op.request["op"] == "sub":
            pub = threading.Thread(
                target=runner.submit, args=("pubsub_pub", {"host": 2, "uri": URI})
            )
            pub.start()
            pub.join(0.3)
            pubs.append(pub)

    monkeypatch.setattr(NativeRunnerClient, "submit", submit)
    runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.5}})
    for pub in pubs:
        pub.join(5)
    assert runner.wait_all(timeout=10) is True
    runner.stop()

    requests = _requests(requests_file)
    (pub,) = [r for r in requests if r["op"] == "pub"]
    assert pub["deadline_ms"] == 8000
    assert [r["op"] for r in requests] == ["sub", "pub", "end"]


def _sub_pub_resub(runner):
    """A sub, its pub, then a second sub of the same host and URI after the
    pub delivered but while the first sub still listens, then wait_all."""
    runner.start()
    runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 1.0}})
    time.sleep(0.1)
    runner.submit("pubsub_pub", {"host": 2, "uri": URI})
    time.sleep(0.4)
    runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.1}})
    completed = runner.wait_all(timeout=10)
    runner.stop()
    return completed


def test_a_second_sub_of_one_out_dir_starts_once_the_first_is_recorded(
    tmp_path, runner_bin, monkeypatch
):
    # Both subs write one directory. On the CLI worker the pub that claimed
    # the first holds the worker until it has ended and recorded that sub,
    # so the second cefsubfile starts only then, on an emptied directory.
    monkeypatch.setenv("FAKE_RUNNER_SUB", "on_pub")
    native, sink = _runner(tmp_path / "native", runner_bin)
    assert _sub_pub_resub(native) is True
    cli, cli_sink = _runner(tmp_path / "cli", fake=_CliNetwork())
    assert _sub_pub_resub(cli) is True

    records = sink.of_type("sub")
    assert [_judged(r) for r in records] == [
        _judged(r) for r in cli_sink.of_type("sub")
    ]
    assert [(r["success"], r["exit_code"]) for r in records] == [
        (True, -15),
        (False, -15),
    ]


class _StuckGet(_CliNetwork):
    """A _CliNetwork whose cefgetfile runs until it is cancelled."""

    def run(self, node, argv, *, cancel_event=None, **kwargs):
        if "cefgetfile" in argv:
            cancel_event.wait()
            return CommandResult(returncode=-15, cancelled=True)
        return super().run(node, argv, cancel_event=cancel_event, **kwargs)


def _sub_then_stuck_pub(runner):
    """A cefsubfile, then a get that never ends and the sub's pub behind it
    on host 2, then a wait_all that gives up before the pub starts."""
    runner.start()
    # A CLI-only option keeps the sub a cefsubfile on either path.
    sub_opts = {"wait": 0.1, "td_valid_algo": "crc32c"}
    runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": sub_opts})
    time.sleep(0.3)
    runner.submit("get", {"host": 2, "uri": "ccnx:/other"})
    runner.submit("pubsub_pub", {"host": 2, "uri": URI})
    completed = runner.wait_all(timeout=1.0)
    runner.stop()
    return completed


def test_a_pub_dropped_unsent_leaves_its_subs_to_be_ended_and_recorded(
    tmp_path, runner_bin, monkeypatch
):
    # On the CLI worker a pub still queued when wait_all gives up never ran
    # and claimed nothing, so its sub is left over, killed and recorded. A
    # native pub still queued behind its host's cap is dropped unsent alike.
    monkeypatch.setenv("FAKE_RUNNER_MODE", "hang")
    monkeypatch.setattr(
        content_ops,
        "NativeRunnerClient",
        functools.partial(NativeRunnerClient, max_in_flight_per_host=1),
    )
    fake = _CliNetwork()
    native, sink = _runner(tmp_path / "native", runner_bin, fake=fake)
    assert _sub_then_stuck_pub(native) is False
    cli, cli_sink = _runner(tmp_path / "cli", fake=_StuckGet())
    assert _sub_then_stuck_pub(cli) is False

    records = sink.of_type("sub")
    assert [_judged(r) for r in records] == [
        _judged(r) for r in cli_sink.of_type("sub")
    ]
    assert [(r["success"], r["exit_code"]) for r in records] == [(False, -15)]
    assert [handle.argv[0] for handle in fake.waits] == ["cefsubfile"]


def test_two_subs_of_one_out_dir_no_pub_claimed_both_end_at_wait_all(
    tmp_path, runner_bin, monkeypatch
):
    # With no pub the CLI worker starts both cefsubfiles at once and wait_all
    # kills both. The runner takes the second only once the first is
    # recorded, so wait_all ends the first and then the second.
    monkeypatch.setenv("FAKE_RUNNER_SUB", "on_pub")
    subs = [
        ("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.2}}),
        ("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.1}}),
    ]
    native, sink = _runner(tmp_path / "native", runner_bin)
    assert _run(native, *subs) is True
    cli, cli_sink = _runner(tmp_path / "cli", fake=_CliNetwork())
    assert _run(cli, *subs) is True

    records = sink.of_type("sub")
    assert [_judged(r) for r in records] == [
        _judged(r) for r in cli_sink.of_type("sub")
    ]
    assert [(r["success"], r["exit_code"]) for r in records] == [
        (False, -15),
        (False, -15),
    ]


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


def test_a_sub_takes_no_slot_of_its_hosts_cap(
    tmp_path, runner_bin, journal, monkeypatch
):
    # A cefsubfile starts at once and listens until it is killed; a native
    # sub likewise neither waits for a slot nor holds one back from others.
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
    assert order == ["recv event-1", "recv event-2", "done event-2", "done event-1"]


def test_a_sub_submitted_after_the_runner_died_is_recorded_without_deadlock(
    tmp_path, runner_bin, monkeypatch
):
    """A sub sent to a runner that already exited is recorded inside its own
    submit, while that submit still holds the pending-subs lock; the record
    then looks for the next waiting sub under the same lock."""
    monkeypatch.setenv("FAKE_RUNNER_MODE", "crash")
    monkeypatch.setenv("FAKE_RUNNER_CRASH_AFTER", "1")
    runner, sink = _runner(tmp_path, runner_bin)
    runner.start()
    runner.submit("get", {"host": 1, "uri": "ccnx:/x"})
    give_up = time.monotonic() + 5
    while not sink.of_type("get") and time.monotonic() < give_up:
        time.sleep(0.01)
    done = threading.Event()

    def submit_sub():
        runner.submit("pubsub_sub", {"host": 0, "uri": URI, "sub_opts": {"wait": 0.1}})
        done.set()

    threading.Thread(target=submit_sub, daemon=True).start()
    assert done.wait(5), "submit of a sub to a dead runner deadlocked"
    assert runner.wait_all(timeout=5) is True
    runner.stop()
    assert [(r["success"], r["exit_code"]) for r in sink.of_type("sub")] == [
        (False, None)
    ]
