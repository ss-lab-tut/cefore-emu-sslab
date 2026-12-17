"""Stand-in for ferrocef's ceforeemu-runner, speaking its JSON-lines protocol.

Tests point ContentOperationRunner / NativeRunnerClient at this script so the
Python side can be exercised without libcefore or cefnetd. Behaviour comes from
environment variables (the client spawns the binary with no arguments):

FAKE_RUNNER_MODE     ok (default) | fail | hang | crash | garbage
FAKE_RUNNER_DELAY_MS how long each op takes before its result (default 0)
FAKE_RUNNER_JOURNAL  file that gets one "recv <id> <node>" / "done <id> <node>"
                     line per event, in the order they happened
FAKE_RUNNER_CRASH_AFTER  crash mode: exit 3 after reading this many requests
FAKE_RUNNER_REQUESTS file that gets every request line verbatim, as received
FAKE_RUNNER_PUB_DELIVERED  0: an ok pub reports delivered false (its
                     retry_limit ran out), as the runner does
FAKE_RUNNER_SUB      ok (default): a sub writes one complete session file
                     at once; partial: it writes a non-empty file that never
                     completes; empty: it writes nothing; on_pub: it gets one
                     complete session from each pub of its uri that runs while
                     it is in flight, and a pub with no such sub delivers
                     nothing (ok at once with a retry_limit, else "deadline"
                     at its deadline_ms), as on a real network. A sub then
                     runs until its deadline_ms or an end line naming it, as
                     the runner's does. In fail mode its face never opens
                     (started_at_ms null, no file)
FAKE_RUNNER_ERROR    the error a failed op reports (default "fake failure")
FAKE_RUNNER_CCNINFO_STDOUT  file whose text a ccninfo prints as its stdout
                     (default: one NO_ERROR reply from h2); fail mode prints
                     the header line only
FAKE_RUNNER_END      unknown: answer every end line as a runner built before
                     the end op does, rejecting its op name, and end nothing

Like the real runner (its *Wire structs' i64 fields), a request whose
whole-number field is not a JSON integer fails with the runner's "bad
request" error instead of running.

Like the real runner, a get deletes any file already at its out_file as soon
as it starts (ferrocef runner/src/out_file.rs, OutFile::create), so a client
that sends a second get of one out_file too early destroys the first get's
output before it is judged.

Like the real runner, an end line ({"id", "op": "end", "target"}) ends the
sub in flight with that id and is answered at once, ok false when no sub with
that id is in flight. It is not journaled.

Like the real runner (ferrocef runner/src/reactor.rs, prepare), a sub whose
out_dir another sub in flight still writes fails at once with "open out_dir:
in use by a sub in flight", its face never opened (started_at_ms null).

Like the real runner, stdin EOF waits for in-flight ops, then exits 0.
"""

import json
import os
import sys
import threading
import time

MODE = os.environ.get("FAKE_RUNNER_MODE", "ok")
DELAY_S = float(os.environ.get("FAKE_RUNNER_DELAY_MS", "0")) / 1000.0
JOURNAL = os.environ.get("FAKE_RUNNER_JOURNAL")
CRASH_AFTER = int(os.environ.get("FAKE_RUNNER_CRASH_AFTER", "1"))
REQUESTS = os.environ.get("FAKE_RUNNER_REQUESTS")
PUB_DELIVERED = os.environ.get("FAKE_RUNNER_PUB_DELIVERED", "1") != "0"
SUB = os.environ.get("FAKE_RUNNER_SUB", "ok")
CCNINFO_STDOUT = os.environ.get("FAKE_RUNNER_CCNINFO_STDOUT")
ERROR = os.environ.get("FAKE_RUNNER_ERROR")
END = os.environ.get("FAKE_RUNNER_END")

# The wire fields ceforeemu-runner deserializes as i64; serde rejects a JSON
# float there even when it is integral (3000.0).
INTEGER_FIELDS = (
    "chunk",
    "pipeline",
    "block_size",
    "expiry",
    "cache_time",
    "lifetime",
    "retry_limit",
    "hop_limit",
    "skip_hop",
)

