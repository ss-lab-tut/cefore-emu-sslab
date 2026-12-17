"""Content operation runner for timed put/get/pubsub/ccninfo events."""

import dataclasses
import itertools
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from mininet.log import info

import os

from ..core.artifacts import content_log_name, safe_uri_label
from ..core.ccninfo_parse import CcninfoReply
from ..core.events import content_event_types
from ..core.verdict import CcninfoVerdict, from_runtime_ccninfo
from .cefore import (
    CCNINFO_GUARD_TIMEOUT,
    run_ccninfo,
    run_cefgetfile,
    run_cefpubfile,
    run_cefputfile,
    start_cefsubfile,
)
from .command_runner import MininetCommandRunner
from .native_runner import (
    NATIVE_OP_DEADLINE_MS,
    NATIVE_OP_TYPES,
    NATIVE_SUB_DEADLINE_MS,
    NativeOp,
    NativeOutcome,
    NativeRunnerClient,
    build_request,
    cli_only_options,
    cli_result,
    op_log_text,
)
from .result_detect import (
    clear_sub_output_artifacts,
    detect_ccninfo_success,
    detect_get_success,
    detect_pub_success,
    detect_put_success,
    detect_sub_success,
)

# cefputfile settings a put event may leave out. Both the CLI path (_do_put)
# and the native runner path (_submit_native) fill them from this one table,
# so a put publishes the same file with the same lifetimes on either path.
PUT_DEFAULTS = {"file": "./sample-putfile", "expiry": 3000, "cache_time": 3000}


def with_put_defaults(event):
    """Return the put event with PUT_DEFAULTS filled in where it is silent."""
    return {**PUT_DEFAULTS, **event}


# The file a pubsub_pub publishes when the event names none, on both paths.
PUB_DEFAULT_FILE = "./sample-putfile"

# How long wait_all still waits, past its deadline, for subs it ended at that
# deadline to report. The runner answers an end line within milliseconds;
# the CLI path likewise records a cefsubfile it kills then only once it has
# exited, which _terminate_proc allows up to 2 s.
_END_REPORT_GRACE_S = 2.0

# The CLI tool each content op runs as; its name is also the op's log name
# (content_log_name), which the native path keeps for its records.
_LOG_COMMANDS = {
    "put": "cefputfile",
    "get": "cefgetfile",
    "pubsub_pub": "cefpubfile",
    "pubsub_sub": "cefsubfile",
    "ccninfo": "ccninfo",
}


@dataclass(frozen=True)
class _NativePlan:
    """What one op sends to ceforeemu-runner and how its outcome is recorded."""

    # The op's resolved paths for build_request (out_file, file, out_dir).
    paths: dict[str, str]
    # The runner's budget for the op, in seconds.
    deadline_s: float
    # Writes the op's results.json row from its outcome and the down_hosts
    # snapshot taken when the op was sent.
    record: Callable[[NativeOutcome, Any], None]
    # Directory holding the cefnetd.conf the op reads; None is the host's
    # own node directory.
    conf_dir: str | None = None
    # See NativeOp.exclusive.
    exclusive: str | None = None
    # See NativeOp.slot.
    slot: bool = True
    # Sends the op in place of a plain submit (a sub: see _native_sub).
    send: Callable[[NativeOp], None] | None = None
    # See NativeOp.on_drop.
    on_drop: Callable[[], None] | None = None


