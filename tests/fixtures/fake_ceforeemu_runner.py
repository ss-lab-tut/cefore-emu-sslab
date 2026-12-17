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
                     completes; empty: it writes nothing. A sub then waits out
                     its deadline_ms, as the runner's does. In fail mode its
                     face never opens (started_at_ms null, no file)
FAKE_RUNNER_ERROR    the error a failed op reports (default "fake failure")
FAKE_RUNNER_CCNINFO_STDOUT  file whose text a ccninfo prints as its stdout
                     (default: one NO_ERROR reply from h2); fail mode prints
                     the header line only

Like the real runner (its *Wire structs' i64 fields), a request whose
whole-number field is not a JSON integer fails with the runner's "bad
request" error instead of running.

Like the real runner, a get deletes any file already at its out_file as soon
as it starts (ferrocef runner/src/out_file.rs, OutFile::create), so a client
that sends a second get of one out_file too early destroys the first get's
output before it is judged.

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
    if op == "pub":
        return ok, None, {"delivered": ok and PUB_DELIVERED, "rnp": RNP}
    if op == "sub":
        if MODE == "fail":
            sessions = {"sessions": [], "started": False}
            return False, "open out_dir: fake failure", sessions
        path = os.path.join(request["out_dir"], f"RNP0x{RNP}.out")
        if SUB != "empty":
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("payload")
        time.sleep(request["deadline_ms"] / 1000.0)
        complete = SUB == "ok"
        session = {"rnp": RNP, "file": path, "bytes": 7, "chunks": 1}
        sessions = [] if SUB == "empty" else [{**session, "complete": complete}]
        error = None if complete else "deadline: no session completed"
        return complete, error, {"sessions": sessions}
    if op == "ccninfo":
        stdout = _ccninfo_stdout(request, ok)
        replied = "response from" in stdout
        error = None if replied else "timeout: no reply"
        return replied, error, {"replies": [], "stdout": stdout}
    return ok, None, {}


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
        count += 1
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
