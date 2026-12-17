---
name: cefore-run-tests
description: Run the CeforeEmu regression checks — the full unit pytest suite (root/env-gated tests auto-skip), plus minimal end-to-end `src disaster --config ... --no-cli` smoke runs with `config/examples/min_putget.yaml`, `min_putget_class_a.yaml` (Class A 10.0.0.0/16 addressing — guards the ifconfig classful-netmask bug), `min_pubsub.yaml`, `min_pubsub_verify.yaml`, `min_empty.yaml`, `min_mixed.yaml`, `min_event_putget.yaml`, `min_event_pubsub.yaml`, `min_failure.yaml` (host_down/host_up cycle evidence), `min_event_link.yaml` (link_down/link_up outcome records), `min_explicit_line.yaml` (explicit `links` topology, a 3-host line where link_down/link_up actually cuts and restores the get path), `min_prefix_routes.yaml` (`prefix_routes` static prefix-to-host FIB route announcement, independent of put/pubsub_pub publishers, verified via a `debug.artifacts: [fib_dump]` cefstatus capture), `min_monitoring.yaml` (monitor.json), `min_ccninfo.yaml` (ccninfo path/cache trace + ccninfo monitoring), `min_compute.yaml` (compute_call tri-state — unreachable endpoint records outcome=skipped-no-result), `min_host_apps.yaml` (host_apps: per-host long-running process, launched after cefnetd/csmgrd and stopped before teardown, each host's marker file sharing the same t0_ms), and `min_host_app_restart.yaml` (host_app_restart: stops and restarts one host's host_apps process mid-experiment, with its marker file proving a second, distinct process started), plus a `connect` ConnectScenario (ceforeemu-connect) plain-mesh smoke run. Use when Codex needs to validate recent code changes, reproduce a failing test, or sanity-check this repository before or after edits.
---

# Cefore Run Tests

## Overview

Use this skill to run the narrow pytest suite and the config-driven smoke checks together. Prefer the bundled script instead of rebuilding commands by hand.

## Workflow

1. Work from the repository root or pass `--repo-root`.
2. Use the repo venv interpreter and keep ad hoc shell commands prefixed with `rtk`, because this repository requires it.
3. Run the bundled helper from the active skill directory. For the repo-local copy:

```bash
./.venv/bin/python3 .claude/skills/cefore-run-tests/scripts/run_cefore_checks.py --repo-root .
```

For the home-skill copy:

```bash
./.venv/bin/python3 ~/.codex/skills/cefore-run-tests/scripts/run_cefore_checks.py --repo-root .
```

4. Use focused modes when needed. Replace the script path with the copy you are using:

```bash
./.venv/bin/python3 <skill-dir>/scripts/run_cefore_checks.py --repo-root . --skip-smoke
./.venv/bin/python3 <skill-dir>/scripts/run_cefore_checks.py --repo-root . --skip-pytest
./.venv/bin/python3 <skill-dir>/scripts/run_cefore_checks.py --repo-root . --configs min_pubsub min_mixed
```

5. To run the smoke cases on the ceforeemu-net backend instead of Mininet, pass the binary. Every case then gets `--ceforeemu-net PATH`, the validation stays the same, and each case ends with a best-effort `ceforeemu-net down`:

```bash
./.venv/bin/python3 <skill-dir>/scripts/run_cefore_checks.py --repo-root . --skip-pytest \
  --ceforeemu-net /path/to/ferrocef/target/release/ceforeemu-net
```

6. To run the disaster cases' content events (get, put, pub/sub, ccninfo) on the native runner instead of the CLI tools, pass `--native-content-runner PATH` (a `ceforeemu-runner` binary). The validation stays the same, because the runner must not change what a run records. It combines with `--ceforeemu-net`:

```bash
./.venv/bin/python3 <skill-dir>/scripts/run_cefore_checks.py --repo-root . --skip-pytest \
  --ceforeemu-net /path/to/ferrocef/target/release/ceforeemu-net \
  --native-content-runner /path/to/ferrocef/target/release/ceforeemu-runner
```

## What The Script Verifies

- `tests/` — the full unit suite (the integration placeholder and the
  root/env-gated synthetic tests skip themselves without root)
