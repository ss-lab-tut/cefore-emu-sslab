"""Client for ``ceforeemu-runner``: timed get/put ops without the CLI's 1 s tail.

Cefore 0.12.0's ``cefgetfile`` and ``cefputfile`` each ``usleep(1s)`` before
they exit, and the ContentOperationRunner runs CLI ops one at a time on one
worker thread, so ops scheduled for the same instant start seconds late. The
native runner (the ferrocef repo's ``ceforeemu-runner``) is one long-lived
root-namespace process that opens a libcefore face per op and answers one JSON
line per request, so an op starts within milliseconds of being submitted.

Wire contract (ferrocef README, "M1: ceforeemu-runner"):

* stdin, one request per line: ``{id, op, node, conf_dir, uri, deadline_ms}``
  plus ``out_file, chunk, pipeline`` (get) or ``file, rate, block_size,
  expiry, cache_time`` (put). Unknown fields are rejected, not ignored.
* stdout, one result per line, in completion order: ``{id, op, node, uri, ok,
  received_at_ms, started_at_ms, finished_at_ms, chunks, bytes, error}``.
* stdin EOF: the runner finishes in-flight ops, then exits 0.
  SIGTERM: it drops in-flight ops and exits 1.

This module owns only the protocol and the process. Turning an outcome into a
results.json record stays in content_ops.py, next to the CLI path's records.
"""

from __future__ import annotations

import enum
import json
import os
import re
import select
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from mininet.log import info

from ..core.verdict import COMPLETED_MARKER
from .command_runner import PipedProcess

# Ops the runner implements. pubsub_pub/pubsub_sub/ccninfo stay on the CLI
# worker: the runner has no pub/sub or ccninfo support (ferrocef M1 scope).
NATIVE_OP_TYPES = frozenset({"get", "put"})

# Event options whose CLI flag the runner does not implement. The runner
# rejects unknown request fields on purpose (running without the flag's effect
# would silently change what the op means), so an event that sets one of these
# keeps its exact CLI meaning by falling back to the CLI worker instead.
_CLI_ONLY_OPTIONS = {
    "get": ("owner_only", "valid_algo", "port_num", "sg"),
    "put": ("valid_algo", "port_num"),
}

# Request fields the runner deserializes as i64 (ferrocef PutWire/GetWire).
# serde rejects any JSON float there, even an integral one, and json.dumps
# writes Python's 3000.0 as a float; YAML gives 3000.0 for "3000.0", and the
# validator accepts any number >= 1 for put's expiry/cache_time.
_INTEGER_FIELDS = ("chunk", "pipeline", "block_size", "expiry", "cache_time")

# cefnetd 0.12.0 accepts at most 64 app faces per host; about 200 concurrent
# gets to one host measured ~95 "Connection reset" (2026-12-08). 32 keeps a
# wide margin for the faces the CLI path still opens on the same host
# (cefsubfile/cefpubfile/ccninfo events, monitoring's cefstatus polls).
MAX_IN_FLIGHT_PER_HOST = 32

# Time budget the runner enforces per op (deadline_ms), counted from when it
# reads the request. The CLI path set no Python-side bound and let cefgetfile
# give up on its own; the runner requires a positive budget, and 60 s covers
# CeforeEmu's small put files at the slowest configured rates.
NATIVE_OP_DEADLINE_MS = 60_000

# Extra time after an op's deadline_ms before Python stops waiting for its
# result line. The runner answers every request by its deadline, so an op
# still silent after this was lost (a cut or malformed result line); failing
# it keeps a bad line from hanging wait_all() forever.
RESULT_GRACE_S = 5.0

# How often the reader thread wakes without input to look for lost ops.
_WATCHDOG_TICK_S = 0.2

# Grace for a clean stdin-EOF exit before close() falls back to SIGTERM.
_CLOSE_TIMEOUT_S = 5.0

LOG_PREFIX = "[ceforeemu-runner]"


@dataclass(frozen=True)
class NativeOutcome:
    """What became of one op: the runner's result, or why none came.

    ``exit_code`` stands in for the CLI exit status so the Verdict rules read
    the same way for both paths: 0 for ``ok: true``, 1 for a result with
    ``ok: false``, ``-SIGTERM`` when the op was cancelled (exactly what a CLI
    op terminated by cancel_event reports), and ``None`` when no result and no
    cancellation explains the end (runner crash, lost line): there is no exit
    status to report, and ``None`` never counts as success.
    """

    ok: bool
    exit_code: int | None
    # The runner's own result line, or a one-line reason no result came.
    detail: str


