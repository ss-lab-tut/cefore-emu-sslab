"""CommandRunner seam: the single place every host command is executed.

This is the one seam through which every command sent to a Mininet host (or
the root namespace) is run. It owns argv execution, output redirection, and the
lifecycle of long-running processes. Callers never hold a raw ``Popen``; they
receive a :class:`CommandResult` (finished) or a :class:`CommandHandle`
(still running) and act on the latter only through the runner.

See ``CONTEXT.md`` for the domain vocabulary (CommandRunner / CommandResult /
CommandHandle / Node name / Root sentinel).
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from abc import ABC, abstractmethod
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import IO, Any, Callable, Optional, Sequence, Union

# Reserved Node name that selects the root namespace (plain subprocess) instead
# of a host netns.
ROOT_SENTINEL = "root"


@dataclass(frozen=True)
class NetnsHost:
    """A host that is a named network namespace, not a Mininet Node.

    The ceforeemu-net backend's ``net.get(name)`` returns one of these. It
    carries only the argv prefix that enters the host (``ceforeemu-net exec
    hN --``), so the process itself is still spawned here, in the one module
    allowed to spawn processes, and the seam guard test keeps holding.
    """

    name: str
    exec_prefix: tuple[str, ...]


def run_interactive(argv: Sequence[str]) -> int:
    """Run an interactive root-namespace program on this terminal; return its rc.

    For the end-of-run shell that replaces Mininet's CLI. Unlike
    ``CommandRunner.run`` it inherits stdin, stdout and stderr: a shell fed
    ``/dev/null`` would exit at once.

    Ctrl-C is the shell's while it runs. The terminal sends SIGINT to its
    whole foreground process group, this process included, and a
    KeyboardInterrupt here would kill the shell and tear the experiment down
    under it. Mininet's CLI catches KeyboardInterrupt itself, so its path
    needs none of this. Must be called from the main thread, the only one
    ``signal.signal`` accepts.
    """
    # 2026-12-08 review fix: Ctrl-C in ceforeemu-shell (meant to stop a
    # command in it) ended the run 0.25 s later. A do-nothing handler rather
    # than SIG_IGN: exec resets a handled signal to its default but keeps an
    # ignored one, and a shell that started with SIGINT ignored could not
    # Ctrl-C the commands it runs.
    previous = signal.signal(signal.SIGINT, lambda signum, frame: None)
    try:
        return subprocess.call([str(a) for a in argv])
    finally:
        signal.signal(signal.SIGINT, previous)


def _decode(data) -> str:
    if isinstance(data, bytes):
        return data.decode(errors="replace")
    return data or ""


@dataclass
class CommandResult:
    """The value a CommandRunner returns for a finished command.

    Deadline/cancellation is expressed through ``timed_out``/``cancelled``,
    never through a sentinel ``returncode``.
    """

    returncode: Optional[int]
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False
    log_path: Optional[str] = None


class CommandHandle:
    """Opaque token for a still-running command.

    Callers wait/poll/terminate/kill it through the runner; they never touch
    the underlying process object directly.
    """

    def __init__(self, node: str, argv: Sequence[str], log_path: Optional[str]):
        self.node = node
        self.argv = list(argv)
        self.log_path = log_path


class CommandRunner(ABC):
    """The single seam through which host commands are executed."""

    @abstractmethod
    def run(
        self,
        node: str,
        argv: Sequence[str],
        *,
        log_path: Optional[str] = None,
        cwd: Optional[str] = None,
        timeout: Optional[float] = None,
        cancel_event=None,
        capture: bool = True,
        capture_stderr: bool = False,
    ) -> CommandResult:
        """Run a command to completion and return its result.

        When ``log_path`` is given, combined stdout+stderr is redirected to that
        file and ``CommandResult.stdout`` is empty. When ``log_path`` is None and
        ``capture`` is True, combined output is captured into the result.

        When ``capture_stderr`` is True, stderr is kept separate from stdout and
        captured into ``CommandResult.stderr``: stdout goes to ``log_path`` (so
        the log stays stdout-only) or, when no log is given, into
        ``CommandResult.stdout``. This path drains both pipes with
        ``communicate`` and honours ``timeout`` but not ``cancel_event``.
        """

    @abstractmethod
    def start(
        self,
        node: str,
        argv: Sequence[str],
        *,
        log_path: Optional[str] = None,
        cwd: Optional[str] = None,
    ) -> CommandHandle:
        """Start a long-running command and return a handle immediately."""

    @abstractmethod
    def wait(
        self,
        handle: CommandHandle,
        *,
        deadline: Optional[float] = None,
        cancel_event=None,
    ) -> CommandResult:
        """Wait for a started command until an absolute monotonic deadline.

        On deadline expiry the process is terminated and ``timed_out`` is set;
        on cancellation it is terminated and ``cancelled`` is set.
        """

    @abstractmethod
    def poll(self, handle: CommandHandle) -> Optional[int]:
        """Return the exit code if the command has finished, else None."""

    @abstractmethod
    def terminate(self, handle: CommandHandle) -> None:
        """Send SIGTERM to the command (best effort)."""

    @abstractmethod
    def kill(self, handle: CommandHandle) -> None:
        """Send SIGKILL to the command (best effort)."""


def _signal_proc(proc, sig) -> None:
    """Send ``sig`` to the command and everything it forked.

    Host commands are session leaders on both backends (Mininet's ``mnexec
    -d`` and NetnsHost's ``start_new_session`` both setsid, then exec in
    place), so their process group holds exactly the command and its
    children. Root-namespace commands share Python's group and get the
    signal alone.
    """
    # 2026-12-08 review fix: /usr/local/bin/cefstatus is a dash script that
    # runs cefctrl as a child. SIGTERM to the script orphaned cefctrl, which
    # kept the stdout pipe open, so communicate() after a timeout blocked
    # until cefctrl gave up (up to 600 s) and the probe bound was not real.
    try:
        if os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, sig)
        else:
            proc.send_signal(sig)
    except ProcessLookupError:
        pass


def _terminate_proc(proc) -> None:
    """Terminate a command's process group; escalate to kill if it lingers."""
    _signal_proc(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        _signal_proc(proc, signal.SIGKILL)
        proc.wait()


def map_bounded(
    fn: Callable[[Any], Any],
    items: Sequence[Any],
    max_workers: Optional[int] = None,
) -> list:
    """Apply ``fn`` to every item on a few threads; results keep item order.

    For batches of short, independent host commands, such as one host's FIB
    routes or one ``cefstatus`` per host. Items run in no fixed order
    relative to each other, so a sequence that must stay ordered belongs
    inside one item.

    ``max_workers`` defaults to ``os.cpu_count()``, the bound for work whose
    cost is CPU (fork/exec of a small Cefore client per command): more
    threads only queue on the same cores and compete with the cefnetds the
    commands talk to. Measured on 4 cores, programming 800 routes over 16 cefnetds
    took 6.9 ms/route serially, 2.0 with 4 threads and 1.7 with 16, so a
    pool past the core count buys little and adds load on a host that is
    also running every cefnetd.

    If ``fn`` raises, the first exception in item order propagates, as it
    would from a plain loop, once the items already running finish. Unlike
    a plain loop, other items may still start before then: the pool only
    stops handing out work when the result loop reaches the failed item.

    Ctrl-C does not wait for running items. 2026-12-08: joining them held a
    KeyboardInterrupt until every running command returned, up to cefctrl's
    own long timeout for a cefnetd that stopped answering, where the serial
    loop stopped at once.
    """
    if not items:
        return []
    if max_workers is None:
        max_workers = os.cpu_count() or 1
    pool = ThreadPoolExecutor(max_workers=max(1, min(len(items), max_workers)))
    try:
        results = list(pool.map(fn, items))
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    return results


class _MininetHandle(CommandHandle):
    def __init__(self, node, argv, log_path, proc, log_file):
        super().__init__(node, argv, log_path)
        self._proc = proc
        self._log_file = log_file

    def _close_log(self) -> None:
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None


class MininetCommandRunner(CommandRunner):
    """CommandRunner backed by a live network: Mininet or ceforeemu-net.

    Commands run in the target host's netns with an argv list (no shell):
    via ``host.popen`` for a Mininet Node, or behind ``ceforeemu-net exec``
    for a :class:`NetnsHost`. The root sentinel routes to a plain subprocess
    so bridge / external-network setup uses the same seam. The name predates
    the second backend and stays until Mininet is removed.
    """

    def __init__(self, net):
        self._net = net

    def _popen(self, node, argv, cwd, stdout, stderr):
        kwargs: dict[str, Any] = dict(
            stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr
        )
        if cwd is not None:
            kwargs["cwd"] = str(cwd)
        if node == ROOT_SENTINEL:
            return subprocess.Popen(argv, **kwargs)
        host = self._net.get(node)
        if isinstance(host, NetnsHost):
            # start_new_session mirrors Mininet's `mnexec -d` (setsid): a
            # Ctrl-C at the terminal must reach the scenario's own handler,
            # not every cefnetd and cefgetfile directly. ceforeemu-net exec
            # execs the command in place, so proc.pid is the command's pid
            # and terminate()/kill() reach it, as they do through mnexec.
            return subprocess.Popen(
                [*host.exec_prefix, *argv], start_new_session=True, **kwargs
            )
        return host.popen(argv, **kwargs)

    def _spawn(self, node, argv, log_path, cwd, capture) -> _MininetHandle:
        argv = [str(a) for a in argv]
        log_file: Optional[IO[bytes]] = None
        stdout: Union[int, IO[bytes], None]
        stderr: Optional[int]
        if log_path is not None:
            log_file = open(log_path, "wb")
            stdout = log_file
            stderr = subprocess.STDOUT
        elif capture:
            stdout = subprocess.PIPE
            stderr = subprocess.STDOUT
        else:
            stdout = None
            stderr = None
        try:
            proc = self._popen(node, argv, cwd, stdout, stderr)
        except BaseException:
            # Seam owns redirection: do not leak the log fd if spawn fails.
            if log_file is not None:
                log_file.close()
            raise
        return _MininetHandle(node, argv, log_path, proc, log_file)

    def run(
        self,
        node,
        argv,
        *,
        log_path=None,
        cwd=None,
        timeout=None,
        cancel_event=None,
        capture=True,
        capture_stderr=False,
    ) -> CommandResult:
        if capture_stderr:
            if cancel_event is not None:
                raise ValueError("capture_stderr does not support cancel_event")
            return self._run_separate(node, argv, log_path, cwd, timeout)
        # Captured PIPE output must be drained with communicate() to avoid a
        # pipe-full deadlock, so captured runs (cancellable or not) take the
        # communicate path; start/wait would leave the pipe undrained.
        if log_path is None and capture:
            return self._run_captured(node, argv, cwd, timeout, cancel_event)
        handle = self._spawn(node, argv, log_path, cwd, capture=capture)
        deadline = time.monotonic() + timeout if timeout is not None else None
        return self.wait(handle, deadline=deadline, cancel_event=cancel_event)

    def _run_separate(self, node, argv, log_path, cwd, timeout) -> CommandResult:
        """Capture stderr separately from stdout.

        stdout goes to ``log_path`` (keeping the log stdout-only) or is captured
        when no log is given; stderr is always captured into the result.
        """
        argv = [str(a) for a in argv]
        log_file: Optional[IO[bytes]] = open(log_path, "wb") if log_path else None
        stdout = log_file if log_file is not None else subprocess.PIPE
        try:
            proc = self._popen(node, argv, cwd, stdout, subprocess.PIPE)
        except BaseException:
            if log_file is not None:
                log_file.close()
            raise
        timed_out = False
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_proc(proc)
            out, err = proc.communicate()
        finally:
            if log_file is not None:
                log_file.close()
        stdout_text = "" if log_file is not None else _decode(out)
        return CommandResult(
            returncode=proc.returncode,
            stdout=stdout_text,
            stderr=_decode(err),
            timed_out=timed_out,
            log_path=log_path,
        )

    def _run_captured(
        self, node, argv, cwd, timeout, cancel_event=None
    ) -> CommandResult:
        """One-shot capture path (PIPE) using communicate to avoid deadlock.

        communicate() keeps what it has read across TimeoutExpired, so it is
        called in short slices to notice ``cancel_event``; output written
        before a timeout or cancellation is still returned.
        """
        handle = self._spawn(node, argv, None, cwd, capture=True)
        proc = handle._proc
        deadline = time.monotonic() + timeout if timeout is not None else None
        timed_out = False
        cancelled = False
        while True:
            step = 0.1 if cancel_event is not None else None
            if deadline is not None:
                remaining = max(0.0, deadline - time.monotonic())
                step = remaining if step is None else min(step, remaining)
            try:
                out, _ = proc.communicate(timeout=step)
                break
            except subprocess.TimeoutExpired:
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                elif cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                else:
                    continue
            _terminate_proc(proc)
            out, _ = proc.communicate()
            break
        return CommandResult(
            returncode=proc.returncode,
            stdout=_decode(out),
            timed_out=timed_out,
            cancelled=cancelled,
            log_path=None,
        )

    def start(self, node, argv, *, log_path=None, cwd=None) -> CommandHandle:
        return self._spawn(node, argv, log_path, cwd, capture=False)

    def wait(self, handle, *, deadline=None, cancel_event=None) -> CommandResult:
        proc = handle._proc
        timed_out = False
        cancelled = False
        while True:
            # Observe natural exit first: a process that already finished must
            # report its real returncode, never be marked timed_out/cancelled.
            if proc.poll() is not None:
                break
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _terminate_proc(proc)
                break
            wait_time = 0.1
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    _terminate_proc(proc)
                    break
                wait_time = min(wait_time, remaining)
            try:
                proc.wait(timeout=wait_time)
                break
            except subprocess.TimeoutExpired:
                continue
        handle._close_log()
        return CommandResult(
            returncode=proc.returncode,
            timed_out=timed_out,
            cancelled=cancelled,
            log_path=handle.log_path,
        )

    def poll(self, handle) -> Optional[int]:
        return handle._proc.poll()

    def terminate(self, handle) -> None:
        try:
            handle._proc.terminate()
        except ProcessLookupError:
            pass

    def kill(self, handle) -> None:
        try:
            handle._proc.kill()
        except ProcessLookupError:
            pass


class PipedProcess:
    """A long-lived root-namespace process spoken to over stdin/stdout pipes.

    CommandRunner only knows fire-and-wait commands whose output goes to a log
    file. A line-protocol peer such as ``ceforeemu-runner`` needs both pipes
    open for its whole life, so this is the seam's second, narrower shape:
    the caller gets byte-level pipe operations and a terminate that escalates,
    never the ``Popen`` itself. stderr goes to a file because a pipe nobody
    drains would block the peer once it fills (ceforeemu-runner logs every
    libcefore error to stderr from its reactor thread).
    """

    def __init__(self, argv: Sequence[str], *, stderr_path: str):
        self.argv = [str(a) for a in argv]
        with open(stderr_path, "ab") as stderr_file:
            # Popen dups the fd, so closing ours right away leaks nothing.
            self._proc = subprocess.Popen(
                self.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                # 2026-12-08 review fix: in Python's process group a terminal
                # Ctrl-C killed the peer at once, so ops it still ran ended
                # with no result instead of being cancelled by the caller's
                # cleanup. Its own session keeps terminal signals away; the
                # owner ends it through terminate() (signals the pid itself)
                # or stdin EOF, which also reaches it if Python dies outright.
                start_new_session=True,
            )

    @property
    def pid(self) -> int:
        """The process id, for signalling or inspecting the peer from outside."""
        return self._proc.pid

    def stdout_fd(self) -> int:
        """Raw stdout descriptor, for poll()-driven non-blocking reads."""
        assert self._proc.stdout is not None
        return self._proc.stdout.fileno()

    def close_stdout(self) -> None:
        """Release the stdout pipe once its reader is done with it.

        The Popen object outlives the reader (the owner still reaps and
        inspects the process), so the descriptor would otherwise stay open
        until garbage collection, one leaked fd per runner.
        """
        assert self._proc.stdout is not None
        self._proc.stdout.close()

    def write(self, data: bytes) -> None:
        """Write and flush; raises BrokenPipeError once the peer is gone."""
        assert self._proc.stdin is not None
        self._proc.stdin.write(data)
        self._proc.stdin.flush()

    def close_stdin(self) -> None:
        """Send EOF; an already-closed or broken pipe is not an error here."""
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.close()
        except OSError:
            pass

    def poll(self) -> Optional[int]:
        """Exit status if the process has exited, else None; never blocks."""
        return self._proc.poll()

    def wait(self, timeout: Optional[float] = None) -> int:
        """Reap the process; raises subprocess.TimeoutExpired on timeout."""
        return self._proc.wait(timeout=timeout)

    def terminate(self) -> None:
        """SIGTERM, then SIGKILL if the process does not exit within 2 s."""
        _terminate_proc(self._proc)


class _FakeHandle(CommandHandle):
    def __init__(self, node, argv, log_path, cwd=None):
        super().__init__(node, argv, log_path)
        self.cwd = cwd
        self.terminated = False
        self.killed = False
        self.result: Optional[CommandResult] = None


class FakeCommandRunner(CommandRunner):
    """Recording test adapter for CommandRunner.

    Records every call and returns scripted results. Two axes can be driven
    independently for pub/sub tests: scripted ``wait`` outcomes
    (returncode/timed_out/cancelled) and ``on_start``/``on_wait`` side-effect
    hooks (e.g. to create artifact files the way a real command would).
    """

    def __init__(self):
        self.runs: list[dict] = []
        self.starts: list[_FakeHandle] = []
        self.waits: list[_FakeHandle] = []
        self.wait_calls: list[dict] = []
        self._run_results: deque[CommandResult] = deque()
        self._wait_results: deque[CommandResult] = deque()
        self.on_start: Optional[Callable[[_FakeHandle], None]] = None
        self.on_wait: Optional[Callable[[_FakeHandle], None]] = None
        # Argv-predicate hook for run(): given (node, argv) it may return a
        # CommandResult to use for that call (else None falls through to the
        # scripted/default result). Lets command-conditional tests — e.g. "the
        # iptables rule fails but the route add succeeds" — drive results by
        # what was actually run rather than by fragile call order.
        self.on_run: Optional[
            Callable[[str, list[str]], Optional[CommandResult]]
        ] = None
        self._lock = threading.Lock()

    def script_run(
        self, returncode=0, stdout="", stderr="", timed_out=False, cancelled=False
    ) -> None:
        self._run_results.append(
            CommandResult(returncode, stdout, stderr, timed_out, cancelled, None)
        )

    def script_wait(
        self, returncode=0, stdout="", stderr="", timed_out=False, cancelled=False
    ) -> None:
        self._wait_results.append(
            CommandResult(returncode, stdout, stderr, timed_out, cancelled, None)
        )

    @staticmethod
    def _clone(res: CommandResult, log_path) -> CommandResult:
        return CommandResult(
            res.returncode,
            res.stdout,
            res.stderr,
            res.timed_out,
            res.cancelled,
            log_path,
        )

    def run(
        self,
        node,
        argv,
        *,
        log_path=None,
        cwd=None,
        timeout=None,
        cancel_event=None,
        capture=True,
        capture_stderr=False,
    ) -> CommandResult:
        argv_list = [str(a) for a in argv]
        with self._lock:
            self.runs.append(
                {
                    "node": node,
                    "argv": argv_list,
                    "log_path": log_path,
                    "cwd": cwd,
                    "timeout": timeout,
                    "capture": capture,
                    "capture_stderr": capture_stderr,
                    "cancel_event": cancel_event,
                }
            )
            # No hook: keep recording + scripted-deque consumption atomic so
            # concurrent runs record and consume in the same order.
            if self.on_run is None:
                res = self._run_results.popleft() if self._run_results else None
                return self._clone(res, log_path) if res is not None else CommandResult(
                    0, log_path=log_path
                )
        hooked = self.on_run(node, argv_list)
        if hooked is not None:
            return self._clone(hooked, log_path)
        with self._lock:
            res = self._run_results.popleft() if self._run_results else None
        if res is not None:
            return self._clone(res, log_path)
        return CommandResult(0, log_path=log_path)

    def start(self, node, argv, *, log_path=None, cwd=None) -> CommandHandle:
        handle = _FakeHandle(node, argv, log_path, cwd=cwd)
        with self._lock:
            self.starts.append(handle)
        if self.on_start is not None:
            self.on_start(handle)
        return handle

    def wait(self, handle, *, deadline=None, cancel_event=None) -> CommandResult:
        with self._lock:
            self.waits.append(handle)
            self.wait_calls.append(
                {"handle": handle, "deadline": deadline, "cancel_event": cancel_event}
            )
        if self.on_wait is not None:
            self.on_wait(handle)
        if handle.result is not None:
            return self._clone(handle.result, handle.log_path)
        with self._lock:
            res = self._wait_results.popleft() if self._wait_results else None
        if res is not None:
            return self._clone(res, handle.log_path)
        return CommandResult(0, log_path=handle.log_path)

    def poll(self, handle) -> Optional[int]:
        return None

    def terminate(self, handle) -> None:
        handle.terminated = True

    def kill(self, handle) -> None:
        handle.killed = True