class ContentOperationRunner:
    """Execute timed content operations (put/get/pubsub_pub/pubsub_sub/ccninfo)
    in a background worker thread so the EventScheduler timer thread is never
    blocked.

    Pub/sub ordering:
      - pubsub_sub events spawn cefsubfile immediately and store the pending handle.
      - pubsub_pub events apply the startup grace delay, then claim every
        pending sub of the URI, run cefpubfile, then end each claimed sub
        (cefsubfile never ends on its own) once its wait is over, and record
        results via the ResultsSink. Subs no pub claimed end at wait_all
        (once their wait is over) or stop. A native sub is pending the same
        way and is ended at the same moments, with the runner's end line;
        one whose out_dir an earlier native sub still writes starts only
        once that sub is recorded (_native_sub).

    get events run cefgetfile and record results.
    put events run cefputfile and record a put Verdict row (exit code only).
    ccninfo events run ccninfo and record a CcninfoVerdict row.

    With ``native_runner`` set, ops skip the worker queue and go to the
    ceforeemu-runner process (native_runner.py) the moment they are
    submitted, unless they set an option only the CLI tool has. A pub still
    waits out the startup grace first, on a timer of its own instead of the
    worker. Their rows keep the CLI path's shape, paths and verdict rules.
    """

    _HANDLERS: dict[str, str] = {
        "put": "_do_put",
        "get": "_do_get",
        "pubsub_sub": "_do_pubsub_sub",
        "pubsub_pub": "_do_pubsub_pub",
        "ccninfo": "_do_ccninfo",
    }

    def __init__(
        self,
        net,
        run_dir,
        sink,
        flap_state,
        uri_publishers=None,
        startup_grace=1.0,
        pub_lifetime_by_uri=None,
        phase="event",
        runner=None,
        native_runner=None,
    ):
        self._net = net
        self._runner = runner or MininetCommandRunner(net)
        self._run_dir = Path(run_dir)
        self._sink = sink
        self._flap_state = flap_state
        self._uri_publishers = uri_publishers or {}
        self._startup_grace = float(startup_grace)
        self._pub_lifetime_by_uri = pub_lifetime_by_uri or {}
        self._phase = phase

        self._queue = queue.Queue()
        self._pending_subs = {}  # uri -> list of pending sub dicts
        # Re-entrant: a native sub sent to a runner that has already exited
        # is recorded inside its own submit, and that record starts the next
        # sub waiting for its out_dir, which takes this lock again.
        self._pending_subs_lock = threading.RLock()
        # out_dir -> native subs waiting for it, as (op id, start), oldest
        # first. A key is present while a native sub there is unrecorded
        # (see _native_sub). Guarded by _pending_subs_lock.
        self._busy_out_dirs: dict[str, deque[tuple[str, Callable[[], None]]]] = {}
        self._stop_event = threading.Event()
        self._cancel_event = threading.Event()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="ContentOpRunner"
        )
        # Opt-in (config key native_content_runner): content ops go to the
        # ceforeemu-runner process the moment they are submitted, so they
        # neither wait behind each other on the single CLI worker nor pay
        # the CLI tools' waits (cefgetfile/cefputfile's 1 s exit sleep, a
        # pub's whole publication, ccninfo's reply window). None keeps every
        # op on the CLI worker, exactly as before the runner existed.
        self._native = (
            NativeRunnerClient(
                str(native_runner),
                stderr_path=str(self._run_dir / f"{phase}_ceforeemu-runner.stderr.log"),
            )
            if native_runner
            else None
        )
        # Op ids for the runner. Pubs leaving their grace submit from timer
        # threads while the scheduler submits too; next() on a count is one
        # C call, so two threads never draw the same id.
        self._native_ids = itertools.count(1)
        # Native pubs still in their startup grace. wait_all() waits for
        # them, and _grace_over() submits under this lock so a cancel taken
        # under it stops every pub that has not been submitted yet.
        self._graced_pubs = 0
        self._grace_cond = threading.Condition()
        # Threads ending the subs a native pub claimed (_reap_in_background).
        # wait_all() and stop() wait for them: they record CLI subs.
        self._reapers = 0
        self._reap_cond = threading.Condition()

    def start(self):
        """Start the background worker thread (and the native runner, if set)."""
        if self._native is not None:
            self._native.start()
        self._thread.start()

    def submit(self, op_type, event):
        """Hand a content operation to its executor (non-blocking)."""
        if self._native is not None and op_type in NATIVE_OP_TYPES:
            cli_only = cli_only_options(op_type, event)
            if not cli_only:
                if op_type == "pubsub_pub" and self._startup_grace > 0:
                    self._submit_after_grace(event)
                else:
                    self._submit_native(op_type, event)
                return
            info(
                f"[content_runner] {op_type} h{event['host']} uri={event['uri']} "
                f"uses {', '.join(cli_only)}; running it on the CLI path\n"
            )
        self._queue.put((op_type, event))

    def wait_all(self, timeout=None):
        """Wait for queued and pending operations until a batch deadline."""
        deadline = time.monotonic() + timeout if timeout is not None else None
        reported_by = None if deadline is None else deadline + _END_REPORT_GRACE_S
        completed = True
        with self._queue.all_tasks_done:
            while self._queue.unfinished_tasks:
                if deadline is None:
                    self._queue.all_tasks_done.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    completed = False
                    break
                self._queue.all_tasks_done.wait(timeout=remaining)
        # Pubs in their grace are not in the client yet; wait for them to
        # be submitted before asking the client whether it is done.
        grace_left = None if deadline is None else max(0.0, deadline - time.monotonic())
        with self._grace_cond:
            if not self._grace_cond.wait_for(
                lambda: self._graced_pubs == 0, timeout=grace_left
            ):
                completed = False
        # No pub can claim a sub any more. The subs left over end once every
        # other op is done, as the CLI path waits for its leftovers last. A
        # sub waiting for its out_dir (_native_sub) starts once the sub ahead
        # of it is recorded and is then left over too, so this repeats until
        # no sub waits.
        reaped = False
        while True:
            with self._pending_subs_lock:
                leftovers = [
                    e for entries in self._pending_subs.values() for e in entries
                ]
                self._pending_subs.clear()
                waiting = frozenset(
                    op_id for subs in self._busy_out_dirs.values() for op_id, _ in subs
                )
            native_left = frozenset(e["op_id"] for e in leftovers if "op_id" in e)
            if self._native is not None and not self._native.wait(
                reported_by if reaped else deadline, native_left | waiting
            ):
                completed = False
            if not self._wait_for_reapers(deadline):
                completed = False
            if not completed:
                self._cancel_everything()
            self._reap_subs(leftovers, cap=deadline)
            reaped = reaped or bool(leftovers)
            if not waiting or not completed:
                break
        if self._native is not None and not self._native.wait(reported_by):
            completed = False
            self._cancel_everything()
        if reaped and deadline is not None and time.monotonic() >= deadline:
            completed = False
        return completed

    def _cancel_everything(self):
        """Drop what has not started and cancel what runs, on both paths."""
        self._cancel()
        self._discard_queued_items()
        if self._native is not None:
            # Same contract as the CLI worker: queued ops are dropped and
            # in-flight ones end recorded as cancelled.
            self._native.cancel()

    def _wait_for_reapers(self, deadline):
        """Wait until no claimed sub is left to end, or ``deadline`` passes."""
        left = None if deadline is None else max(0.0, deadline - time.monotonic())
        with self._reap_cond:
            return self._reap_cond.wait_for(lambda: self._reapers == 0, timeout=left)

    def stop(self):
        """Stop the worker thread."""
        self._cancel()
        self._stop_event.set()
        self._discard_queued_items()
        if self._native is not None:
            # Cancels native subs still in flight: they record themselves.
            self._native.close()
        self._queue.put(None)
        self._thread.join(timeout=15)
        # Cancelled, reapers stop waiting and record their CLI subs at once.
        self._wait_for_reapers(time.monotonic() + 15)
        with self._pending_subs_lock:
            leftovers = []
            for entries in self._pending_subs.values():
                leftovers.extend(entries)
            self._pending_subs.clear()
        self._reap_subs(leftovers, cap=time.monotonic())

    def _cancel(self):
        """Cancel every op still running or waiting, on either path.

        Set under the grace lock: a pub whose grace is over submits under
        that lock too, so once this returns no graced pub can still start.
        A native sub still waiting for its out_dir never started, like an op
        still queued on the CLI worker, so it is dropped the same way.
        """
        with self._grace_cond:
            self._cancel_event.set()
        with self._pending_subs_lock:
            dropped = sum(len(subs) for subs in self._busy_out_dirs.values())
            for subs in self._busy_out_dirs.values():
                subs.clear()
        if dropped:
            info(
                f"[content_runner] cancel: dropped {dropped} subs waiting for out_dir\n"
            )

    def _discard_queued_items(self):
        """Discard operations that have not started, maintaining queue accounting."""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return
            self._queue.task_done()
            if item is None:
                return

    def _run(self):
        while True:
            try:
                item = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if item is None:
                self._queue.task_done()
                break
            if self._cancel_event.is_set():
                self._queue.task_done()
                continue
            op_type, event = item
            try:
                self._dispatch(op_type, event)
            except Exception as exc:
                info(f"[content_runner] error handling {op_type}: {exc}\n")
            finally:
                self._queue.task_done()

    def _dispatch(self, op_type, event):
        handler_name = self._HANDLERS.get(op_type)
        if handler_name is None:
            info(f"[content_runner] unknown op_type: {op_type}\n")
            return
        getattr(self, handler_name)(event)

    def _log_path(self, cmd, host, uri):
        return self._run_dir / content_log_name(cmd, self._phase, host, uri)

    # ------------------------------------------------------------------
    # put
    # ------------------------------------------------------------------

    def _do_put(self, event):
        event = with_put_defaults(event)
        host = int(event["host"])
        uri = event["uri"]
        infile = event["file"]
        log_path = self._log_path("cefputfile", host, uri)
        down_hosts = self._flap_state.snapshot()
        info(f"[content_runner] put h{host} uri={uri}\n")
        exit_code = run_cefputfile(
            self._runner,
            host,
            uri,
            file_path=infile,
            rate=event.get("rate"),
            block_size=event.get("block_size"),
            expiry=event["expiry"],
            cache_time=event["cache_time"],
            valid_algo=event.get("valid_algo"),
            port_num=event.get("port_num"),
            log_name=str(log_path),
            cancel_event=self._cancel_event,
        )
        self._record_put(host, uri, log_path, exit_code, down_hosts)

    def _record_put(self, host, uri, log_path, exit_code, down_hosts):
        """Record a put row; shared by the CLI and native paths."""
        verdict = detect_put_success(exit_code)
        self._sink.record_content(
            "put",
            verdict,
            host=host,
            uri=uri,
            phase=self._phase,
            out_file=None,
            log_file=str(log_path),
            exit_code=exit_code,
            down_hosts=down_hosts,
            publisher_host=host,
        )

    # ------------------------------------------------------------------
    # get
    # ------------------------------------------------------------------

    def _get_out_path(self, host, uri):
        return self._run_dir / f"{self._phase}_recvfile_h{host}_{safe_uri_label(uri)}"

    def _do_get(self, event):
        host = int(event["host"])
        uri = event["uri"]
        out_path = self._get_out_path(host, uri)
        log_path = self._log_path("cefgetfile", host, uri)
        down_hosts = self._flap_state.snapshot()
        info(f"[content_runner] get h{host} uri={uri}\n")
        exit_code = run_cefgetfile(
            self._runner,
            host,
            uri,
            str(out_path),
            owner_only=event.get("owner_only", False),
            chunk=event.get("chunk"),
            pipeline=event.get("pipeline"),
            valid_algo=event.get("valid_algo"),
            port_num=event.get("port_num"),
            sg=event.get("sg"),
            log_name=str(log_path),
            cancel_event=self._cancel_event,
        )
        self._record_get(event, out_path, log_path, exit_code, down_hosts)

    def _record_get(self, event, out_path, log_path, exit_code, down_hosts):
        """Record a get row; shared by the CLI and native paths."""
        host = int(event["host"])
        uri = event["uri"]
        verdict = detect_get_success(log_path, out_path, exit_code)
        publisher_host = event.get("publisher_host") or self._uri_publishers.get(uri)
        self._sink.record_content(
            "get",
            verdict,
            host=host,
            uri=uri,
            phase=self._phase,
            out_file=str(out_path),
            log_file=str(log_path),
            exit_code=exit_code,
            down_hosts=down_hosts,
            publisher_host=publisher_host,
        )

    # ------------------------------------------------------------------
    # every op on the native runner
    # ------------------------------------------------------------------

    def _submit_native(self, op_type, event):
        """Send an op to ceforeemu-runner; its outcome records the row.

        Records keep the CLI path's shape and paths: the same out_file and
        log_file names, the same Verdict rules applied to the CommandResult
        the CLI run would have given (native_runner.cli_result; see
        native_runner.op_log_text for what the log file holds), and
        down_hosts snapshotted when the op starts. For the runner that is
        when the request is sent, which can be later than now: an op waits
        in the client while its host is at the in-flight cap or another get
        writes its out_file.
        """
        host = int(event["host"])
        uri = event["uri"]
        log_path = self._log_path(_LOG_COMMANDS[op_type], host, uri)
        plan = getattr(self, self._NATIVE_PLANS[op_type])(event, host, uri, log_path)
        # 2026-12-08 review fix: taken at submit, the snapshot missed hosts
        # that went down while the op waited in the client's queue.
        sent_down_hosts: list = []

        def mark_sent() -> None:
            sent_down_hosts.append(self._flap_state.snapshot())

        op_id = f"{self._phase}-{next(self._native_ids)}"
        request = build_request(
            op_type,
            with_put_defaults(event) if op_type == "put" else event,
            op_id=op_id,
            # conf_dir must be absolute: the runner resolves it against its
            # own cwd, and a wrong dir would reach the wrong cefnetd.
            conf_dir=plan.conf_dir or os.path.abspath(f"h{host}"),
            deadline_ms=round(plan.deadline_s * 1000),
            **plan.paths,
        )

        def record(outcome: NativeOutcome) -> None:
            # An op that failed before it was ever sent (the runner was
            # already gone) never started; its end is the closest moment.
            down_hosts = (
                sent_down_hosts[0] if sent_down_hosts else self._flap_state.snapshot()
            )
            log_path.write_text(op_log_text(op_type, outcome), encoding="utf-8")
            plan.record(outcome, down_hosts)

        info(
            f"[content_runner] {op_type} h{host} uri={uri} -> ceforeemu-runner {op_id}\n"
        )
        op = NativeOp(
            op_id=op_id,
            host=host,
            request=request,
            on_outcome=record,
            on_send=mark_sent,
            exclusive=plan.exclusive,
            slot=plan.slot,
            on_drop=plan.on_drop,
        )
        (plan.send or self._native.submit)(op)

    def _native_get(self, event, host, uri, log_path):
        """Plan a get: the CLI path's out_file, held one get at a time."""
        out_path = self._get_out_path(host, uri)
        out_file = str(out_path.resolve())

        def record(outcome, down_hosts):
            exit_code = cli_result("get", outcome).returncode
            self._record_get(event, out_path, log_path, exit_code, down_hosts)

        return _NativePlan(
            paths={"out_file": out_file},
            deadline_s=NATIVE_OP_DEADLINE_MS / 1000,
            record=record,
            exclusive=out_file,
        )

    def _native_put(self, event, host, uri, log_path):
        """Plan a put of the file the CLI path would publish."""

        def record(outcome, down_hosts):
            exit_code = cli_result("put", outcome).returncode
            self._record_put(host, uri, log_path, exit_code, down_hosts)

        return _NativePlan(
            # Relative put files resolve against CeforeEmu's cwd, the same
            # cwd a host's cefputfile runs in; the runner's cwd could differ.
            paths={"file": os.path.abspath(with_put_defaults(event)["file"])},
            deadline_s=NATIVE_OP_DEADLINE_MS / 1000,
            record=record,
        )

    def _native_sub(self, event, host, uri, log_path):
        """Plan a sub that listens until the CLI path would kill its cefsubfile.

        cefsubfile never ends on its own; a pub that claims it ends it once
        that pub is done and the sub's wait is over, else wait_all or stop
        does (_reap_subs). So the runner gets a deadline no run reaches, and
        the sub waits in _pending_subs like a CLI one, with the deadline its
        wait gives it, until something ends it with the runner's end line.

        It is sent at once and takes no slot of its host's in-flight cap: a
        cefsubfile starts at once too, and a sub held back would miss what
        is published meanwhile, while a sub that lives until its pub or
        wait_all would hold back every get behind it. cefnetd keeps 64 app
        faces, so more than ~30 subs listening on one host at once can leave
        a native get without a face where the CLI path's one worker would not.

        Two subs of one URI on one host share one out_dir, and the runner
        refuses a sub while another still writes its out_dir. So a sub that
        finds an earlier native sub there unrecorded waits until that one is
        recorded, then starts on an emptied directory, its wait counted from
        then. The CLI worker starts it at that moment too when a pub claimed
        the earlier sub, as that pub holds the worker until it has ended and
        recorded it; with no such pub the CLI worker starts both at once.
        """
        wait_sec = self._sub_wait(event)
        output_dir = self._sub_dir_path(host, uri)
        out_dir = str(output_dir.resolve())

        def start(op):
            # _pending_subs_lock is held, and out_dir is this sub's.
            try:
                self._sub_output_dir(host, uri)
            except OSError as exc:
                # Never sent, it never records: out_dir goes to the next sub.
                info(f"[content_runner] pubsub_sub h{host} uri={uri}: {exc!r}\n")
                self._start_next_sub(out_dir)
                return
            # Taken just before the request is sent, as the CLI path stamps
            # cefsubfile's start.
            deadline = time.monotonic() + wait_sec
            # 2026-12-17 fix: a pub planned on its grace timer's thread
            # between a sub's submit and its parking missed a sub the runner
            # already had, where a CLI pub always finds a started cefsubfile.
            # Submitting and parking under one lock closes that gap.
            self._native.submit(op)
            # After the submit, so an end never precedes the request; the
            # CLI path likewise parks cefsubfile only once it has started.
            self._pending_subs.setdefault(uri, []).append(
                {"op": event, "op_id": op.op_id, "deadline": deadline}
            )

        def send(op):
            recorded = op.on_outcome

            def on_outcome(outcome):
                # Whatever the record did, this sub no longer writes out_dir.
                try:
                    recorded(outcome)
                finally:
                    self._start_next_sub(out_dir)

            op = dataclasses.replace(op, on_outcome=on_outcome)
            with self._pending_subs_lock:
                waiting = self._busy_out_dirs.get(out_dir)
                if waiting is not None:
                    waiting.append((op.op_id, lambda: start(op)))
                    return
                self._busy_out_dirs[out_dir] = deque()
                start(op)

        def record(outcome, down_hosts):
            item = {
                "op": event,
                "output_dir": output_dir,
                "log_path": log_path,
                "down_hosts": down_hosts,
            }
            self.record_sub_result(item, cli_result("pubsub_sub", outcome))

        return _NativePlan(
            paths={"out_dir": out_dir},
            deadline_s=NATIVE_SUB_DEADLINE_MS / 1000,
            record=record,
            slot=False,
            send=send,
        )

    def _start_next_sub(self, out_dir):
        """Start the oldest native sub waiting for ``out_dir`` now that the
        sub ahead of it is recorded, or mark ``out_dir`` free."""
        with self._pending_subs_lock:
            waiting = self._busy_out_dirs[out_dir]
            if waiting:
                _, start = waiting.popleft()
                start()
            else:
                del self._busy_out_dirs[out_dir]

    def _native_pub(self, event, host, uri, log_path):
        """Plan a pub with the deadline a cefpubfile run would get now.

        It claims every sub pending on the URI, on either path, as a CLI pub
        does, and ends them once it is recorded (_reap_in_background). A
        cancel that drops it unsent hands them back: a CLI pub that never ran
        claimed nothing, so its subs end with the leftovers at stop.
        """
        pub_opts = event.get("pub_opts", {}) or {}
        with self._pending_subs_lock:
            sub_entries = self._pending_subs.pop(uri, [])

        def record(outcome, _sent_down_hosts):
            self._record_pub(host, uri, log_path, cli_result("pubsub_pub", outcome))
            self._reap_in_background(sub_entries)

        def unclaim():
            with self._pending_subs_lock:
                self._pending_subs[uri] = sub_entries + self._pending_subs.get(uri, [])

        return _NativePlan(
            paths={"file": os.path.abspath(event.get("file", PUB_DEFAULT_FILE))},
            deadline_s=self._pub_deadline(
                [e["deadline"] for e in sub_entries], pub_opts
            ),
            record=record,
            on_drop=unclaim,
        )

    def _native_ccninfo(self, event, host, uri, log_path):
        """Plan a ccninfo that reads the cefnetd.conf the ccninfo CLI reads."""

        def record(outcome, down_hosts):
            self._record_ccninfo(
                event, log_path, down_hosts, lambda: cli_result("ccninfo", outcome)
            )

        return _NativePlan(
            paths={},
            deadline_s=CCNINFO_GUARD_TIMEOUT,
            record=record,
            # ccninfo reads NODE_NAME and CCNINFO_REPLY_TIMEOUT from the
            # .cefore_env mirror provision_node_dirs writes (see _do_ccninfo);
            # the runner reads both from conf_dir, so give it the same file.
            conf_dir=os.path.abspath(f"./h{host}/.cefore_env/cefore"),
        )

    _NATIVE_PLANS: dict[str, str] = {
        "put": "_native_put",
        "get": "_native_get",
        "pubsub_sub": "_native_sub",
        "pubsub_pub": "_native_pub",
        "ccninfo": "_native_ccninfo",
    }

    def _submit_after_grace(self, event):
        """Submit a native pub once the startup grace has passed.

        The grace gives the URI's subscribers time to register, as on the
        CLI path, but runs on a timer of its own: the CLI worker sleeps
        through it, holding every op queued behind the pub.
        """
        info(
            f"[content_runner] pubsub_pub grace {self._startup_grace:.1f}s "
            f"h{int(event['host'])} uri={event['uri']}\n"
        )
        with self._grace_cond:
            self._graced_pubs += 1
        timer = threading.Timer(self._startup_grace, self._grace_over, args=(event,))
        timer.daemon = True
        timer.start()

    def _grace_over(self, event):
        """Timer thread: submit the pub unless the runner was cancelled."""
        with self._grace_cond:
            try:
                if not self._cancel_event.is_set():
                    self._submit_native("pubsub_pub", event)
            except Exception as exc:
                info(f"[content_runner] error submitting pubsub_pub: {exc}\n")
            finally:
                self._graced_pubs -= 1
                self._grace_cond.notify_all()

    # ------------------------------------------------------------------
    # pubsub_sub
    # ------------------------------------------------------------------

    def _sub_wait(self, event):
        """Seconds a sub listens at least: sub_opts.wait, else the URI's pub
        lifetime plus 5 s, else 30 s. Both paths end the sub only once this
        has passed and the pub that claimed it is done (wait_all or stop
        when none did), so it can listen far longer (_reap_subs)."""
        sub_opts = event.get("sub_opts", {}) or {}
        if sub_opts.get("wait") is not None:
            return float(sub_opts["wait"])
        if event["uri"] in self._pub_lifetime_by_uri:
            return float(self._pub_lifetime_by_uri[event["uri"]]) + 5.0
        return 30.0

    def _sub_dir_path(self, host, uri):
        """The directory a sub of ``uri`` on ``host`` writes, on both paths."""
        return self._run_dir / f"{self._phase}_recvdir_h{host}_{safe_uri_label(uri)}"

    def _sub_output_dir(self, host, uri):
        """Create the sub's output directory, emptied of earlier sessions."""
        output_dir = self._sub_dir_path(host, uri)
        output_dir.mkdir(parents=True, exist_ok=True)
        removed = clear_sub_output_artifacts(output_dir)
        if removed:
            info(
                f"[content_runner] cleared {removed} stale pubsub artifacts from {output_dir}\n"
            )
        return output_dir

    def _do_pubsub_sub(self, event):
        host = int(event["host"])
        uri = event["uri"]
        sub_opts = event.get("sub_opts", {}) or {}
        wait_sec = self._sub_wait(event)
        output_dir = self._sub_output_dir(host, uri)
        log_path = self._log_path("cefsubfile", host, uri)
        down_hosts = self._flap_state.snapshot()
        started_at = time.monotonic()
        handle = start_cefsubfile(
            self._runner,
            host,
            uri,
            output_path=str(output_dir),
            pipeline=sub_opts.get("pipeline"),
            ri_valid_algo=sub_opts.get("ri_valid_algo"),
            td_valid_algo=sub_opts.get("td_valid_algo"),
            port_num=sub_opts.get("port_num"),
            log_name=str(log_path),
        )
        deadline = started_at + wait_sec
        info(
            f"[content_runner] pubsub_sub h{host} uri={uri} "
            f"wait={wait_sec:.1f}s deadline={deadline:.1f}\n"
        )
        entry = {
            "op": event,
            "handle": handle,
            "output_dir": output_dir,
            "log_path": log_path,
            "down_hosts": down_hosts,
            "deadline": deadline,
        }
        with self._pending_subs_lock:
            if uri not in self._pending_subs:
                self._pending_subs[uri] = []
            self._pending_subs[uri].append(entry)

    # ------------------------------------------------------------------
    # pubsub_pub
    # ------------------------------------------------------------------

    def _do_pubsub_pub(self, event):
        host = int(event["host"])
        uri = event["uri"]
        pub_opts = event.get("pub_opts", {}) or {}
        infile = event.get("file", PUB_DEFAULT_FILE)
        log_path = self._log_path("cefpubfile", host, uri)

        if self._startup_grace > 0:
            info(
                f"[content_runner] pubsub_pub grace {self._startup_grace:.1f}s h{host} uri={uri}\n"
            )
            if self._cancel_event.wait(self._startup_grace):
                return

        # Compute publisher deadline based on pending subscriber waits.
        with self._pending_subs_lock:
            sub_entries = list(self._pending_subs.pop(uri, []))
        pub_deadline = self._pub_deadline(
            [e["deadline"] for e in sub_entries], pub_opts
        )

        info(
            f"[content_runner] pubsub_pub h{host} uri={uri} deadline={pub_deadline:.1f}s\n"
        )
        handle = run_cefpubfile(
            self._runner,
            host,
            uri,
            file_path=infile,
            rate=pub_opts.get("rate"),
            block_size=pub_opts.get("block_size"),
            expiry=pub_opts.get("expiry"),
            cache_time=pub_opts.get("cache_time"),
            lifetime=pub_opts.get("lifetime"),
            retry_limit=pub_opts.get("retry_limit"),
            target=pub_opts.get("target"),
            ti_valid_algo=pub_opts.get("ti_valid_algo"),
            rd_valid_algo=pub_opts.get("rd_valid_algo"),
            port_num=pub_opts.get("port_num"),
            log_name=str(log_path),
        )
        pub_result = self._runner.wait(
            handle,
            deadline=time.monotonic() + pub_deadline,
            cancel_event=self._cancel_event,
        )
        if pub_result.timed_out or pub_result.cancelled:
            info(
                f"[WARN] content_runner: cefpubfile h{host} uri={uri} exceeded "
                f"{pub_deadline:.1f}s or was cancelled; terminated\n"
            )
        else:
            info(
                f"[content_runner] cefpubfile h{host} uri={uri} "
                f"exit_code={pub_result.returncode}\n"
            )

        # Record pub completion before waiting on subscribers
        self._record_pub(host, uri, log_path, pub_result)
        self._reap_subs(sub_entries)

    def _reap_subs(self, entries, cap=None):
        """End each pending sub in turn, as the CLI path kills cefsubfile.

        Each ends at its own deadline (``cap`` if earlier), or at once if
        that has passed, including while an earlier entry was waited for. A
        CLI sub is waited for and recorded here; a native sub gets the
        runner's end line, and its result records it. Once cancelled, CLI
        subs return cancelled at once and native ones are left to the
        client's cancel, which records them.
        """
        for item in entries:
            deadline = item["deadline"] if cap is None else min(item["deadline"], cap)
            if "op_id" in item:
                remaining = max(0.0, deadline - time.monotonic())
                if not self._cancel_event.wait(remaining):
                    self._native.end(item["op_id"])
                continue
            result = self._runner.wait(
                item["handle"], deadline=deadline, cancel_event=self._cancel_event
            )
            artifacts = (
                sorted(item["output_dir"].glob("RNP0x*.out"))
                if item["output_dir"].is_dir()
                else []
            )
            non_empty = [p for p in artifacts if p.stat().st_size > 0]
            info(
                f"[content_runner] cefsubfile h{int(item['op']['host'])} "
                f"uri={item['op']['uri']} exit_code={result.returncode} "
                f"artifacts={len(non_empty)}\n"
            )
            self.record_sub_result(item, result)

    def _reap_in_background(self, entries):
        """End the subs a native pub claimed, off the client's reader thread,
        which must not sleep through their waits."""
        if not entries:
            return
        with self._reap_cond:
            self._reapers += 1

        def run():
            try:
                self._reap_subs(entries)
            except Exception as exc:
                info(f"[content_runner] error ending claimed subs: {exc!r}\n")
            finally:
                with self._reap_cond:
                    self._reapers -= 1
                    self._reap_cond.notify_all()

        threading.Thread(target=run, daemon=True, name="SubReaper").start()

    def _pub_deadline(self, sub_deadlines, pub_opts):
        """Seconds a pub may run: until the latest waiting sub's deadline
        (30 s with none) or its Trigger Interest lifetime, whichever is
        longer, plus 5 s."""
        if sub_deadlines:
            remaining_sub_wait = max(0.0, max(sub_deadlines) - time.monotonic())
        else:
            remaining_sub_wait = 30.0
        lifetime_sec = float(pub_opts.get("lifetime", 3))
        return max(remaining_sub_wait, lifetime_sec) + 5.0

    def _record_pub(self, host, uri, log_path, result):
        """Record a pub row; shared by the CLI and native paths.

        down_hosts is taken now, when the pub has ended, not when it started.
        """
        pub_verdict = detect_pub_success(
            result.returncode, result.timed_out or result.cancelled
        )
        self._sink.record_content(
            "pub",
            pub_verdict,
            host=host,
            uri=uri,
            phase=self._phase,
            out_file=None,
            log_file=str(log_path),
            exit_code=result.returncode,
            down_hosts=self._flap_state.snapshot(),
            publisher_host=host,
        )

    # ------------------------------------------------------------------
    # ccninfo
    # ------------------------------------------------------------------

    def _do_ccninfo(self, event):
        """Execute a ccninfo query and record the result."""
        host = int(event["host"])
        uri = event["uri"]
        log_path = self._log_path("ccninfo", host, uri)
        down_hosts = self._flap_state.snapshot()

        # The .cefore_env directory is provisioned by provision_node_dirs under
        # the node's working directory — always CWD-relative, not under run_dir
        # (which holds log/artifact output).
        cefore_env_dir = os.path.abspath(f"./h{host}/.cefore_env")

        info(f"[content_runner] ccninfo h{host} uri={uri}\n")

        def run():
            return run_ccninfo(
                self._runner,
                host,
                uri,
                log_name=str(log_path),
                cache_info=event.get("cache_info", False),
                owner_only=event.get("owner_only", False),
                hop_count=event.get("hop_count"),
                skip_hop=event.get("skip_hop"),
                valid_algo=event.get("valid_algo"),
                cancel_event=self._cancel_event,
                cefore_env_dir=cefore_env_dir,
            )

        self._record_ccninfo(event, log_path, down_hosts, run)

    def _record_ccninfo(self, event, log_path, down_hosts, command):
        """Judge a ccninfo run from its log and record it; shared by the CLI
        and native paths. ``command`` runs the query (or, natively, hands
        back its already-mapped result) and returns its CommandResult.

        EVERY-DISPATCH-ONE-RECORD contract: wrap only execution+detection in
        try/except; on exception normalize to a failure verdict and fall through
        to the SINGLE record_ccninfo call site. ResultsSink._append appends
        before invoking subscribers — a second record from an except path would
        double-record.
        """
        host = int(event["host"])
        uri = event["uri"]

        # Normalize expected_route list→tuple at the event boundary so both
        # detect and record receive the correct type.
        expected_responder = event.get("expected_responder")
        raw_route = event.get("expected_route")
        expected_route = tuple(raw_route) if raw_route is not None else None

        # Execution+detection in one try block; failure normalizes below.
        verdict: CcninfoVerdict
        reply: CcninfoReply
        try:
            cmd_result = command()
            verdict, reply = detect_ccninfo_success(
                log_path, cmd_result, expected_responder, expected_route,
            )
        except Exception as exc:
            info(f"[content_runner] ccninfo h{host} exception: {exc}\n")
            # Normalize to failure via the verdict factory so expectations
            # produce matched=False (known failure), not matched=None
            # (assertion-absent). The tri-state contract reserves None for
            # "no expectation was set."
            verdict = from_runtime_ccninfo(
                None, False, False, False, None, (),
                expected_responder, expected_route,
            )
            reply = CcninfoReply(
                reply_received=False,
                responder=None,
                result=None,
                rtt_ms=None,
                route=(),
                cache_lines=(),
            )

        # Single record call site — never duplicated by the except path.
        self._sink.record_ccninfo(
            verdict,
            reply,
            host=host,
            uri=uri,
            phase=self._phase,
            log_file=str(log_path),
            down_hosts=down_hosts,
            expected_responder=expected_responder,
            expected_route=expected_route,
        )

    def record_sub_result(self, item, result):
        """Record a cefsubfile result via the ResultsSink."""
        op = item["op"]
        host = int(op["host"])
        uri = op["uri"]
        verdict = detect_sub_success(result, item["output_dir"], item["log_path"])
        out_file = verdict.artifact_path or str(item["output_dir"])
        publisher_host = op.get("publisher_host") or self._uri_publishers.get(uri)
        self._sink.record_content(
            "sub",
            verdict,
            host=host,
            uri=uri,
            phase=self._phase,
            out_file=out_file,
            log_file=str(item["log_path"]),
            exit_code=result.returncode,
            down_hosts=item["down_hosts"],
            publisher_host=publisher_host,
        )


# Keep the runtime dispatch table locked to the EventSchema-derived content set.
# If EVENT_SCHEMA gains or loses a content operation, importing this module should
# fail loudly instead of letting scheduler/content dispatch drift apart.
assert set(ContentOperationRunner._HANDLERS) == content_event_types(), (
    "ContentOperationRunner._HANDLERS must match content_event_types() -- "
    "update _HANDLERS when EVENT_SCHEMA changes"
)