@dataclass(frozen=True)
class NativeOp:
    """One request for the runner and the callback that records its outcome."""

    op_id: str
    host: int
    request: dict[str, Any]
    on_outcome: Callable[[NativeOutcome], None]
    # Ops that share this key never run at the same time: the next one is
    # sent only after the previous one's on_outcome has returned. A get's key
    # is its out_file: repeated gets of one URI on one host write the same
    # path (the CLI path's naming, kept for records), the runner fails a get
    # whose out_file another get in flight still writes, and it deletes the
    # file a finished get left there as soon as the next get starts.
    exclusive: str | None = None
    # Called once, with the client's lock held, when the request is handed
    # to the runner: the moment the op starts, as a CLI op starts when its
    # process spawns. Must be quick and must not call back into the client.
    on_send: Callable[[], None] | None = None

    @property
    def deadline_s(self) -> float:
        """The runner's per-op budget in seconds, for the lost-op watchdog."""
        return self.request["deadline_ms"] / 1000.0


def cli_only_options(op_type: str, event: dict) -> list[str]:
    """Return the event's options that only the CLI path can honor: flags
    the runner has no field for."""
    return [
        key
        for key in _CLI_ONLY_OPTIONS.get(op_type, ())
        if event.get(key) not in (None, False)
    ]


_LEADING_INT = re.compile(r"\s*[+-]?\d+")


def _atoi(value: float) -> int:
    """What C's atoi makes of str(value): its leading integer, else 0."""
    match = _LEADING_INT.match(str(value))
    return int(match.group()) if match else 0


def _wire_value(key: str, value: Any) -> Any:
    """Send a float in an i64 field as the integer the CLI tool would read.

    The CLI path passes every option as str(value), and the Cefore tools read
    whole-number flags with atoi, so "3000.0" means 3000 and "10.5" means 10
    there. The runner refuses a float in these fields, so the client sends
    that integer. 2026-12-17 fix: a fractional put expiry/cache_time used to
    stay on the CLI path, on the belief that the runner could not mean the
    same thing; cefputfile truncates it too, so both paths now send 10.
    """
    if key in _INTEGER_FIELDS and isinstance(value, float):
        return _atoi(value)
    return value


def build_request(
    op_type: str,
    event: dict,
    *,
    op_id: str,
    conf_dir: str,
    out_file: str | None = None,
) -> dict[str, Any]:
    """Build one wire request for a get/put event.

    Optional fields are omitted when the event leaves them unset, so the
    runner applies cefgetfile/cefputfile's own defaults, as the CLI path does
    by omitting the flag. A put event must already carry its file and the
    lifetimes CeforeEmu sets itself (content_ops.with_put_defaults), so the
    two paths share one source for those defaults.
    """
    host = int(event["host"])
    request: dict[str, Any] = {
        "id": op_id,
        "op": op_type,
        "node": f"h{host}",
        "conf_dir": conf_dir,
        "uri": event["uri"],
        "deadline_ms": NATIVE_OP_DEADLINE_MS,
    }
    if op_type == "get":
        if out_file is None:
            raise ValueError("a get request needs out_file")
        request["out_file"] = out_file
        optional = {"chunk": event.get("chunk"), "pipeline": event.get("pipeline")}
    elif op_type == "put":
        # Relative put files resolve against CeforeEmu's cwd, the same cwd a
        # Mininet host's cefputfile runs in; the runner's cwd could differ.
        request["file"] = os.path.abspath(event["file"])
        optional = {
            "rate": event.get("rate"),
            "block_size": event.get("block_size"),
            "expiry": event.get("expiry"),
            "cache_time": event.get("cache_time"),
        }
    else:
        raise ValueError(f"ceforeemu-runner does not run {op_type!r} ops")
    request.update(
        {
            key: _wire_value(key, value)
            for key, value in optional.items()
            if value is not None
        }
    )
    return request


def outcome_from_result(result: dict[str, Any], line: str) -> NativeOutcome:
    """Map one runner result onto an outcome, keeping its line verbatim."""
    ok = result.get("ok") is True
    return NativeOutcome(ok=ok, exit_code=0 if ok else 1, detail=line)