RNP = "1d7c97651e3b4fdccd28f05974aaf2ec"

_lock = threading.Lock()

# Subs in flight by id: the request, the Event an end line sets, and whether
# a pub delivered to it (on_pub). Filled when the request is read, so a pub
# or end line read after it always finds it.
_subs = {}


def _journal(kind, request):
    if JOURNAL:
        with open(JOURNAL, "a", encoding="utf-8") as fh:
            fh.write(f"{kind} {request['id']} {request['node']}\n")


def _emit(line):
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _wire_error(request):
    for key in INTEGER_FIELDS:
        value = request.get(key)
        if isinstance(value, float):
            return (
                f"bad request: invalid type: floating point `{value}`, expected i64"
            )
    return None


def _ccninfo_stdout(request, replied):
    header = (
        f"ccninfo to {request['uri']} with HopLimit=32, SkipHopCount=0, "
        f"Flag=0x0000, Request ID=35532 and node ID={request['node']}\n"
    )
    if not replied:
        return header
    if CCNINFO_STDOUT:
        with open(CCNINFO_STDOUT, encoding="utf-8") as fh:
            return fh.read()
    return header + (
        "\nresponse from h2: NO_ERROR, time=0.680000 ms\n\n"
        "route information:\n 1 h1: 0.137 ms\n 2 h2: 0.229 ms\n\n"
    )


def _op_fields(request, ok):
    """Run the op's side effects; return (ok, error, extra result fields)."""
    op = request["op"]
    if op == "get" and ok:
        with open(request["out_file"], "w", encoding="utf-8") as fh:
            fh.write("payload")
    if op == "pub" and SUB == "on_pub" and ok:
        return _publish(request)
    if op == "pub":
        return ok, None, {"delivered": ok and PUB_DELIVERED, "rnp": RNP}
    if op == "sub":
        sub = _subs[request["id"]]
        if MODE == "fail":
            with _lock:
                del _subs[request["id"]]
            sessions = {"sessions": [], "started": False}
            return False, "open out_dir: fake failure", sessions
        path = _session_file(request)
        if SUB in ("ok", "partial"):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("payload")
        ended = sub["end"].wait(request["deadline_ms"] / 1000.0)
        with _lock:
            del _subs[request["id"]]
        written = SUB in ("ok", "partial") or sub["delivered"]
        complete = SUB == "ok" or sub["delivered"]
        session = {"rnp": RNP, "file": path, "bytes": 7, "chunks": 1}
        sessions = [{**session, "complete": complete}] if written else []
        why = "ended" if ended else "deadline"
        error = None if complete else f"{why}: no session completed"
        return complete, error, {"sessions": sessions}
    if op == "ccninfo":
        stdout = _ccninfo_stdout(request, ok)
        replied = "response from" in stdout
        error = None if replied else "timeout: no reply"
        return replied, error, {"replies": [], "stdout": stdout}
    return ok, None, {}


def _session_file(sub_request):
    return os.path.join(sub_request["out_dir"], f"RNP0x{RNP}.out")


def _publish(request):
    """on_pub: deliver to every sub of the pub's uri still in flight."""
    with _lock:
        listeners = [s for s in _subs.values() if s["request"]["uri"] == request["uri"]]
        for sub in listeners:
            with open(_session_file(sub["request"]), "w", encoding="utf-8") as fh:
                fh.write("payload")
            sub["delivered"] = True
    if listeners:
        return True, None, {"delivered": True, "rnp": RNP}
    if request.get("retry_limit") is not None:
        return True, None, {"delivered": False, "rnp": RNP}
    time.sleep(request["deadline_ms"] / 1000.0)
    return False, "deadline", {"delivered": False, "rnp": RNP}


