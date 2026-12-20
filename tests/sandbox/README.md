# Syncerate sandbox tests

End-to-end tests that run the real Syncerate CLI (or the PyInstaller executable)
against **real ZFS pools, Sanoid/Syncoid and an OpenSSH server**. They cover what
the unit tests in `tests/` can only simulate: real `zfs send`/`receive`, real SSH
authentication prompts, real failure messages from ZFS and Syncoid, and real
process behaviour such as a dropped SSH connection.

The normal test suite is unaffected:

```bash
python3 -m unittest discover -s tests -v
```

This folder deliberately has no `__init__.py`, so that command does not discover
it. The sandbox tests also skip themselves unless `SYNCERATE_SANDBOX=1` is set and
the sandbox is ready, so other test runners that do collect them just skip them.

## Use a disposable machine

`sandbox_env.sh setup` changes the system it runs on. Use a throwaway VM or
container. It refuses to run unless `SYNCERATE_SANDBOX_CONFIRM=yes` is set and it
runs as root. It creates:

| Item | Name / location |
| --- | --- |
| ZFS pools (file-backed) | `syncerate_sbx_src` (512 MB), `syncerate_sbx_dst` (512 MB), `syncerate_sbx_tiny` (96 MB, for out-of-space tests) |
| Pool images, mountpoints, keys, logs | `/var/tmp/syncerate-sandbox` (override with `SYNCERATE_SANDBOX_DIR`; it must not contain whitespace because it is written into `sshd_config`. The project folder and the Python interpreter path may contain spaces.) |
| SSH server | `sshd` on `127.0.0.1:2222` with its own config, host key and PID file (override port with `SYNCERATE_SANDBOX_SSH_PORT`) |
| SSH client keys | an unencrypted key and a passphrase-protected key (random passphrase, mode 0600) |
| Test account | `syncerate-sbx` with a random password, and `/etc/sudoers.d/syncerate-sbx` allowing only `zfs` and `zpool` |

`teardown` stops that sshd, destroys **only** those three pools, and only when
every vdev is an image file inside the sandbox directory (retrying while a pool is
busy). It then removes the account, the sudoers file and the sandbox directory.
Every step runs even if an earlier one fails; if a pool cannot be destroyed,
teardown exits non-zero and keeps the pool images so the pools can be removed later.
A zfs-fuse daemon is stopped only if `setup` started it. A pool with a sandbox name
that is not backed by sandbox images is never touched.

Kernel ZFS is used when `/dev/zfs` exists. Otherwise `zfs-fuse` (userspace ZFS) is
started, which also works in containers and VMs without ZFS kernel support.

## Running

```bash
# One command: install packages (Debian/Ubuntu), set up, test, tear down.
sudo SYNCERATE_SANDBOX_CONFIRM=yes tests/sandbox/run_sandbox_tests.sh --install

# Test the standalone executable instead of the Python source.
sudo SYNCERATE_SANDBOX_CONFIRM=yes tests/sandbox/run_sandbox_tests.sh --binary

# Step by step.
sudo tests/sandbox/sandbox_env.sh install
sudo SYNCERATE_SANDBOX_CONFIRM=yes tests/sandbox/sandbox_env.sh setup
sudo SYNCERATE_SANDBOX=1 python3 -m unittest -v tests.sandbox.test_sandbox_e2e
sudo SYNCERATE_SANDBOX=1 python3 -m unittest -v tests.sandbox.test_sandbox_e2e.SshTests
sudo SYNCERATE_SANDBOX_CONFIRM=yes tests/sandbox/sandbox_env.sh teardown
tests/sandbox/sandbox_env.sh status
```

The Python interpreter needs `pexpect`; MQTT tests also need `paho-mqtt` (set
`PYTHON=/path/to/python` for `run_sandbox_tests.sh`). No test contacts anything
outside 127.0.0.1: MQTT tests use the loopback broker fixture from
`tests/test_mqtt_compatibility.py`, and mail goes to a fake `mail` command that
records the subject, recipient, attachments and body.

## What is covered

| Area | Scenarios |
| --- | --- |
| Replication | TOML, dataset lists and logs in a folder whose path contains spaces; full then incremental sends; one source to two destinations (warning without, three healthy runs with distinct `--identifier`s); dataset names with spaces; per-destination Syncoid arguments; recursive child datasets; Sanoid snapshots with `--no-sync-snap`; `--quiet` (transfer reported as unavailable); measured transfer totals; file-level SHA-256 comparison of source and destination |
| Safety | dry run changes nothing and skips `SystemAction`; mismatched lists transfer nothing; diverged target ("no snapshots matching") stops the run with exit 2 by default and the mail names the pair, and with `ContinueOnNoMatchingSnapshots = true` the target stays untouched while the next pair replicates byte-identically, the run fails with exit 2 and `SystemAction` does not run; a second run of the same TOML is rejected (exit 13) while the first completes; `SystemAction` only after a real success; cron-style PATH without `/usr/sbin` |
| SSH | remote source and destination; unencrypted key; encrypted key with configured passphrase, with typed passphrase (`PassWord = "Ask"`), and without one (exit 5); private `ssh-agent`, including key lifetime expiry and reload between pairs; password authentication with sudo elevation; wrong password (exit 5); unknown host key prompt; connection refused (exit 7); connection timeout (exit 6) |
| ZFS failures | missing source dataset, stop and continue (exit 8); missing destination parent (exit 8); recursive child that disappears mid-run (exit 8); destination out of space, local and over SSH (exit 12); no resume support (exit 4 / continue); dropped SSH connection with and without Broken Pipe retry; a pair whose every attempt is dropped is skipped with `ContinueOnBrokenPipe = true` while the next pair still replicates byte-identically (exit 2, no `SystemAction`, failure mail lists the pair), and `BrokenPipeMaxDatasets = 1` stops the run before the next pair |
| Notifications | success mail with `.log`/`.out` attachments; legacy retained MQTT, Home Assistant availability and JSON status for success and failure; live MQTT during a real transfer (counters, retained last result, events, valid Home Assistant entity IDs); unreachable live broker |

Every run is additionally checked for hidden Python tracebacks and logging
errors, and every test cleans up its own datasets.

## Limits

- With zfs-fuse the pools are ZFS pool version 23: there is no resumable receive
  and no send-size estimate (Syncoid prints `(~ UNKNOWN)`). Resume-related
  recovery paths (stale receive state) cannot be exercised; on kernel ZFS the
  "no resume support" test skips itself.
- SSH runs over loopback, so real network latency, packet loss and long-distance
  timeouts are approximated (a dropped connection is simulated by terminating the
  `ssh` transport process; a timeout by a listener that never sends a banner).
- Transfers are small (up to 120 MB) to keep the suite fast.