def cancelled_outcome(reason: str) -> NativeOutcome:
    """Outcome of an in-flight op that cancel() cut short.

    exit_code is -SIGTERM because that is what a CLI op killed by
    cancel_event reports, so both paths' records read the same.
    """
    return NativeOutcome(
        ok=False, exit_code=-signal.SIGTERM, detail=f"{LOG_PREFIX} cancelled: {reason}"
    )


def lost_outcome(reason: str) -> NativeOutcome:
    """Outcome of an op whose result never came and that nobody cancelled.

    exit_code is None: no process exit status exists to report (runner
    crash, lost line, unreadable output), and None never counts as success.
    """
    return NativeOutcome(
        ok=False, exit_code=None, detail=f"{LOG_PREFIX} no result: {reason}"
    )


def op_log_text(op_type: str, outcome: NativeOutcome) -> str:
    """Text for the op's log file, where the CLI path keeps cefgetfile output.

    The runner's result line is the evidence. A get the runner reports ok
    also gets cefgetfile's completion line: ``ok`` means every chunk arrived
    and the file was renamed onto out_file, the same fact cefgetfile states
    with COMPLETED_MARKER. Writing it lets both judges, detect_get_success
    and the log-only ``ceforeemu-log`` pipeline, read a runner get the way
    they read a cefgetfile run, with the prefix saying who wrote the line.
    A failed get gets no marker, so both judges see it as failed.

    A put gets no marker. ``ceforeemu-log`` counts a put as published only
    when it finds a ``[cefputfile] <field> = <value>`` line, and only
    cefputfile writes those; a runner line under that prefix would claim
    cefputfile wrote it. So ``ceforeemu-log`` reads every runner put as
    failed (README notes this); results.json judges puts by exit_code.
    """
    text = outcome.detail + "\n"
    if op_type == "get" and outcome.ok:
        text += f"{LOG_PREFIX} {COMPLETED_MARKER}\n"
    return text


class _State(enum.Enum):
    """Lifecycle of the runner process as the client sees it."""

    NEW = "new"
    RUNNING = "running"
    # cancel() sent SIGTERM; in-flight ops end as cancelled, new ones drop.
    CANCELLED = "cancelled"
    # The process is gone without a cancel; new ops fail at once.
    DEAD = "dead"


@dataclass
class _InFlight:
    """An op the runner has been sent, and when (time.monotonic())."""

    op: NativeOp
    sent_at: float


@dataclass
class _Ledger:
    """Every op the client owns that has not been recorded yet.

    ``outstanding`` counts ops from submit until their outcome callback has
    returned, so wait() never returns before the last record is written.
    ``in_flight`` holds ops awaiting a result; an op whose record is being
    written has left it but still counts in ``in_flight_per_host`` and
    ``busy`` until that record returns.
    """

    in_flight: dict[str, _InFlight] = field(default_factory=dict)
    in_flight_per_host: dict[int, int] = field(default_factory=dict)
    queued: dict[int, deque[NativeOp]] = field(default_factory=dict)
    busy: set[str] = field(default_factory=set)
    outstanding: int = 0