def _end(request):
    """Answer an end line, ending the sub it names if one is in flight."""
    if END == "unknown":
        _refuse(
            {**request, "node": None, "uri": None},
            time.time() * 1000.0,
            "bad request: unknown variant `end`, expected one of "
            "`get`, `put`, `pub`, `sub`, `ccninfo`",
        )
        return
    target = request["target"]
    with _lock:
        sub = _subs.get(target)
        if sub is not None:
            sub["end"].set()
        error = None if sub else f'end: no op "{target}" in flight'
        _emit(
            json.dumps(
                {
                    "id": request["id"],
                    "op": "end",
                    "target": target,
                    "ok": sub is not None,
                    "error": error,
                }
            )
        )


def _out_dir_in_use(sub_request):
    """True when a sub in flight writes the out_dir this sub asks for."""
    out_dir = os.path.realpath(sub_request["out_dir"])
    return any(
        os.path.realpath(sub["request"]["out_dir"]) == out_dir for sub in _subs.values()
    )


def _refuse(request, received_at_ms, error):
    """Answer a line that fails before any face opens."""
    with _lock:
        _emit(
            json.dumps(
                {
                    "id": request["id"],
                    "op": request["op"],
                    "node": request["node"],
                    "uri": request["uri"],
                    "ok": False,
                    "received_at_ms": received_at_ms,
                    "started_at_ms": None,
                    "finished_at_ms": time.time() * 1000.0,
                    "chunks": 0,
                    "bytes": 0,
                    "error": error,
                }
            )
        )


def _finish(request, received_at_ms):
    time.sleep(DELAY_S)
    wire_error = _wire_error(request)
    ok = MODE == "ok" and wire_error is None
    extra = {}
    error = wire_error
    if wire_error is None and MODE != "garbage":
        ok, error, extra = _op_fields(request, ok)
    started = extra.pop("started", True)
    with _lock:
        _journal("done", request)
        if MODE == "garbage":
            _emit("this is not json")
            return
        now_ms = time.time() * 1000.0
        _emit(
            json.dumps(
                {
                    "id": request["id"],
                    "op": request["op"],
                    "node": request["node"],
                    "uri": request["uri"],
                    "ok": ok,
                    "received_at_ms": received_at_ms,
                    "started_at_ms": received_at_ms if started else None,
                    "finished_at_ms": now_ms,
                    "chunks": 1 if ok else 0,
                    "bytes": 7 if ok else 0,
                    "error": None if ok else error or ERROR or "fake failure",
                    **extra,
                }
            )
        )


def main():
    workers = []
    count = 0
    for line in sys.stdin:
        received_at_ms = time.time() * 1000.0
        if REQUESTS:
            with open(REQUESTS, "a", encoding="utf-8") as fh:
                fh.write(line)
        request = json.loads(line)
        if request["op"] == "end":
            _end(request)
            continue
        count += 1
        if request["op"] == "sub":
            with _lock:
                in_use = _out_dir_in_use(request)
                if not in_use:
                    _subs[request["id"]] = {
                        "request": request,
                        "end": threading.Event(),
                        "delivered": False,
                    }
            if in_use:
                with _lock:
                    _journal("recv", request)
                    _journal("done", request)
                _refuse(
                    request, received_at_ms, "open out_dir: in use by a sub in flight"
                )
                continue
        # Before the "recv" journal line, so a test that sees "recv" knows the
        # earlier file is already gone.
        if request["op"] == "get":
            try:
                os.remove(request["out_file"])
            except FileNotFoundError:
                pass
        with _lock:
            _journal("recv", request)
        if MODE == "crash" and count >= CRASH_AFTER:
            os._exit(3)
        if MODE == "hang":
            continue
        worker = threading.Thread(target=_finish, args=(request, received_at_ms))
        worker.start()
        workers.append(worker)
    for worker in workers:
        worker.join()
    if MODE == "hang":
        # Only SIGTERM ends a hung runner, as with a real stuck op.
        while True:
            time.sleep(60)


if __name__ == "__main__":
    main()