- `config/examples/min_putget.yaml`
- `config/examples/min_putget_class_a.yaml` (Class A 10.0.0.0/16 — guards the ifconfig classful-netmask regression)
- `config/examples/min_pubsub.yaml`
- `config/examples/min_pubsub_verify.yaml`
- `config/examples/min_empty.yaml`
- `config/examples/min_mixed.yaml`
- `config/examples/min_event_putget.yaml`
- `config/examples/min_event_pubsub.yaml`
- `config/examples/min_ccninfo.yaml` (ccninfo path/cache trace + ccninfo monitoring)
- `config/examples/min_compute.yaml` (compute_call tri-state: with no bridges/ext the topology-isolated TEST-NET-3 endpoint is unreachable and must record `outcome=skipped-no-result`)
- `config/examples/min_host_apps.yaml` (host_apps: per-host long-running process; each host's `debug/node_dirs/hN/host_app_marker` must exist and share one t0_ms)
- `config/examples/min_host_app_restart.yaml` (host_app_restart: stops and restarts one host's host_apps process mid-experiment; its marker file proves a second, distinct process started, and its per-life log files prove `_life_log()`'s suffixing live)
- `connect` — ConnectScenario plain-mesh run (`ceforeemu-connect`, no config)

The disaster smoke configs validate `results.json` contents after each run instead of only trusting exit codes. The `connect` case is different: ConnectScenario (`ceforeemu-connect`) has no `--results-json` and writes no `results.json`, so it is validated by exit 0 plus the topology PNG that proves the configure stage completed (mesh built, daemons started, FIB applied). It is run via `python -c "from src.runtime.external_net import main; main()" --hosts 3 --switches 2 --seed 42 --no-cli --no-script-log` because `ceforeemu-connect` is only registered as a console script after `pip install -e .`. Expected result shapes are summarized in `references/test-matrix.md`.

Disaster content configs that opt in also run `python -m src.log.cli <run_dir> --stdout` and require non-empty canonical-parse CSV output with `label` and `success` columns. 2026-07-03 artifact-layout: this guards the writer/parser filename drift class that previously left `ceforeemu-log` dead for disaster logs.

## Failure Handling

If pytest fails, stop and report the failing test names.

If smoke fails before the scenario starts, check these prerequisites and report which one is missing:

- `sudo -n` access
- Cefore commands installed on the machine
- Mininet available to the selected interpreter
- `sample-putfile` present at the repo root

If a smoke run completes but validation fails, include:

- the config name
- the command that was run
- the artifact base directory printed by the helper
- the parsed `results.json` mismatch

## Sandbox & Privileges

If you are running under the Claude Code sandbox, mind these constraints:

- **The smoke phase requires the sandbox to be OFF.** It launches Mininet as root via `sudo -n`, but the sandbox sets the `no_new_privs` flag, which blocks `sudo` from becoming root. Run smoke with the sandbox disabled. The pytest phase needs no privileges and runs fine under the sandbox.
- **Default output base now honors `$TMPDIR`.** Under the sandbox, `/tmp` is not writable, so the default lands in `$TMPDIR` (e.g. `/tmp/claude-xxxx`) and pytest-only runs with no extra flags. Only on the rare environment where `$TMPDIR` is unset, pass `--output-base "${TMPDIR:?}/cefore-run-tests"`. Do not pass a bare `/tmp/...` path to `--output-base` under the sandbox — it is not writable.
- **The helper runs `sudo -n mn -c` automatically** before the smoke phase and after each config (best-effort, non-fatal). You do not need to run `mn -c` by hand between configs.

## Notes

Use `--output-base /tmp/some-dir` to control where smoke artifacts land.

Use `--cleanup` only when the run passed and you do not need logs afterward. Smoke artifacts are created via `sudo`, so they are root-owned; `--cleanup` (a non-root `shutil.rmtree`) may fail to remove them — run `sudo rm -rf <output-base>` if needed.

Read `references/test-matrix.md` when you need the exact expected outcomes for each config.

### Optional step: compute_call ok-path synthetic tests (root, not run by the script)

`tests/synthetic/test_compute_ok_path_synthetic.py` proves the compute_call **ok** path
(HTTP 2xx → output_file → cefputfile → another host's cefgetfile, byte-identical) on real
Mininet + Cefore. The script's pytest phase runs without root, so these tests always skip
there; run them by hand after a change to compute_client / scheduler / provisioning / FIB, and the
HPC variant after any change to bridge_root (it is the only live coverage of setup_bridges / add_host_route):

```bash
sudo env CEFEMU_SYNTHETIC_ROOT=1 PYTHONDONTWRITEBYTECODE=1 \
  .venv/bin/python3 -m pytest -p no:cacheprovider tests/synthetic/test_compute_ok_path_synthetic.py
```

The HPC variant (`test_compute_ok_path_hpc.py`) additionally needs
`CEFEMU_COMPUTE_ENDPOINT=http://<host>:18080/api/process` with `tools/compute_echo_server.py`
running on that host; see `docs/runbooks/compute-ok-path.md`. **Never run either while the smoke
phase is running**: they share cefnetd's fixed `/tmp/cef_*` sockets, and their teardown's
`kill_cef_processes` (`pkill -f`) stops every Cefore process on the machine.