class NativeRunnerClient:
    """Feed get/put ops to one ``ceforeemu-runner`` process and collect results.

    Ops are sent as soon as they are submitted, up to ``max_in_flight_per_host``
    per host; the rest wait in a per-host FIFO and are sent, in submission
    order, as earlier ops on that host finish. An op whose ``exclusive`` key
    is in flight waits for it (see NativeOp.exclusive). An op holds its slot and
    key until its ``on_outcome`` has returned. Each op ends in exactly one
    ``on_outcome`` call, except ops still queued in Python when cancel() runs:
    those are dropped unrecorded, as the CLI worker drops ops it never started.

    Threads: callers submit/wait/cancel; a writer thread owns stdin so a full
    pipe never blocks a caller holding the lock; a reader thread owns stdout,
    runs outcome callbacks, and expires ops whose result line never came.
    """

    def __init__(
        self,
        binary: str,
        *,
        stderr_path: str,
        max_in_flight_per_host: int = MAX_IN_FLIGHT_PER_HOST,
        result_grace_s: float = RESULT_GRACE_S,
    ):
        if max_in_flight_per_host < 1:
            raise ValueError("max_in_flight_per_host must be >= 1")
        self._binary = binary
        self._stderr_path = stderr_path
        self._max_per_host = max_in_flight_per_host
        self._result_grace_s = result_grace_s
        self._cond = threading.Condition()
        self._state = _State.NEW
        self._ledger = _Ledger()
        self._proc: PipedProcess | None = None
        self._lines: deque[bytes | None] = deque()
        self._lines_ready = threading.Condition()
        self._reader: threading.Thread | None = None
        self._writer: threading.Thread | None = None

    # ------------------------------------------------------------------
    # caller API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Spawn the runner. A missing or non-executable binary raises here,
        before any event fires, rather than failing every op later."""
        self._proc = PipedProcess([self._binary], stderr_path=self._stderr_path)
        with self._cond:
            self._state = _State.RUNNING
        self._writer = threading.Thread(
            target=self._write_loop, daemon=True, name="NativeRunnerWriter"
        )
        self._reader = threading.Thread(
            target=self._read_loop, daemon=True, name="NativeRunnerReader"
        )
        self._writer.start()
        self._reader.start()
        info(f"[native_runner] started {self._binary} (stderr: {self._stderr_path})\n")

    def submit(self, op: NativeOp) -> None:
        """Send the op now, or queue it until its host has a free slot."""
        with self._cond:
            if self._state is _State.CANCELLED:
                info(f"[native_runner] {op.op_id} dropped: runner was cancelled\n")
                return
            if self._state is not _State.RUNNING:
                dead = True
            else:
                dead = False
                self._ledger.outstanding += 1
                self._ledger.queued.setdefault(op.host, deque()).append(op)
                self._pump_locked(op.host)
        if dead:
            # The runner already exited on its own: record the failure now
            # instead of queuing an op nothing will ever answer.
            info(f"[native_runner] {op.op_id} failed: runner is not running\n")
            op.on_outcome(lost_outcome("runner is not running"))

    def wait(self, deadline: float | None) -> bool:
        """Block until every submitted op is recorded or ``deadline``
        (time.monotonic()) passes. Return True when nothing is outstanding."""
        with self._cond:
            while self._ledger.outstanding:
                if deadline is None:
                    self._cond.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def cancel(self) -> None:
        """Drop queued ops, SIGTERM the runner, record in-flight ops cancelled."""
        with self._cond:
            if self._state is not _State.RUNNING:
                return
            self._state = _State.CANCELLED
            dropped = sum(len(q) for q in self._ledger.queued.values())
            self._ledger.queued.clear()
            self._ledger.outstanding -= dropped
            self._cond.notify_all()
        if dropped:
            info(f"[native_runner] cancel: dropped {dropped} queued ops\n")
        assert self._proc is not None
        self._proc.terminate()
        self._join_threads()

    def close(self) -> None:
        """End the runner: EOF when idle, so it exits 0; cancel() otherwise.

        Called from ContentOperationRunner.stop(), which cancels whatever the
        CLI worker still runs, so ops still owed here are cancelled the same way.
        """
        with self._cond:
            state = self._state
            idle = self._ledger.outstanding == 0
        if state is _State.NEW:
            return
        if state is _State.RUNNING and not idle:
            self.cancel()
            return
        if state is _State.RUNNING:
            self._enqueue_line(None)
            assert self._reader is not None
            self._reader.join(timeout=_CLOSE_TIMEOUT_S)
            if self._reader.is_alive():
                info("[native_runner] runner did not exit on stdin EOF; terminating\n")
                assert self._proc is not None
                self._proc.terminate()
        self._join_threads()

    # ------------------------------------------------------------------
    # internals: sending
    # ------------------------------------------------------------------

    def _pump_locked(self, host: int) -> None:
        """Send the host's queued ops, oldest first, while it has free slots.

        An op whose exclusive key is busy stays queued and later ops pass it,
        so a repeated get of one URI never holds back the host's other ops;
        ops sharing a key still run in submission order.
        """
        waiting = self._ledger.queued.get(host)
        if not waiting or self._state is not _State.RUNNING:
            return
        held: deque[NativeOp] = deque()
        try:
            while waiting:
                if self._ledger.in_flight_per_host.get(host, 0) >= self._max_per_host:
                    break
                op = waiting.popleft()
                if op.exclusive is not None and op.exclusive in self._ledger.busy:
                    held.append(op)
                    continue
                self._send_locked(op)
        finally:
            # Ops set aside or not reached go back in order even if a send
            # raised; an op lost here would keep wait() blocked forever.
            held.extend(waiting)
            self._ledger.queued[host] = held

    def _send_locked(self, op: NativeOp) -> None:
        """Mark the op in flight and hand its line to the writer (lock held)."""
        ledger = self._ledger
        ledger.in_flight[op.op_id] = _InFlight(op, time.monotonic())
        if op.exclusive is not None:
            ledger.busy.add(op.exclusive)
        ledger.in_flight_per_host[op.host] = (
            ledger.in_flight_per_host.get(op.host, 0) + 1
        )
        line = json.dumps(op.request, separators=(",", ":")) + "\n"
        self._enqueue_line(line.encode())
        if op.on_send is not None:
            # 2026-12-08 review fix: an on_send fault used to escape through
            # _pump_locked into the reader thread, after the op being settled
            # had left in_flight but before it was recorded, so that op was
            # never recorded and wait() blocked forever. The request is
            # already queued for the runner, so the op runs and its result
            # records it; only the hook's own effect is lost.
            try:
                op.on_send()
            except Exception as exc:
                info(f"[native_runner] on_send for {op.op_id} failed: {exc!r}\n")

    def _enqueue_line(self, line: bytes | None) -> None:
        """Queue a line (None = close stdin) for the writer thread."""
        with self._lines_ready:
            self._lines.append(line)
            self._lines_ready.notify()

    def _write_loop(self) -> None:
        """Writer thread: the only owner of the runner's stdin.

        Callers enqueue lines under their own lock and never block on a full
        pipe; this thread does the blocking writes. A None line closes stdin
        (EOF asks the runner to finish and exit). A broken pipe ends the
        thread quietly, since the reader settles the ops when stdout closes.
        """
        assert self._proc is not None
        while True:
            with self._lines_ready:
                while not self._lines:
                    self._lines_ready.wait()
                line = self._lines.popleft()
            if line is None:
                self._proc.close_stdin()
                return
            try:
                self._proc.write(line)
            except (BrokenPipeError, ValueError, OSError):
                # The runner is gone; the reader sees EOF and fails its ops.
                return

    # ------------------------------------------------------------------
    # internals: receiving
    # ------------------------------------------------------------------

    def _read_loop(self) -> None:
        """Reader thread: record results until stdout closes, then settle.

        Whatever ends the loop, EOF or an exception, the finally block
        releases stdout and settles every op the runner still owed (which also
        stops the writer), so a reader fault never leaves wait() blocked on
        ops nobody would record.
        """
        assert self._proc is not None
        proc = self._proc
        reason = "reader thread stopped unexpectedly"
        try:
            self._read_results(proc.stdout_fd())
            reason = f"runner exited with status {proc.wait()}"
        except Exception as exc:
            # Results the runner still sends can no longer be read, so its
            # ops would run unobserved; end it and count them as failed.
            info(f"[native_runner] reading runner output failed: {exc!r}\n")
            proc.terminate()
            reason = f"reading the runner's output failed ({exc}); runner terminated"
        finally:
            proc.close_stdout()
            self._on_exit(reason)

    def _read_results(self, fd: int) -> None:
        """Hand each complete stdout line to _handle_line until EOF, waking
        every _WATCHDOG_TICK_S to expire ops whose result never came."""
        # 2026-12-08 review fix: select.select() raises ValueError for fds
        # >= 1024 (FD_SETSIZE). Mininet raises RLIMIT_NOFILE and keeps pty
        # fds per node, so a ~510-node run puts this pipe past it and the
        # reader died before recording a single op. poll() has no fd ceiling.
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        buffered = b""
        while True:
            if poller.poll(_WATCHDOG_TICK_S * 1000):
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buffered += chunk
                *lines, buffered = buffered.split(b"\n")
                for line in lines:
                    if line.strip():
                        self._handle_line(line)
            self._expire_overdue()
        if buffered.strip():
            info(
                f"[native_runner] runner exited mid-line; ignored {buffered[:200]!r}\n"
            )

    def _handle_line(self, line: bytes) -> None:
        """Record the op one result line answers and free what it held."""
        try:
            result = json.loads(line)
            op_id = result["id"]
            if not isinstance(op_id, str):
                raise TypeError(f"id is {type(op_id).__name__}, not a string")
        except (ValueError, TypeError, KeyError) as exc:
            # A line we cannot attribute to an op. That op's watchdog fails it
            # after deadline + grace, so a bad line never hangs wait().
            info(f"[native_runner] bad result line ({exc}): {line[:200]!r}\n")
            return
        with self._cond:
            entry = self._ledger.in_flight.pop(op_id, None)
        if entry is None:
            info(f"[native_runner] result for unknown op id {op_id!r} ignored\n")
            return
        if result.get("ok") is not True:
            info(f"[native_runner] {op_id} failed: {result.get('error')}\n")
        text = line.decode(errors="replace").strip()
        self._finish(entry.op, outcome_from_result(result, text), sent=True)

    def _release_locked(self, op: NativeOp) -> None:
        """Free a sent op's host slot and exclusive key, then send what they
        unblock (lock held)."""
        ledger = self._ledger
        ledger.in_flight_per_host[op.host] -= 1
        if op.exclusive is not None:
            ledger.busy.discard(op.exclusive)
        self._pump_locked(op.host)

    def _finish(self, op: NativeOp, outcome: NativeOutcome, *, sent: bool) -> None:
        """Record outside the lock, then free what the op held and count it done.

        The caller has already taken a sent op out of ``in_flight``, so the
        watchdog and _on_exit cannot record it a second time; its host slot
        and exclusive key stay held until its record is written.
        2026-12-08 review fix: they used to be freed (and the next op sent)
        before the record. The runner deletes a get's out_file when the get
        starts, so the next get of the same URI and host could delete the
        file before detect_get_success checked it, and a get that succeeded
        was recorded as failed.
        """
        try:
            op.on_outcome(outcome)
        except Exception as exc:
            info(f"[native_runner] recording {op.op_id} failed: {exc!r}\n")
        finally:
            with self._cond:
                try:
                    if sent:
                        self._release_locked(op)
                finally:
                    self._ledger.outstanding -= 1
                    self._cond.notify_all()

    def _expire_overdue(self) -> None:
        """Fail every in-flight op still silent past deadline_ms + grace.

        The runner answers each request by its deadline, so silence after
        the grace means the result line was lost or unreadable. Failing the
        op frees its host slot and out_file and keeps wait() from hanging.
        """
        now = time.monotonic()
        with self._cond:
            overdue = [
                op_id
                for op_id, entry in self._ledger.in_flight.items()
                if now > entry.sent_at + entry.op.deadline_s + self._result_grace_s
            ]
            expired = [self._ledger.in_flight.pop(op_id) for op_id in overdue]
        for entry in expired:
            reason = (
                f"no result line within deadline_ms={entry.op.request['deadline_ms']}"
                f" + {self._result_grace_s:g}s"
            )
            info(f"[native_runner] {entry.op.op_id} lost: {reason}\n")
            self._finish(entry.op, lost_outcome(reason), sent=True)

    def _on_exit(self, reason: str) -> None:
        """Settle every op the runner still owed once its stdout is done.

        ``reason`` says why no result will come; it becomes the lost ops'
        detail. Ops of a cancelled runner are recorded cancelled instead.
        """
        with self._cond:
            cancelled = self._state is _State.CANCELLED
            if not cancelled:
                self._state = _State.DEAD
            in_flight = [entry.op for entry in self._ledger.in_flight.values()]
            queued = [op for q in self._ledger.queued.values() for op in q]
            self._ledger.in_flight.clear()
            self._ledger.queued.clear()
        if cancelled:
            outcome = cancelled_outcome("wait_all deadline or stop before a result")
            pending = [(op, True) for op in in_flight]
        else:
            outcome = lost_outcome(reason)
            pending = [(op, True) for op in in_flight] + [(op, False) for op in queued]
            if pending:
                info(f"[native_runner] {reason}; failing {len(pending)} pending ops\n")
        # Slots and keys are freed per op in _finish; with the state no longer
        # RUNNING, freeing them sends nothing.
        for op, sent in pending:
            self._finish(op, outcome, sent=sent)
        # Unblock a writer still waiting for lines after an unexpected exit.
        self._enqueue_line(None)

    def _join_threads(self) -> None:
        """Wait (bounded) for both threads and the process to finish,
        terminating the process if it outlives the wait."""
        for thread in (self._reader, self._writer):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=_CLOSE_TIMEOUT_S)
        if self._proc is not None:
            try:
                self._proc.wait(timeout=_CLOSE_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
