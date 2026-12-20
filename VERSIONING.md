# Syncerate versioning

Syncerate uses three-part versions in the form:

```text
major.minor.patch
```

Every created release increments by exactly `0.0.1` unless a larger version change is explicitly requested.

The patch number rolls over as follows:

```text
0.0.98 -> 0.0.99 -> 0.1.0
```

It must never become `0.0.100`.

## 0.4.61 — 2026-12-20

Previous version: `0.4.60`.

- Added (configuration): optional `[runtime].ContinueOnNoMatchingSnapshots` (native Boolean, default `false`). It applies when Syncoid refuses a pair with `Target <destination> exists but has no snapshots matching with <source>!` ("Cowardly refusing to destroy your existing target") and exits 2. With `true`, Syncerate records the pair as failed and continues with the next pair; when the list has finished the run still fails with exit code `2`, the new failure mail (`Error running Syncerate.py - Target has no matching snapshots`) and the MQTT JSON `failed_datasets` list every refused pair with Syncoid's message, the legacy retained MQTT success message is not sent, and `SystemAction` does not run. Nothing is destroyed in either mode.
- Bug fix: up to 0.4.60 this refusal was reported as an "unknown Syncoid crash" and always stopped the whole dataset list, so one diverged destination prevented every later pair from being backed up. The failure mail and MQTT JSON did not say which pair was refused or why.
- Changed (reporting, option omitted or `false`): the stop, exit code `2`, error kind and mail subject (`Syncoid error occurred`) are unchanged, but the log names the refusal, the mail body lists the refused pair with Syncoid's message and how to fix it, and the MQTT JSON `failed_datasets` now contains that pair. A mail for a later failure in the same run (for example exit `8`) also lists refused pairs.
- Detection: matches Syncoid's exact wording, checked against upstream Syncoid 2.2.0 (one `CRITICAL ERROR: Target ...` line on standard output) and 2.3.0 (`CRITICAL ERROR:` followed by a tab-indented `Target ...` line on standard error), and reproduced with the Debian/Ubuntu `sanoid 2.3.0-1` package. Only the full sentence together with Syncoid's exit status `2` qualifies; recursive child refusals and an unterminated final line are recognized. If a missing dataset/pool is reported by the same Syncoid process, `ContinueOnMissingDataset` still decides, and the pair is reported under both reasons.
- Configuration compatibility: existing TOML files need no change; omitting the option keeps 0.4.60 behaviour. The schema now has 41 options and `config/example-Syncerate.toml` documents the new one.
- Tests: new `tests/test_no_matching_snapshots.py` (13 tests, real child processes, fake `mail`, loopback MQTT broker, a cron-style CLI run from folders with spaces, and one test that drives the installed Syncoid with a read-only stand-in `zfs`). The runner, configuration, payload, `main()` and CLI tests fail on 0.4.60; three are labelled guard tests. `tests/test_config.py` expects 41 options. Sandbox: `test_diverged_target_is_reported_as_failure()` also checks exit 2 and the pair in the mail, and new `test_diverged_target_continues_with_option_and_still_fails()`.
- Documentation: README (option table, a "Target exists but has no matching snapshots" section with how to fix it, runtime-failure table, exit code `2`, mail and MQTT sections, sources), `config/example-Syncerate.toml`, `commented_code_map.md`, `tests/sandbox/README.md` and this file.
- Version: advanced source, build-script expectation and packaging-test expectation by exactly 0.0.1 to `0.4.61`, and rebuilt `dist/Syncerate` with the pinned build requirements.

## 0.4.60 — 2026-12-17

Previous version: `0.4.59`.

Test-suite fix only. No application behaviour, configuration option, command-line flag or exit code changed.

- Bug fix (tests): three tests in `tests/test_notifications.py` ran `main()` with a configuration whose path was the relative `test.toml`. `main()` takes its real per-TOML lock beside that path, so each test run left a `test.toml.lock` file in the folder the suite was started from, usually the project folder. The file was gitignored and harmless, but it could end up in a hand-made archive and made test runs leave state behind. `NotificationTests.mqtt_config()` now places the configuration path in a private temporary folder for each test.
- Tests: new `tests/test_suite_hygiene.py` runs every normal test module that calls `main()` or the CLI in a child process started in an empty temporary folder, and requires that folder to stay empty. It fails on 0.4.59 (`['test.toml.lock'] != []`) and passes on 0.4.60. The normal suite now has 240 tests.
- Documentation: `commented_code_map.md` (the new test module and the changed test helper) and this file.
- Version: advanced source, build-script expectation and packaging-test expectation by exactly 0.0.1 to `0.4.60`, and rebuilt `dist/Syncerate` with the pinned build requirements.

## 0.4.59 — 2026-12-17

Previous version: `0.4.58`.

Requested feature: after a dataset pair has used all its Broken Pipe retries, Syncerate can continue with the next pair. An optional limit stops the run after a set number of such pairs.

- Added `[runtime] ContinueOnBrokenPipe` (Boolean, default `false`). With `true` and `RetryBrokenPipe = true`, a pair that exhausts its Broken Pipe retries is recorded as skipped and the list continues with the next pair. The run still ends as a **failure with exit code `2`**, because the skipped pairs were not replicated. Failure mail (new subject `Error running Syncerate.py - Broken Pipe retries exhausted`), MQTT failure JSON and the live monitor report it, and `SystemAction` is not run. The default `false` keeps the 0.4.58 behaviour of stopping the whole run at the first exhausted pair, so existing configurations are unchanged.
- Added `[runtime] BrokenPipeMaxDatasets` (non-negative integer, default `0` = no limit). With `ContinueOnBrokenPipe = true`, the run stops with exit code `2` once this many pairs have been skipped after Broken Pipe, and later pairs are not started. Only pairs whose retries were all exhausted count; a pair that succeeded on a retry does not.
- Every step is written to the terminal and to the `.log`/`.err` files as before: `Broken Pipe retries exhausted for ...`, `Skipping this dataset pair and continuing ...` (or `stopping the run` at the limit), and at the end the list of skipped pairs and the exit code. The final run summary counts skipped pairs as failed.
- If a recognized missing dataset/pool is also recorded, the run keeps its more specific exit code `8`. Its message, log, mail and MQTT `failed_datasets` also list the pairs skipped after Broken Pipe. Out of space (exit `12`), authentication, connection and other fatal errors still stop the run at once.
- MQTT JSON: on these failures, each skipped pair is listed in `skipped_datasets` and also in `failed_datasets` with the reason `Broken Pipe retries exhausted; dataset skipped.` `warning` is now only `true` on a successful run. No earlier run could set it on a failure, because the skipped-pair list was never filled in 0.4.58.
- Configuration safety: both options are validated (wrong type or a negative value is a configuration error, exit 2, before any work). Setting them where they have no effect, such as `ContinueOnBrokenPipe = true` with `RetryBrokenPipe = false`, logs a startup **warning** and shows it in the dry-run report; it does not refuse to run. The dry-run report has a new `Broken Pipe policy` line.
- Reused the success-path skipped-pair list (`ReplicationSummary.broken_pipe_failed_datasets`), unused since retry exhaustion became fatal. Added `broken_pipe_policy_text()`, `broken_pipe_policy_warnings()` and `_skip_broken_pipe_pair()` in `syncoid_runner.py`, `format_broken_pipe_failures()` in `logging_setup.py`, a `broken_pipe` error kind in `app.py`, and a Broken Pipe failure branch in `MailTo()`.
- Tests: new `tests/test_broken_pipe_continuation.py` (12 tests, real child processes; includes a run of `Syncerate.py` as a child with a short `PATH`, no TTY, closed stdin, C locale, invalid UTF-8 output and folders with spaces). Eleven fail on 0.4.58 and pass on 0.4.59; one is a labelled guard test for the unchanged default. Schema guard counts updated from 38 to 40 options. Two new sandbox scenarios (37 in total) drop every SSH attempt of one pair on real ZFS: one checks that the next pair still replicates byte-identically, the other that `BrokenPipeMaxDatasets = 1` stops the run. They were written but not run for this release.
- Documentation: README (new options, a "Continue with the next dataset after Broken Pipe" section, failure table, exit codes, MQTT JSON note, dry-run report), `config/example-Syncerate.toml` (both options with all values explained), `commented_code_map.md`, `tests/sandbox/README.md` and this file.
- Version: advanced source, build-script expectation and packaging-test expectation by exactly 0.0.1 to `0.4.59`, and rebuilt `dist/Syncerate` with the pinned build requirements.

## 0.4.58 — 2026-12-06

Previous version: `0.4.57`.

Fix for building and testing from a project folder whose path contains spaces (for example `~/Source/3 - my copy/Syncerate`). No application behaviour, configuration option, command-line flag or exit code changed.

- Bug fix: `build-pyinstaller.sh` ran the freshly built executable for its `--version` check as an unquoted `$EXECUTABLE`, so a project path with spaces was split into words and the build ended with `No such file or directory` after PyInstaller had already succeeded. The executable is now quoted. A ShellCheck run (0.9.0) found no other quoting problems; ShellCheck does not report an unquoted variable used as the command name, so a dedicated test now checks every shell script for that.
- Tests: `tests/test_packaging.py` now also runs the build wrapper (with its fake PyInstaller) from a folder whose path contains spaces, asserts the quoted version check, and statically rejects `$VAR ...` / `$($VAR ...)` command words in every shell script.
- Test fix: the privacy test skipped only virtual environments named `venv`/`.venv`, so a venv with another name inside the project (such as `venv with spaces`) had its third-party packages scanned and failed the test. Virtual environments are now recognised by their `pyvenv.cfg` marker, with a regression test.
- Sandbox: the fake `mail` command used the Python interpreter path as its `#!` line, which cannot contain spaces; it is now a small `/bin/sh` launcher that quotes the path. Configuration, lists and logs can be placed in a sub-folder, and a new scenario runs Syncerate with its TOML, dataset lists and `LogDestination` in a folder with spaces (35 scenarios). `SYNCERATE_SANDBOX_DIR` itself must not contain whitespace (it is written into `sshd_config`); both scripts now say so clearly. Teardown waits for a zfs-fuse daemon it started to exit, and setup waits out a daemon that is still shutting down, so an immediate teardown-then-setup no longer fails with "ZFS is not responding".
- Verified from a folder named like the reported one, with the virtual environment inside it: the real PyInstaller build succeeds, all 227 normal tests pass, and all 35 sandbox scenarios pass with both the Python source and that executable.
- Version: advanced source, build-script expectation and packaging-test expectation by exactly 0.0.1 to `0.4.58`, and rebuilt `dist/Syncerate`.

## 0.4.57 — 2026-12-06

Previous version: `0.4.56`.

Sandbox audit release: Syncerate was run end-to-end against real ZFS pools, Sanoid/Syncoid 2.2.0 and a real OpenSSH server. No configuration option, command-line flag, exit-code meaning or safety policy changed.

- Bug fix: Syncoid 2.2.0 (the version packaged in Ubuntu 24.04 and Debian 12) reports a missing source dataset as `ERROR: cannot open '...': dataset does not exist`. Only the `CRITICAL ERROR:` prefix was recognized, so a missing source ended as an unknown Syncoid crash (exit 2) instead of exit 8, the failure was not listed as a missing dataset, and `ContinueOnMissingDataset = true` was ignored (later pairs never ran). The plain `ERROR:` prefix is now accepted; the rest of the line must still be a definitive missing-dataset/pool diagnostic.
- Bug fix: when the Syncoid executable could not be started (for example `syncoid` under cron's `PATH=/usr/bin:/bin`, which lacks `/usr/sbin`), the run ended with "Unhandled script error" and a Python traceback. It now ends with exit 2 and a clear message naming the searched PATH and the absolute-path fix. The dry-run report shows whether the Syncoid executable was found (informational; the dry run itself still succeeds).
- New warning: replicating one source dataset to several destinations without a distinct Syncoid `--identifier` per destination failed on real ZFS (sync snapshot names collide within one second: `dataset already exists`; and each run pruned the other destination's incremental base). Syncerate now logs a warning at startup and shows it in the dry-run report, unless distinct identifiers or `--no-sync-snap` are used. It is a warning, not an error, so existing configurations keep running. README documents the per-destination `--identifier` fix.
- Tests: added `tests/sandbox/` with an optional end-to-end suite (34 scenarios) and the environment script that creates two (plus one small) file-backed ZFS pools, Sanoid/Syncoid and a private sshd on 127.0.0.1; it uses kernel ZFS when available and otherwise zfs-fuse. All 34 pass with both the Python source and the rebuilt executable. Teardown retries busy pools and always completes the remaining cleanup. The normal `python3 -m unittest discover -s tests` suite does not discover it, and the tests skip themselves unless the sandbox is set up.
- Tests: added `tests/test_sandbox_findings.py` (8 tests) and two exact Syncoid 2.2.0 messages to `tests/test_syncoid_runner.py`, so all three findings are also covered in the normal suite without ZFS.
- Documentation: README (sandbox suite, absolute `SyncoidCommand` path for scheduled runs, Syncoid 2.2.0 message format, test command table), `tests/sandbox/README.md`, `commented_code_map.md` (new functions, the widened pattern, every sandbox script and function) and this file.
- Version: advanced source, build-script expectation and packaging-test expectation by exactly 0.0.1 to `0.4.57`, and rebuilt the Linux x86-64 standalone `dist/Syncerate` from this source with the pinned build requirements.

## 0.4.56 — 2026-12-06

Previous version: `0.4.55`.

Full code review release. Every module was reviewed against the code map, and each defect below was reproduced with a real scenario before it was fixed. No configuration option, command-line flag, exit code or replication safety policy changed.

- Bug fix (live MQTT): the live "Failed datasets" value counted the pair that was still transferring as failed, so a healthy run reported 1 failure during every transfer. In-progress pairs are now excluded; real failures and final results are unchanged.
- Bug fix (live MQTT): the final live result and retained last result were published only after `SystemAction` returned. A shutdown or reboot action ended the process first, so Home Assistant never received the success and the heartbeat-lost alert fired instead. The live result is now published and flushed after success mail/MQTT and before `SystemAction`.
- Bug fix: Syncoid/SSH output that was not valid UTF-8 (for example a Latin-1 login banner) raised an unhandled decode error and aborted the run with exit 2. Undecodable bytes are now replaced; the same applies to the `ssh-add` child.
- Bug fix (performance): pexpect kept every pv/mbuffer progress redraw in its search buffer and re-scanned the whole buffer on each read, so CPU use grew with transfer duration (about 0.35 s per read after 12 hours of output). Progress redraws ending in a lone carriage return are now consumed as they arrive. Error, prompt, warning and out-of-space detection, the `.out` log and byte accounting are unchanged.
- Bug fix: `.log`/`.err` files followed the system locale encoding while the mail builder read them as UTF-8. Under a Latin-1 locale, non-ASCII text such as a Danish backup comment stopped the success or failure email from being sent; under an ASCII locale those log lines were dropped. Log files are now always UTF-8, and the mail builder tolerates undecodable bytes.
- Bug fix: a UTF-8 byte-order mark at the start of a dataset list became an invisible part of the first dataset name, which then failed at run time. Dataset lists now ignore a byte-order mark.
- Compatibility (Home Assistant): Home Assistant 2026.4 and newer ignore the `object_id` discovery key, so live sensors were created with generic entity IDs. Discovery now also publishes a valid `default_entity_id` (`sensor.syncerate_<backup_id>_<sensor>`, with characters that entity IDs do not allow, such as `-`, replaced by `_`). `unique_id` is unchanged, so already-registered entities keep their IDs.
- Behaviour fix: `SystemAction` waited 120 seconds for the success email even when `SendMailOnSuccess = false` meant no email was sent. The delay now only follows a sent success email.
- Tests: added `tests/test_review_regressions.py` (19 tests). 14 of them fail on 0.4.55 and all pass on 0.4.56; the other 5 are safety checks proving out-of-space, missing-dataset, password-prompt and warning detection still work right after progress output.
- Documentation: updated README (live counters, result timing, Home Assistant entity IDs, dataset-list encoding, log encoding, mail delay, test command table), `commented_code_map.md` (all changed functions and the new test module) and this file.
- Version: advanced source, build-script expectation and packaging-test expectation by exactly 0.0.1 to `0.4.56`, and rebuilt the Linux x86-64 standalone `dist/Syncerate` from this source with the pinned build requirements.

## 0.4.55 — 2026-12-06

Previous version: `0.4.54`.

Privacy and repository-hygiene release. No application code, configuration option, command-line flag, default, safety check, replication behavior, notification policy or exit code changed.

- Privacy: replaced a private-network IP address in a test fixture's simulated OpenSSH known-hosts warning with a documentation-reserved address. The test's purpose (a known-hosts warning stays nonfatal) is unchanged.
- Privacy: replaced ZFS pool and dataset names in README examples and in `config/example-source-file` / `config/example-dest-file` with clearly fictional names (`tank`, `backuppool`, `other-pool`, `Example-App`, `Example-Media`, `Example-Metrics`, sequential `Example-Dataset-NN`). The examples demonstrate the same syntax, including names with spaces, per-destination arguments, remote destinations and the matching/mismatching pair rules.
- Privacy: replaced two MQTT topic segments in the Home Assistant daily-backup automation example that named other locally used tools with generic example names.
- Privacy: replaced a weak literal MQTT username/password pair in a README configuration example with clearly identifiable placeholders that cannot accidentally work as real credentials.
- Privacy: stripped embedded metadata (display colour profile naming a monitor model, XMP capture data) from both Home Assistant screenshots. Pixel content is unchanged.
- Privacy: removed a hardcoded Google site-verification account token from the GitHub Pages layout. The `<meta>` tag is now emitted only when `google_site_verification` is set in the site configuration.
- Removed `VERIFICATION.md` and `PACKAGE_MANIFEST.json` from the distributed project: they were internal release-verification records, which are not distributed. Release history remains in this file.
- Repository hygiene: extended `.gitignore` to cover environment files, credentials and keys, runtime state/PID/lock files, databases and dumps, crash dumps, coverage/tox caches, virtual environments, distribution archives, OS/editor files and internal audit/verification reports. All previous rules are kept, and the example TOML and `dist/README.md` stay explicitly allowed.
- Tests: added `tests/test_privacy_hygiene.py` (five local-only regressions): documentation/loopback-only IPv4 addresses in text files, no metadata chunks in PNGs, no literal site-verification token, no internal report files, and required `.gitignore` coverage.
- Documentation: updated README (version, examples, test command table), `commented_code_map.md` (new test module, `.gitignore`, layout and screenshot notes, corrected stale 31-option references to the current 38) and this file.
- Version: advanced source, build-script expectation and packaging-test expectation by exactly 0.0.1 to `0.4.55`, and rebuilt the Linux x86-64 standalone `dist/Syncerate` from this source with the pinned build requirements.

## 0.4.54 — 2026-10-26

Previous version: `0.4.53`.

- Audited every MQTT implementation: live client and its callbacks/reconnect/Discovery/heartbeats/events/retained results, legacy retained success and Home Assistant availability, JSON success/failure/dry-run publishing and duplicate-rejection events. Confirmed the single/multiple one-shot publishers already use shared Paho 1.x/2.x helper interfaces and retained those implementations.
- Updated the existing live monitor to detect CallbackAPIVersion support: use the original constructor on Paho 1.x and explicitly select callback API VERSION2 on 2.x. Kept client_id a keyword to avoid the changed positional constructor meaning. Added optional trailing connect/disconnect callback parameters for the legacy/new callback arities; no broad exception-based constructor fallback masks other failures.
- Preserved MQTT authentication, default wire protocol, topics, payloads, QoS/retention, independent notification switches, asynchronous monitoring/bounded shutdown, duplicate-owner isolation and original exit/error policies. No config option, flag, safety default or ZFS/replication behavior changed.
- Added six compatibility regressions: strict legacy constructor/callback behavior, both refusal/disconnect shapes, non-retried constructor failure, actual packet-level legacy/JSON/dry-run/failure routing and auth, live Discovery/heartbeat/progress/reconnect/result/events, and duplicate events. Tests use an isolated localhost MQTT 3.1.1 fixture and actual Paho installations, with bounded waits and teardown.
- Updated current-use README, complete TOML comments and function/command map for automatic 1.x/2.x support, tested versions, source-versus-bundled Paho and test commands. Kept all 38 option values and both exact user disclaimers. Incremented authoritative version/build/test expectations by exactly 0.0.1 and rebuilt the executable with pinned Paho 2.1.0.
- Recorded the actual test matrix, compile/CLI/build checks and limitations in VERIFICATION.md. Updated PACKAGE_MANIFEST.json and clean zip verification against both the preceding 0.4.53 release and the original supplied project; every required original file path is preserved.

## 0.4.53 — 2026-10-26

Previous version: `0.4.52`.

- Inspected every project component before editing: entry point/package, process and credential handling, advisory locking, notifications/live monitor, build recipe, examples, screenshots, tests and existing release records. Preserved every original file path.
- Advanced the source version and build/test version expectations by exactly 0.0.1. Extended existing CLI help with dry-run log/live-MQTT side effects and the limits of local-only validation; no flags, configuration defaults, replication logic or safety policies changed.
- Corrected README standalone/version contradictions and exit-code 8's default-stop versus opt-in continuation description; expanded its main configuration example to all 38 options. Documented the current Paho 2.x live-monitor requirement, Linux runtime, dry-run side effects, integration assets, automation dry-run filtering, and purposes of guide commands. Kept README focused on current usage and retained both user-supplied disclaimers, including the exact non‑production spelling.
- Updated complete config comments for shared broker use, live-monitor dependency, fatal Broken Pipe retry exhaustion and best-effort post-success shell actions without changing example values.
- Updated the current function/command map and test tree, added missing nested-function explanations and corrected a stale test name/Boolean description. Kept VERSIONING.md as the existing canonical change ledger, avoiding a second case-sensitive copy that could diverge.
- Rebuilt and verified the standalone executable from this release's source using the pinned requirements. Refreshed VERIFICATION.md and PACKAGE_MANIFEST.json with checks, limitations, original/archive hashes, file preservation and cache exclusion evidence.

## 0.4.52

Previous version: `0.4.51`.

- Extended the existing `TransferByteCounter` parser to extract each Syncoid stream's rounded estimate, observed bytes, approximate percentage and reported bytes/second. Syncoid estimate labels use binary scaling; pv units retain their binary/decimal meaning, and comma/period decimals are supported. Percentages above 100% remain visible; unknown/zero estimates do not cause division errors or invented completion.
- Attached the counter to Pexpect's read-only `logfile_read` stream instead of feeding it only after an error/prompt/EOF match. This makes measurements available while a long transfer is still running, without consuming matcher input, adding polling timeouts, changing credential writes or duplicating byte accounting. Transfer-start recognition is anchored so warning/debug examples cannot reset a real stream. New read-stream adapter methods `write`/`flush` retain partial chunks until CR/LF or EOF.
- Added best-effort `transfer_callback` plumbing through app, replication runner and individual attempts. `LiveBackupMonitor.transfer_progress()` caches measurements under its existing lock; heartbeats include them without per-line MQTT traffic. A new pair, stream or retry clears stale measurements. Progress callback failures are contained and disabled for that attempt; existing ZFS safety, locking, retry policy, mail, legacy MQTT, success and failure paths are preserved.
- Added four HA Discovery sensors on the existing backup device/status topic: estimated size, transferred bytes, progress percentage and transfer speed. Their live expiry/retention matches the existing sensors. Progress attributes carry the full current Syncoid heading and last counter-observation time. Terminal/live retained results keep the latest measurements without forcing 100%.
- Updated current-use README, all affected function-map descriptions, CLI help and configuration comments (all 38 options unchanged). Added transfer-progress regression coverage for the supplied output, chunking/CR/EOF, units, over-estimate results, unknown data, recursive resets, callback failure, Discovery, retry resets and a real child that cannot exit until a heartbeat reports its progress. Made the existing help-content test insensitive to terminal-width line wrapping.
- Updated source and build expectations to 0.4.52 and rebuilt the Linux x86-64 standalone `dist/Syncerate` with the project's pinned dependencies. The existing executable path now contains this release; no original project paths are removed. Full compile/CLI/build/archive checks and exact original-file accounting are recorded in `VERIFICATION.md` and `PACKAGE_MANIFEST.json`.

## 0.4.51

Previous version: `0.4.50`.

- Added optional **independent per-TOML live MQTT reporting** with a canonical-TOML-plus-hostname stable topic ID, separate user-friendly `LiveBackupName` (fallback existing `BackupTitle`, then `.toml` stem), unique per-run ID, and non-retained `syncerate/<id>/status` heartbeats every 60 seconds by default. Multiple different TOML configurations can report simultaneously without sharing state; the original flock lock still prevents duplicate owners.
- Added retained Home Assistant MQTT Discovery for eight expiring live sensors (running state, current pair, total/completed/failed counts, bytes from completed attempts, runtime and heartbeat timestamp) plus a non-expiring retained `syncerate/<id>/last_result` sensor for the last completed owner run. Retained discovery reappears after broker reconnect; status/events are deliberately **not retained**, so old RUNNING messages are not replayed after restart. HA live sensors expire after three configured heartbeat intervals (default 180 seconds).
- Added optional non-retained per-backup `started`, `completed`, `failed`, and `duplicate_rejected` event notifications, with startup disabled by default, success/failure events enabled by default. A rejected duplicate (existing exit code 13) sends only a best-effort event, **never** overwriting the lock owner's status or retained last result. The existing failure mail/legacy JSON MQTT remains unchanged and is still attempted.
- Added independent Paho-client MQTT delivery and heartbeat daemon thread, per-dataset callback integration, bounded shutdown grace, and reconnect handling. Missing Paho, broker outages and live publish failures are **best effort** and do not change replication exit codes, safety checks, retries, failure reporting, or SystemAction. Existing legacy MQTT publishing behavior is not modified.
- Added seven `[mqtt]` options (schema/example now covers 38): `LiveMQTTEnabled`, `LiveMQTTDiscovery`, `LiveBackupName`, `LiveHeartbeatSeconds`, `LiveNotifyStart`, `LiveNotifySuccess`, `LiveNotifyFailure`. Updated `README.md` (current behavior only, original disclaimers intact), `--help`, function-by-function `commented_code_map.md`, `VERSIONING.md`, and `VERIFICATION.md`; added `config/HomeAssistant-Live-Backup-Alerts.yaml` for optional Pushover alerts on failures/duplicate rejects, stalled heartbeats while RUNNING and long-running backups. Added dedicated live-status and app-integration regression tests.
- Updated package, source, builder expected version, test expectations and verified original files against the `0.4.50` ZIP. Preserved the old `dist/Syncerate` standalone binary (still reports 0.4.29); Python source or rebuilding is required to use this feature. No live ZFS, HA, mail or MQTT broker delivery was asserted.

## 0.4.50

Previous version: `0.4.49`.

- Strengthened the existing fatal source/destination preflight validation: `compare_dataset_names()` now audits **every ordered pair, including the final list entry and unequal-length surplus entries**. It records which pairs matched, which did not, their 1-based list indices, full source/destination paths, and reasons (different final name, trailing slash, missing counterpart). A single mismatch still blocks **all** transfers with exit code `1` and no credentials, SSH agent, Syncoid process or system action.
- Added immutable `DatasetComparison` and aggregate `DatasetValidationReport` to retain **complete, untruncated** audit data on `SyncerateError`. The failed preflight logs the audit before mail attachments are prepared; after the normal final run summary and failure mail/MQTT attempts, it prints the full mismatches-first report **as the last section of terminal output**, so notification chatter cannot bury the incorrect paths.
- Failed **email** for a comparable dataset-list preflight failure now starts with every **mismatch first**, followed by all **matches**, then the established final run summary, failure reason, embedded available `.err`/`.out` logs, and available log-file attachments. Non-preflight success/failure mail order remains unchanged. Normal final summary counts zero attempted/completed/failed replication operations in this preflight case; source-list length is displayed as total configured datasets.
- Failure **MQTT JSON** includes `mismatching_datasets`, `matching_datasets`, `source_dataset_count`, and `destination_dataset_count`, preserving line number, paths and mismatch reasons; for existing automation consumers mismatches also appear in `failed_datasets`. Existing topics, `retain=false`, notification switches and failure exit codes are unchanged. Failure reporting occurs even when success notifications are disabled.
- Added end-to-end tests with synthetic invalid pairs verifying preflight blocks replication, even on the last line; compares mixed matches/mismatches and excess lines; routes mail with and without log attachments, legacy/JSON MQTT, and the final terminal footer. Updated README current behavior, code/function map, configuration comments, CLI help, version/build checks, verification report and archive manifest. Preserved original files and the old 0.4.29 standalone binary (must rebuild for 0.4.50).

## 0.4.49

Previous version: `0.4.48`.

- Updated the shared `format_final_run_summary()` formatter so **every populated summary line has at least one empty line before the next one**. This applies to backup metadata, multiline-comment continuation lines, transferred bytes, all three dataset counts, total runtime, and dry-run planning fields. Existing explicit blank lines in user-provided comments are preserved.
- The change flows through the existing common formatter to terminal, `.log`, and **both success and failed email bodies**. Failure reason stays below the completed summary and separator, followed by the existing embedded `.err`/`.out` output and attached log files; notifications, replication, locking, retry, configuration defaults and exit codes remain unchanged.
- Updated focused formatting regression expectations; added a common test of success/failure/dry-run/preflight summary spacing. Updated current-use README, code map, source/build/version expectations, packaging-test fake binary, verification report and file hashes. Preserved the original old `dist/Syncerate` binary reporting 0.4.29; rebuild it to use the source 0.4.49 update.

## 0.4.48

Previous version: `0.4.47`.

- Added `syncerate/locking.py` with an atomic, non-blocking Linux/POSIX `flock(LOCK_EX|LOCK_NB)` on a persistent `<canonical-TOML-filename>.lock` in the TOML file's directory. Relative and symlink aliases to one config share a lock, whereas different TOML full paths can run simultaneously (even with equal basenames). The lock is acquired immediately after validated configuration loading, before run logs, dataset lists, authentication, SSH, Syncoid or any system action. Both real runs and `--dry-run` require it.
- Held the owner file descriptor through the full success/failure reporting path and `SystemAction`; `finally` releases it on ordinary returns/errors, while the operating system releases it after crashes/`SIGKILL`. The file is deliberately not unlinked after release, preventing the classic inode unlink/recreate parallel-lock race. File-symlink and hardlink safety guards reject unsafe lock objects, and inability to create or use a lock is fatal rather than silently disabling the protection.
- Added `EXIT_BACKUP_LOCKED = 13` when that TOML's backup is already running, and `EXIT_LOCK_ERROR = 14` for errors establishing the lock. Both follow the existing top-level failure handlers, attempt configured mail/MQTT regardless of `SendMailOnSuccess`/`SendMQTTOnSuccess`, and cannot start another backup or release the owner's lock. Failure mail identifies the lock problem after the final run summary and retains embedded `.err` and available `.out` content plus attached logs. MQTT uses the existing non-retained failure JSON channel.
- Gave rejected runs separately suffixed log paths (`-lock-rejected-<pid>-<random-token>`) to avoid overwriting an active run's timestamped `.log`/`.err` files; preserve best-effort email without attachments if rejection logs cannot be created. `syncerate/logging_setup.py` now accepts an optional suffix. No existing configurations or per-dataset replication/retry behavior changed; this does not attempt to lock shared ZFS destination datasets across **different** configurations or machines.
- Updated `--help`, both public exit-code exports, full current-use README, config example comments, code/function map, package test expectations, current-version strings, verification record, `.gitignore` (ignore `*.toml.lock`), and new dedicated OS-level/process/notification regression tests. Original 0.4.47 source file manifest was preserved and compared with SHA-256; the bundled `dist/Syncerate` remains the original 0.4.29 executable and **must be rebuilt** to use the lock feature.

## 0.4.47

Previous version: `0.4.46`.

- Added a shared final summary row for `Total datasets`, `Completed datasets`, and `Failed datasets`, directly after `Data transferred` and before `Total runtime`, for real success and failure mail as well as console/`.log` output. For dry runs, the planned-pair total and zero completed/failed are reported without claiming a real transfer.
- Extended `ReplicationSummary` with configured total and per-pair attempted/completed counters plus a derived `failed_datasets` property. Retries count as one pair; recognized missing-dataset skips and fatal current-pair errors count as failed; later untouched pairs do not count as failed. When list validation did not finish, total is `Unavailable`.
- Kept a caller-owned summary alive through `run_replications()` exceptions, so fatal ENOSPC, signal, SSH and Syncoid errors do not erase statistics from earlier pairs. Fatal in-progress transfers have `Data transferred : Unavailable` where the final `pv` bytes cannot be trusted; no changes to retry/continuation/error exit policy.
- Reused the existing mail summary formatter for all mail outcomes, including Syncoid and MQTT failures, and consolidated duplicate `.err`/`.out` inline text formatting. Error reason follows final summary/runtime; failed mail continues to attach `.log`/`.err`/available `.out`, and missing-dataset email also embeds `.err`/`.out` in the body.
- Updated current-use README, code/function/test map, build expected version, verification record and the original-file hash-checked package manifest. Added regression tests for fatal partial lists, successful counts, failure mail ordering and attached/embedded logs. Configuration schema/defaults and operational safety policies are unchanged.
- Preserved the old original `dist/Syncerate` binary (reports 0.4.29); source must be run with Python or rebuilt using `./build-pyinstaller.sh` after installing build requirements.

## 0.4.46

Previous version: `0.4.45`.

- Fixed a stuck interrupted/resumed Syncoid receive after OpenZFS prints `cannot receive resume stream: out of space`: the existing pattern monitor previously had no explicit fatal ENOSPC match and could wait forever for the child/pipeline to finish.
- Added narrowly anchored, full-line, case-insensitive ZFS `out of space` / `No space left on device` diagnostics for receive, create and write, with support for chunked output and final lines at EOF. Generic warning/debug/explanatory text does not trigger an unintended kill.
- Re-exported `EXIT_OUT_OF_SPACE` through the compatibility `Syncerate.py` entry point. Added `fail_out_of_space()` to record the diagnosis/context in error logging and terminate the failed Syncoid attempt. Only a process group verified as Pexpect's own session/group is signaled, to stop remaining same-group Syncoid/SSH/mbuffer/ZFS subprocesses without targeting an unrelated group. Returns new, explicit `EXIT_OUT_OF_SPACE = 12` immediately; no retry, no subsequent dataset, no successful-run action, regardless of `RetryBrokenPipe`, `ContinueOnMissingDataset` or resume settings.
- Reused the existing top-level `SyncerateError` failure notification route. Configured error MQTT still uses the non-retained JSON failure channel, and enabled mail still attempts delivery even with success-notification switches disabled. Generic error emails now include the specific error text; ENOSPC mail has a dedicated, informative subject and includes the ZFS diagnostic when logging is disabled.
- Added regression tests for the reported hung receive/mbuffer/progress sequence, supported ENOSPC variants, false-positive prevention, output chunking/EOF, and end-to-end mail/MQTT failure routing with success notifications disabled. No extra runtime configuration flags or defaults were introduced; retained the fully documented 31-key example.
- Updated the source version, build/version smoke-test expectations, current-use README, code/function map, verification report, and file manifest. Preserved the older 0.4.29 `dist/Syncerate` artifact from the previous archive rather than misrepresenting it as the fixed application; use the current Python source or rebuild the standalone binary on a configured machine.

## 0.4.45

Previous version: `0.4.44`.

- Audited the complete supplied 0.4.44 source archive, including its configuration schema, command-line entry point, process/notification safety paths, tests, README, code map, PyInstaller packaging, and old standalone binary. This release intentionally leaves ZFS/Syncoid commands, credentials, retry policies, notifications, and runtime safety semantics unchanged.
- Advanced the authoritative source version to `0.4.45` in `syncerate/__init__.py`, the checked-in PyInstaller version guard, the packaging regression's expected output, and the current-use/code-map documentation. The source `--version` flag now reports `Syncerate.py 0.4.45`.
- Added `tests/test_cli_contract.py` to exercise source `--version` and `--help` without a config or runtime side effects, required `--conf/-c`, unknown-flag rejection, and one-way `--dry-run` argument parsing.
- Kept the existing 31-key, fully commented TOML example unchanged because it already exactly matches the loader's authoritative supported schema; no configuration option or fallback changed.
- Preserved the supplied `dist/Syncerate` binary as an original source-archive artifact; it still reports `Syncerate 0.4.29` and **must not** be used as a 0.4.45 binary. Added an explicit warning to the shipped `dist/README.md` and clarified the rebuild requirement in README/code map. A real PyInstaller rebuild depends on optional build requirements unavailable in this environment.
- Updated `README.md` to describe only current application use and retained both supplied disclaimers; refreshed `commented_code_map.md` for the CLI smoke tests and release-specific packaging/version behavior.
- Updated `VERIFICATION.md` with tests actually run and remaining environment limitations, and regenerated `PACKAGE_MANIFEST.json` with per-file SHA-256 hashes and mode bits relative to the exact supplied 0.4.44 archive. Packaged all original files plus the new tests in a clean 0.4.45 ZIP.

## 0.4.44

Previous version: `0.4.43`.

- Changed the PyInstaller delivery contract so `dist/` contains exactly two files after a successful build: `dist/Syncerate` and `dist/README.md`. Any third entry makes the build fail.
- Renamed the build wrapper from `build_pyinstaller.sh` to `build-pyinstaller.sh` so the documented build command is `./build-pyinstaller.sh`.
- Added `dist/README.md` with the delivery-folder explanation, expected `dist/Syncerate` output, `./build-pyinstaller.sh` build command, and warning that generated binaries must not be confused with source files.
- Moved generated PyInstaller work and staging output under the single `.build/` directory. The wrapper removes `.build/` automatically on success or failure so build internals never remain in `dist/`.
- Updated `.gitignore` to ignore `.build/` and generated `dist/*` output while explicitly keeping `dist/README.md` trackable. The generated executable remains ignored by Git.
- Extended packaging regression coverage to seed stale `dist/` content and unrelated staged PyInstaller output, then require the wrapper to finish with only `README.md` and `Syncerate` while removing `.build/`.
- Updated README, verification, code map, authoritative version/build expectations, and package manifest for 0.4.44.

## 0.4.43

Previous version: `0.4.42`.

- Hardened `build_pyinstaller.sh` so the final `dist/` directory is always recreated empty and receives only the final verified `Syncerate` executable. PyInstaller now writes to a private `.pyinstaller-dist/` staging directory instead of publishing directly into `dist/`.
- Added cleanup of temporary PyInstaller `build/` and staging directories through an exit trap, so successful and failed builds do not leave those generated build directories behind.
- Added a strict post-build directory check that requires exactly one final entry, `dist/Syncerate`, and also requires that entry to be a regular non-symlink executable. Any extra file/directory in the final `dist/` makes the build fail.
- Added a regression test that starts with stale content in `dist/` and simulates extra PyInstaller staging output; the wrapper must remove the stale output and publish only `dist/Syncerate`.
- Updated current-use README/build documentation, `commented_code_map.md`, verification, authoritative version/build expectations, and package manifest for 0.4.43. The supplied source archive still preserves the original older `dist/Syncerate` artifact because a real PyInstaller rebuild is not available in this verification environment; running `build_pyinstaller.sh` on a configured build host replaces it with the single clean 0.4.43 executable.

## 0.4.42

Previous version: `0.4.41`.

- Moved the runtime policy settings `ContinueWithoutResume`, `RetryBrokenPipe`, `BrokenPipeRetryCount`, and `BrokenPipeRetryWaitSeconds` from `[syncoid]` to `[runtime]` in the authoritative TOML schema, loader, shipped example, README, tests, and code map. `[syncoid]` now owns only dataset-list paths and the Syncoid command template.
- Preserved the runtime behavior and fallback defaults: omitted `ContinueWithoutResume` still defaults to `true`, omitted `RetryBrokenPipe` still defaults to `false`, retry count defaults to `1`, and retry wait defaults to `10`. Only category ownership changed.
- Set the shipped example's explicit runtime policy values to the requested `ContinueWithoutResume = false`, `RetryBrokenPipe = true`, `BrokenPipeRetryCount = 1`, and `BrokenPipeRetryWaitSeconds = 10`. These explicit example values intentionally differ from the fallback values used when the settings are omitted.
- Added a migration guard that rejects these four option names when placed under `[syncoid]`, with a clear message that they moved to `[runtime]`. This prevents an old 0.4.41 category placement from being silently ignored and replaced by fallback behavior.
- Kept `ContinueOnMissingDataset` in `[runtime]` with its existing disabled-by-default behavior and preserved all mail/MQTT success/failure, dry-run, missing-dataset, resume-warning, and Broken Pipe runtime semantics.
- Updated authoritative version/build expectations, regression coverage, README current-use documentation, `commented_code_map.md`, verification, and package manifest for 0.4.42. The supplied `dist/Syncerate` remains the older 0.4.29 binary because the required standalone-build dependencies are unavailable in the verification environment.

## 0.4.41

Previous version: `0.4.40`.

- Replaced the runtime INI/`.cfg` configuration format with TOML and renamed the shipped complete example from `config/example-Syncerate.cfg` to `config/example-Syncerate.toml`. Existing private `.cfg` files must be converted before use; the loader no longer treats an INI file as a valid configuration.
- Reorganized all 31 supported settings into ownership-based TOML tables: `[backup]`, `[syncoid]`, `[ssh]`, `[mail]`, `[mqtt]`, `[home_assistant]`, `[logging]`, and `[runtime]`. `SendMailOnSuccess` belongs to `[mail]`, `SendMQTTOnSuccess` belongs to `[mqtt]`, and `DryRun`, `SystemAction`, and `ContinueOnMissingDataset` belong to `[runtime]`.
- Added `CONFIG_OPTION_LOCATIONS` as the authoritative schema map plus regression tests that compare both the loader's actual option accesses and the shipped TOML example against that schema. The example contains all 31 current settings in their assigned tables, including `ContinueOnMissingDataset = false`; no source-supported configuration key is missing from the example.
- Switched configuration loading to Python's built-in `tomllib` and native TOML types. Boolean settings now require unquoted `true`/`false`; quoted Boolean-like strings are rejected instead of being interpreted through INI text conversion. Integer settings likewise require true TOML integers. String-valued controls such as `Mail = "No"`, `PassWord = "No"`, `LogDestination = "No"`, and `SystemAction = "No"` remain strings.
- Moved MQTT broker/topics/credentials and Home Assistant availability into typed `AppConfig` fields instead of lazily rereading a ConfigParser object. Existing MQTT retention, dry-run, success-gating, and failure-reporting behavior is otherwise preserved.
- Updated safe startup configuration logging to iterate only recognized TOML tables while continuing to omit passwords, broker credentials, and secret-like settings. TOML multiline strings remain line-prefixed in logs.
- Updated `--conf`/`--help` examples, README current-use instructions, `commented_code_map.md`, tests, verification, `.gitignore`, version metadata, and the standalone-build expected version for TOML/0.4.41. Source mode now requires Python 3.11+ for built-in `tomllib`.
- Preserved the supplied `dist/Syncerate` executable unchanged. It remains the older 0.4.29 build because PyInstaller and Paho MQTT are unavailable in the verification environment and therefore cannot honestly be rebuilt as 0.4.41 here.

## 0.4.40

Previous version: `0.4.39`.

- Added optional strict Boolean `ContinueOnMissingDataset`, disabled by default when omitted. `False` preserves fail-fast behavior for the configured dataset list: the first specifically recognized runtime missing ZFS dataset/pool error is recorded, later pairs are not started, and the run still returns exit code `8` with normal failure reporting.
- `ContinueOnMissingDataset = True` preserves the previous 0.4.39 continuation behavior: recognized missing dataset/pool failures are recorded, later configured pairs continue, and the overall run still fails with exit code `8` after the list with all recorded failures included in reporting. The option never converts missing data into success.
- Reused the existing missing-data detector, `MissingDatasetFailure` summary, exit-code-8 application boundary, error mail, and MQTT failure reporting instead of adding a parallel error path.
- Corrected missing-data log/email wording so it no longer always claims the remaining list was completed; reports now state whether continuation was enabled or disabled.
- Added `ContinueOnMissingDataset = False` with full comments to `config/example-Syncerate.cfg`, updated README/current-use documentation and `commented_code_map.md`, and included the option in strict Boolean validation.
- Added regression coverage for disabled-by-default stop behavior, explicit opt-in continuation, strict Boolean parsing/defaults, multi-pair application behavior, and error-mail policy wording.
- Updated authoritative version/build expectations to 0.4.40. The preserved `dist/Syncerate` remains the older 0.4.29 binary because the build dependencies are not available in the verification environment.

## 0.4.39

Previous version: `0.4.38`.

- Added `DryRun` as a real `[Syncerate Config]` Boolean setting, defaulting to `False` when omitted. `DryRun = True` now activates the same safe planning/report mode that 0.4.38 exposed only through the CLI.
- Kept `--dry-run` as a one-way convenience override: it can force dry-run on even when `DryRun = False`, but it cannot force a configured `DryRun = True` back to a real replication. This prevents an accidental command-line option from disabling the safety setting.
- Preserved dry-run safety behavior: no password/passphrase resolution, private ssh-agent startup, Syncoid child process, ZFS transfer, or `SystemAction` execution.
- Preserved success/failure notification policy in both real and dry-run modes. `SendMailOnSuccess` and `SendMQTTOnSuccess` suppress only their respective successful notifications; configured error mail/MQTT remains independent and is still attempted on failures.
- Added `DryRun = False` with full comments to `config/example-Syncerate.cfg`, updated README/current-use documentation and CLI help, and documented the new typed `AppConfig.dry_run` field/config flow in `commented_code_map.md`.
- Added regression coverage for config-driven dry-run without the CLI flag, strict `DryRun` Boolean parsing/defaults, CLI override behavior, and preservation of dry-run no-execution guarantees.
- Updated authoritative version/build expectations to 0.4.39. The preserved `dist/Syncerate` remains the older 0.4.29 binary because the build dependencies are not available in the verification environment.

## 0.4.38

Previous version: `0.4.37`.

- Added application-level `--dry-run` support. A dry run still loads and validates the selected configuration, reads/validates the source and destination lists, and builds the exact Syncoid argv for every pair, but it does not resolve/request credentials, start the private SSH agent, start Syncoid, transfer data, or execute `SystemAction`.
- Added a dedicated dry-run report that prints/logs the planned pair count, notification state, each source/destination mapping, and the exact shell-style Syncoid command that a real run would use. The final summary explicitly identifies `DRY RUN (no replication performed)` and does not claim a transfer total.
- Kept the existing independent `SendMailOnSuccess` and `SendMQTTOnSuccess` controls and made their dry-run behavior explicit. `SendMailOnSuccess = False` suppresses successful real-run and successful dry-run mail only; `SendMQTTOnSuccess = False` suppresses successful real-run and successful dry-run MQTT only. Both remain enabled by default when omitted.
- Preserved failure reporting independently of the two success switches. Configured error email/MQTT is still attempted after handled failures even when the corresponding success switch is disabled, including failures occurring during `--dry-run`. Dry-run failure summaries/payloads are marked as dry run.
- Added a safety-specific dry-run MQTT route: dry runs never publish the historical retained `mqtt_message` or retained Home Assistant `online` availability signal. A successful dry run publishes one non-retained JSON report on `mqtt_json_topic` when `MQTT_JSON_Status` is enabled, otherwise on `<mqtt_topic>/dry-run` for legacy-only MQTT.
- Extended MQTT JSON status with `dry_run` and `planned_datasets`. Real runs emit `dry_run: false`; successful dry runs emit `dry_run: true` plus the planned source/destination pairs; dry-run failures retain `dry_run: true`.
- Added clearly marked dry-run success email containing the dry-run final summary and planned-command report. When logging is enabled it attaches the available `.log`; no `.out` file is required because Syncoid never starts. Dry-run error mail is also marked `DRY RUN`.
- Updated CLI help/examples, README current-use documentation, complete example configuration comments, commented code map, regression tests, authoritative version, PyInstaller expected-version check, verification record, and package manifest. No configuration key was added, removed, or renamed.
- Preserved the supplied `dist/Syncerate` executable unchanged. It remains the older 0.4.29 build and must be rebuilt from the 0.4.38 source on a compatible system with the documented PyInstaller dependencies.

## 0.4.37

Previous version: `0.4.36`.

- Investigated a real run where all 65 source/destination suffix checks passed, then the first Syncoid receive reported a missing destination parent dataset and no later pair appeared to run.
- Added a fixed 5-second cleanup deadline after a definitive non-warning missing dataset/pool diagnostic. Syncerate still gives Syncoid time to exit normally, but if the failed child/pipeline remains stuck it force-stops only that already-failed attempt and continues to the next configured pair.
- Preserved safety handling during that cleanup window: authentication, permission, connection, and unrelated real nonzero exits remain fatal; the forced continuation applies only after narrowly recognized missing-data evidence.
- Added explicit `missing_dataset_cleanup_forced` state to `SyncoidAttemptResult` so `run_replications()` can distinguish Syncerate's deliberate cleanup signal from an unrelated terminating signal.
- Added `log_failure_output_lines()` to duplicate a bounded tail of raw child output into ERROR logging. Missing-data `.err` files now include nearby Syncoid/ZFS/mbuffer diagnostics, the exact matched missing-data line, and trailing receive output when available; `.out` remains the complete raw stream.
- Kept the existing end-of-run semantics: failed missing-data pairs are accumulated, later pairs continue, the final run returns exit code `8`, enabled error mail/MQTT still report all failed pairs, and successful system actions do not run.
- Added regression coverage reproducing the observed missing-parent/mbuffer/receive output and a deliberately hung child after a missing-data error. Both tests verify that the next configured pair really executes.
- Updated README current-use behavior, commented code map, version metadata, build-version expectation, example-config version marker, verification record, and package manifest. No user configuration key or CLI flag was added or renamed.

## 0.4.36

Previous version: `0.4.35`.

- Performed a full project/release audit before editing; replication, SSH, Syncoid monitoring, dataset validation, retry behavior, notification routing, and system-action behavior are intentionally unchanged.
- Updated the authoritative package version, standalone-build expected version, packaging regression expectation, example-config release marker, README version references, and commented code map to `0.4.36`.
- Replaced the shortened README disclaimer with the requested full liability and AI-assisted/vibe-coded disclaimers while retaining the Syncerate-specific ZFS/Syncoid data-loss warning and current-use safety guidance.
- Verified that the shipped example configuration contains all 29 configuration keys consumed across the application, and that every production class/function plus every test/helper function is represented in `commented_code_map.md`.
- Corrected stale documentation metadata that referred to an absent `config/destlist-bck` asset; the code map now describes only assets actually present in this project.
- Regenerated `VERIFICATION.md` for this release and regenerated `PACKAGE_MANIFEST.json` from the supplied 0.4.35 archive versus the final 0.4.36 tree, including added/modified/unchanged/removed classifications, hashes, and mode information.
- Preserved the supplied `dist/Syncerate` file unchanged because build dependencies could not be installed in the offline verification environment. That binary identifies itself as 0.4.29 and is explicitly documented as unsuitable for the 0.4.36 release until rebuilt from source.
- Kept README as current-use documentation only; release history remains in this file. No configuration option, command-line flag, dataset rule, exit-code mapping, or runtime safety policy was added, removed, or renamed.

## 0.4.35

Previous version: `0.4.34`.

- Preserved preflight validation unchanged: all dataset-pair final names and list lengths must match, and empty lists/trailing slashes are rejected before any Syncoid process or credential work. Added application-level checks proving even a mismatch after a valid pair blocks the entire run.
- Restored the narrowly matched Syncoid disappeared-dataset warning as runtime missing-data evidence. Other warnings remain ignored, subject to the existing resume-unavailable policy.
- Verified exact English diagnostics and error flow against pinned upstream Syncoid/OpenZFS source; documented source links. Added complete-line matching for missing source/pool, missing destination parent/pool, receive-destination errors, and Syncoid's property-query error wrapper. Excluded snapshot/bookmark names, generic no-datasets/skip messages, debug echoes, and message-prefix false positives.
- Required matching runtime missing-data evidence before accepting Syncoid exits 0, 1, or 2 as deferred failures. Exit 1 covers upstream incremental-transfer failure paths; codes alone never grant continuation. Authentication/connection failures, signals, and other exit codes keep their fatal behavior.
- Added EOF handling for complete unterminated missing-data diagnostics. Preserved complete reasons for email/MQTT summaries. A Broken Pipe following confirmed missing-data evidence waits for Syncoid's final status rather than starting an unrelated retry.
- Changed exhausted ordinary Broken Pipe retries to stop the whole run with exit 2, as requested. Zero retries stops on the first ordinary Broken Pipe. Successful retries can still continue normally. Retained existing summary/notification compatibility fields and functions, but normal execution no longer emits Broken Pipe warning-success results.
- Reused the existing deferred-failure summary and application error boundary: after the remaining list runs, any recorded missing-data pair produces exit 8 and enabled error mail/MQTT, even with success switches false. Successful system actions are not run. Added a full application test checking actual constructed mail content and MQTT payloads after two missing-data failures and a later successful pair.
- Updated current-use README, all-options configuration comments, function/command map, version metadata, build-version expectation, and regression tests. All original files and existing disclaimer preserved.

## 0.4.34

Previous version: `0.4.33`.

- Replaced special-case warning failures and warning exceptions in `ssh_command()` with one complete-line warning handler. Syncoid `WARN`/`WARNING` lines are ignored for failure detection, including skipped-dataset warnings. Ordinary warnings remain in raw `.out` capture but are not separately registered as application warnings or missing-data failures.
- Added `read_warning_line()` to consume each warning through CR, LF, or EOF. Error-looking words inside a warning cannot trigger authentication, connection, password/host-key prompts, missing-data, or Broken Pipe handling, including when output arrives in chunks. Warning text is excluded from transfer accounting.
- Added optional strict Boolean `ContinueWithoutResume`, default true to preserve existing behavior. The resume-unavailable warning is always logged; true continues and checks the eventual process result, while false stops the run with exit code 4 and the existing error-notification path. Added the field to `AppConfig`, validated it in the config loader, and passed it to every attempt.
- Removed the dedicated known-host warning matcher, fatal generic-warning handler, and warning-based skipped-dataset failure paths. A warning-only missing-dataset skip followed by a non-zero exit retains that actual exit code instead of being converted into a deferred missing-data failure.
- Kept non-warning authentication, connection, missing dataset/pool, stale-source, Broken Pipe, repeated-prompt, process-exit, and signal handling. Retained silent receive-reset bookkeeping so ignoring the reset warning does not change how a following non-warning recovery-related Broken Pipe is handled. Preserved success/error notification controls and all original project files.
- Updated fake-process regression tests for ignored warnings, streaming/EOF handling, resume policies and Boolean validation, raw logging/transfer accounting, preserved non-warning failures/signals, and stale recovery. Added optional logger injection to the shared fake-run test method for reliable log assertions.
- Updated README for current behavior, all-options config example, function/test map, version metadata, standalone build-version expectation, and packaging test.

## 0.4.33

Previous version: `0.4.32`.

- Reused the existing optional `SendMailOnSuccess` and `SendMQTTOnSuccess` settings, which default to true. Each suppresses only its own successful/warning-success notifications when false; master channel settings still apply. Examples now show the `True` spelling explicitly.
- Extended `send_mqtt_failure_status()` to handle either enabled MQTT mode. `Use_MQTT` alone now sends a non-retained JSON error event on the exact `mqtt_topic` plus `/error`. When `MQTT_JSON_Status` is enabled, the existing `mqtt_json_topic` is used and no duplicate fallback event is sent.
- Reused `send_mqtt_messages()` and `build_mqtt_status_payload()` for error delivery, preserving structured errors, captured output, and missing-dataset details. Success payloads and HA availability remain success-only; failure events never replace retained success state.
- Preserved error mail independently of the success toggle, original failure exit codes when error publishing fails, and the guard against reporting an MQTT publishing error recursively over MQTT.
- Added regression coverage for channel/topic routing, both success toggle values, independent mail/MQTT switches, warning-success behavior, default-enabled success, disabled channels, error-report recursion, and error-mail delivery when MQTT failure reporting fails. Expanded Boolean validation coverage for both switches.
- Updated README usage, commented code map, config comments, Home Assistant subscription guidance, package version, build-version check, and its packaging test. No replication, SSH, retry, dataset validation, or system-action behavior was changed. All original project files remain included.

## 0.4.32

Previous version: `0.4.31`.

- Added optional strict Boolean `SendMailOnSuccess`, defaulting to `Yes` when omitted. When `Mail` contains a recipient and `SendMailOnSuccess = No`, successful and warning-success runs skip email, while handled error paths still attempt the normal error email.
- Added optional strict Boolean `SendMQTTOnSuccess`, also defaulting to `Yes` when omitted. Setting it to `No` suppresses all successful-run MQTT publishing: the legacy retained `mqtt_message`, the optional retained Home Assistant availability `online` signal, and the independent non-retained JSON success event.
- Kept MQTT error reporting independent from the new success switch. When `MQTT_JSON_Status = Yes`, handled failures still publish the existing non-retained JSON failure event even if `SendMQTTOnSuccess = No`. The historical `Use_MQTT` topic remains success-only so existing retained-topic consumers are not given a new failure payload format.
- Kept error-email behavior independent from the new success switch. `send_error_mail()` still depends only on whether `Mail` itself is enabled, so suppressing routine success mail cannot hide failures.
- Added regression coverage for default-enabled compatibility, explicit disable values, invalid Boolean rejection, successful mail/MQTT suppression, and preservation of error mail/MQTT JSON failure reporting.
- Updated README/current-use behavior, `commented_code_map.md`, `config/example-Syncerate.cfg`, version metadata, and standalone build-version expectations for 0.4.32. Replication, SSH, Syncoid, dataset, retry, missing-data, transfer-accounting, and system-action behavior are unchanged.

## 0.4.31

Previous version: `0.4.30`.

- Added a narrowly scoped non-fatal match for OpenSSH's normal first-contact `Warning: Permanently added 'host' (KEYTYPE) to the list of known hosts.` output. The existing interactive host-key confirmation behavior is unchanged; this release only prevents the follow-up known-hosts message from being misclassified as a generic fatal warning.
- Added continue-but-fail handling for documented missing ZFS dataset/pool output: `cannot open '...': dataset does not exist`, `cannot open '...': no such pool`, `cannot import '...': no such pool available`, plus Syncoid's own current `WARNING: Skipping dataset (dataset no longer exists): ...` form (while retaining compatibility with the older `WARN` spelling). Syncoid's `CRITICAL ERROR: ` prefix around captured ZFS errors is also accepted.
- Missing-data pairs are recorded individually and the remaining configured dataset list continues. Syncoid exit `0` is accepted only for the specific recursive missing-dataset skip path and exit `2` for the normal missing source/pool path; any other exit code remains immediately fatal so an unrelated later Syncoid failure is not masked.
- After the list finishes, any recorded missing dataset/pool makes the overall run fail with the existing exit code `8`. Success-only MQTT/system-action handling is not run.
- Extended MQTT JSON failure status with `failed_datasets`, containing the affected source, destination, and matched missing-data reason. Extended missing-data failure email text to list the same affected pairs/reasons.
- Added regression coverage for the OpenSSH known-hosts warning, missing dataset, missing pool, Syncoid's recursive missing-dataset warning, continuation to later pairs, preservation of unrelated nonzero exit codes, overall exit code `8`, and structured MQTT failure reporting.
- Updated README/current-use behavior, `commented_code_map.md`, version metadata, example-config version metadata, and standalone build-version expectations. No configuration option was added, removed, or renamed.

## 0.4.30

Previous version: `0.4.29`.

- Fixed the standalone PyInstaller post-build version check. The frozen executable is named `Syncerate` and argparse therefore reports `Syncerate <version>`; the old wrapper incorrectly required `Syncerate.py <version>` and could reject an otherwise valid build. The wrapper now derives the expected program name from the actual `dist/Syncerate` filename.
- Expanded the built-in CLI help so every Syncerate application flag has a clear purpose: `--conf`/`-c` documents the required INI path and relative-path behavior, `--version` has an explicit description, and the help footer includes normal-run/version examples.
- Expanded `README.md` with current-use-only flag behavior and examples, including that `--help` and `--version` do not require `--conf` or start runtime work, while a normal run has no implicit/default configuration path. The existing project disclaimer and liability notice remain unchanged.
- Corrected the stale `build_attempt_result(...)` signature in `commented_code_map.md`, synchronized its CLI/build descriptions with the actual implementation, and expanded every `TransferByteCounter` method into an individually named explanation of what it does and why it exists.
- Added regression coverage for the improved CLI help and updated the packaging regression to lock the corrected standalone version-output check.
- Updated version metadata, example-config version metadata, build-version expectations, README, and `commented_code_map.md` for `0.4.30`. No configuration option was added, removed, or renamed, and no replication, SSH, retry, notification, transfer-accounting, or safety behavior changed.

## 0.4.29

Previous version: `0.4.28`.

- Added the requested space after the `Data transferred` label, so completed summaries now render it as `Data transferred :   <size>`.
- Added one blank line after `Data transferred` and before `Total runtime` in the shared final-run summary used by terminal output, `.log` files, and success/warning-success email bodies.
- Preserved all replication, transfer-accounting, SSH, retry, notification, timer, and safety behavior; this release changes summary formatting only.
- Updated README/current-version documentation, `commented_code_map.md`, regression expectations, example-config version metadata, and the PyInstaller build-version check for `0.4.29`. No configuration option was added, removed, or renamed.

## 0.4.28

Previous version: `0.4.27`.

- Added total transferred-data accounting to successful final-run summaries. Syncerate reads the actual byte counter emitted by Syncoid's normal `pv` progress output rather than summing Syncoid's rounded pre-transfer estimates.
- Added stream-aware accounting for recursive and other multi-send Syncoid invocations. Progress refreshes for one stream are not double-counted: Syncerate keeps the maximum observed `pv` byte counter for that stream and commits it when the next send begins or the Syncoid attempt ends.
- Added run-level accumulation across dataset pairs and ordinary Broken Pipe retry attempts, so `Data transferred` represents all measured stream bytes that passed through `pv` during the completed Syncerate run, including retransmitted bytes from retry attempts.
- Added locale-tolerant parsing for both decimal point and decimal comma `pv` values and support for IEC (`KiB`, `MiB`, `GiB`, `TiB`, etc.) plus SI byte units.
- Added automatic final formatting as `KB`, `MB`, `GB`, or `TB` using 1024-based scaling, matching Syncoid's human-readable convention. Values below 1 KB are represented as a fractional KB rather than introducing a separate byte-only display mode.
- Added an honest measurement fallback. When a transfer is known to have started but no normal `pv` byte counter can be parsed, or when Syncoid is explicitly run with `--quiet`, the success summary prints `Data transferred:   Unavailable` instead of guessing from rounded estimates.
- Reused the existing shared final-summary formatter so terminal output, `.log` files, and success email bodies receive the same transferred-size value immediately before the existing runtime line.
- Extended `SyncoidAttemptResult` and `ReplicationSummary` with explicit transfer-byte/completeness state; no mutable module-global accounting state was introduced.
- Added regression coverage for multiple streams, repeated progress refreshes, decimal-comma values, SI/IEC unit conversion, unavailable measurement handling, automatic KB/MB/GB/TB formatting, email summary inclusion, and end-to-end run accumulation.
- Updated `README.md`, `commented_code_map.md`, the example configuration comments, and version metadata. The PyInstaller build wrapper/regression test now also expects `0.4.28`, so a correctly rebuilt standalone executable is not rejected by a stale 0.4.27 check. No configuration option was added, removed, or renamed.

## 0.4.27

Previous version: `0.4.26`.

- Added a reproducible PyInstaller one-file build for the standalone `dist/Syncerate` executable. The build keeps configuration and dataset-list files external while bundling the Python interpreter and Python dependencies.
- Added `Syncerate.spec` and explicitly collects `pexpect` plus all `paho.mqtt` submodules. Explicit MQTT collection is required because Syncerate intentionally imports Paho dynamically only when MQTT publishing is enabled.
- Added `build_pyinstaller.sh`, which cleans previous build output, validates the build/runtime modules, invokes the checked-in spec, and verifies the produced executable with `--version` and `--help`.
- Added `requirements-build.txt` with pinned PyInstaller, PyInstaller hook, `pexpect`, and `paho-mqtt` versions used by the standalone build path.
- Added packaging regression tests that verify the spec, pinned requirements, build-script safety checks, one-file executable name, and explicit inclusion of both required third-party module families.
- Updated `README.md` and `commented_code_map.md` with standalone executable usage, external system-command requirements, platform-specific build limitations, and rebuild commands.
- No replication, SSH, retry, notification, timer, configuration, or safety behavior was changed. No configuration option was added, removed, or renamed.

## 0.4.26

Previous version: `0.4.25`.

- Added the requested readability spacing after the summary heading and between metadata fields: the final summary now writes one blank line after `Final run summary`, and when both values are configured one blank line between `BackupTitle` and `BackupComment`.
- Applied matching heading spacing to the startup `Backup information` block and the requested metadata spacing to the shared final-run summary, so terminal output, `.log` files, and runtime-aware email bodies use the same human-readable layout.
- Preserved the existing blank line between `BackupComment` and `Total runtime`.
- Title-only and comment-only configurations do not receive an unnecessary extra blank line.
- Updated regression tests to verify the exact heading/blank-line/title/blank-line/comment/blank-line/runtime structure in logging and email formatting.
- Updated `README.md`, `commented_code_map.md`, and version metadata for current 0.4.26 behavior. No configuration option was added, removed, or renamed.

## 0.4.25

Previous version: `0.4.24`.

- Fixed the 0.4.24 timer/email ordering bug: the runtime summary is now written to terminal and the `.log` before a success/error email is constructed, so the `.log` content available to the mail command already contains `Total runtime`.
- Added one shared plain-text final-summary formatter used by both logger output and runtime-aware email headers. The email therefore uses the same `Backup title`, multiline `Backup comment`, blank line, and `Total runtime` layout as terminal/file logging.
- Added the requested blank line between the final backup comment and `Total runtime`.
- Defined the email-safe timer cut-off explicitly: the monotonic timer starts before argument parsing and the reported value is captured once the core replication run has reached success/failure, before email delivery and the optional `SystemAction`. This is necessary because an email cannot contain the exact amount of time spent sending itself or running a later shutdown/reboot action.
- Preserved the public `backup_header_text()` compatibility helper exported by `Syncerate.py`; manual legacy `MailTo()` calls without a runtime value keep their previous title/comment header behavior.
- Passed the captured runtime through success and error mail paths so normal success, Broken Pipe warning-success, Syncoid errors, script errors, and MQTT errors can all include the runtime when invoked through `main()`.
- Added regression tests verifying the blank-line layout, runtime-aware email header, and an end-to-end success path where the copied `.log` text already contains `Total runtime` before `send_mail()` is called.
- Updated `README.md`, `commented_code_map.md`, `config/example-Syncerate.cfg`, and version metadata for current 0.4.25 behavior. No configuration option was added, removed, or renamed.

## 0.4.24

Previous version: `0.4.23`.

- Added a monotonic whole-run timer. A normal Syncerate invocation now records elapsed wall-clock runtime from immediately before argument parsing through final replication/error handling, notifications, and the optional system action, and prints the result as `HH:MM:SS.mmm` in a final summary. `--help` and `--version` keep their normal argparse behavior and do not emit the summary.
- The final runtime summary repeats the configured `BackupTitle` and `BackupComment` first, so `Total runtime` is shown directly after the descriptive backup metadata in terminal output and the normal `.log` file.
- Added clean multiline `BackupComment` support documentation using standard INI continuation syntax: continuation lines are indented beneath `BackupComment = ...`. The existing `RawConfigParser` already preserves these lines as embedded newlines, so no custom escaping or quoted multiline syntax is required.
- Added shared multiline-safe log rendering so every physical line of a multiline comment/configuration value passes through the logger and retains the timestamp/level prefix instead of injecting unprefixed lines into log output.
- Reused the same backup-metadata logger for both startup and final summary output rather than duplicating title/comment formatting.
- Added regression tests for multiline comment loading/rendering, duration formatting, final summary ordering, and top-level timer emission.
- Updated `README.md`, `commented_code_map.md`, `config/example-Syncerate.cfg`, and version metadata for current 0.4.24 behavior. No new configuration key is required; existing one-line `BackupComment` values remain valid unchanged.

## 0.4.23

Previous version: `0.4.22`.

- Performed a full end-to-end code review covering configuration, dataset pairing, Syncoid/Pexpect execution, SSH-agent handling, Broken Pipe recovery, notifications, system actions, documentation, and packaging assumptions.
- Fixed a high-severity false-success path: observing the known “snapshot to destroy no longer exists” condition no longer suppresses an unrelated later non-zero Syncoid exit status. The condition remains non-fatal only when Syncoid itself ultimately exits successfully.
- Fixed the repetition guard so normal repeatable Syncoid progress such as multiple `INFO: Sending incremental/full` messages cannot trigger exit code `9`. The guard is now limited to repeated interactive host-key/password/passphrase prompts where repeatedly sending automatic responses can indicate a loop.
- Tightened password/passphrase and generic-warning Pexpect expressions so benign output containing words such as `password` or `WARNINGS` is not mistaken for a credential prompt or fatal warning. Typical OpenSSH prompts such as `user@host's password:` remain recognized.
- Reused the shared `send_secret()` helper for nested Syncoid credential prompts while preserving the established direct-send/no-extra-`waitnoecho` behavior there. Logging is always restored through `finally`, including failure paths.
- Strengthened direct `ssh-add` secret handling: if the expected terminal no-echo state does not activate, Syncerate refuses to send the secret instead of risking input while terminal echo is still enabled.
- Added startup validation for required non-empty text values, including `PassWord`, and strict Boolean parsing for `UseSSHAgent`, `RetryBrokenPipe`, `Use_MQTT`, `Use_HomeAssistant`, and `MQTT_JSON_Status`. Supported values are Yes/No, True/False, 1/0, and On/Off; typo values now fail before replication instead of silently becoming false.
- Added startup validation for `SyncoidCommand`: valid `shlex` syntax plus exactly one `SourceDataSet` and one `DestDataSet` placeholder are required before any dataset is run.
- Added startup validation for enabled MQTT channels: non-empty broker address, TCP port 1–65535, and all topics/options required by the enabled legacy/HA/JSON path are checked before replication begins.
- Reused the already validated `Use_HomeAssistant` Boolean through `AppConfig` instead of reparsing the raw option later with the permissive compatibility helper.
- Fixed an empty-list false-success path: source and destination list files must each contain at least one active dataset. Dataset names ending in `/` are rejected so malformed pairs cannot accidentally match on an empty final component.
- Changed per-destination argument parsing to split only the first exact `: ` separator. This preserves remote `host:dataset` syntax and allows quoted extra-argument values to contain their own `: ` text.
- Made successful-run email delivery genuinely best-effort as documented. Missing mail executables and other mail exceptions are logged and no longer turn an otherwise completed replication into exit code `2`; the configured system action still gets its normal chance to run.
- Refactored `SystemAction()` to one execution path and now log exceptions/non-zero shell return codes explicitly while preserving the established non-fatal post-success behavior and two-minute mail delay.
- Improved expected configuration-error reporting so malformed configuration produces a clear script/configuration error rather than falling into the generic unhandled-exception message.
- Restricted startup configuration logging to `[Syncerate Config]` and suppresses common secret-like option names, avoiding accidental logging of credentials in unrelated INI sections.
- Removed the unused jQuery 1.12.4 reference from the bundled web layout; no project code depended on jQuery. Also removed unused imports found during the review.
- Added a dependency-free `unittest` regression suite covering configuration validation, dataset parsing/pairing, real Pexpect subprocess simulations, Broken Pipe behavior, warning/prompt matching, notifications, system actions, top-level orchestration, and configuration-log redaction.
- Updated `README.md`, `commented_code_map.md`, `config/example-Syncerate.cfg`, and version metadata for current 0.4.23 behavior. No configuration option was added or removed.
- Deliberately preserved compatibility-sensitive intended behavior including sequential replication, automatic first-host-key confirmation, generic warning-line fatality, stale-resume ownership by Syncoid, Broken Pipe exhaustion as warning-success, legacy retained MQTT, non-retained JSON MQTT status, and non-fatal post-success system-action failures.

## 0.4.22

Previous version: `0.4.21`.

- Removed the stale private-agent startup log line claiming that agent forwarding would be forced off. Version 0.4.21 already stopped rewriting Syncoid/SSH options, so this change corrects logging only and does not alter SSH, Syncoid, or authentication behavior.
- Standardized the structured MQTT JSON example topic to `homeassistant/syncerate/status` in `README.md`, `config/example-Syncerate.cfg`, and the supplied Home Assistant automation.
- Replaced the TimeShift-BTRFS-Sync-specific Home Assistant JSON automation triggers, names, and Zotac shutdown action with a generic Syncerate automation that listens only on `homeassistant/syncerate/status` and retains the success/failure/unknown Pushover branches.
- Updated `README.md`, `commented_code_map.md`, `config/example-Syncerate.cfg`, and version metadata for current 0.4.22 behavior.
- Preserved replication safety, dataset validation, SSH-agent isolation, Syncoid command ownership, credential handling, Broken Pipe recovery/retries, legacy MQTT/Home Assistant availability behavior, JSON non-retained publishing, email, system actions, and existing exit-code handling.

## 0.4.21

Previous version: `0.4.20`.

- Restored the original Pexpect/Syncoid execution ownership: Pexpect starts and monitors Syncoid, while Syncoid remains responsible for creating and controlling SSH, mbuffer, pv, ZFS send/receive, and its own SSH control connections.
- Private `ssh-agent` / `ssh-add` support is preserved. Syncerate still starts one isolated per-run agent, loads the existing `SyncoidCommand --sshkey` with direct Pexpect control of `ssh-add`, refreshes the key after its configured lifetime when needed, and cleans up the agent at the end of the run.
- Removed Syncerate's private-agent Syncoid command hardening layer. Agent mode no longer prepends `ForwardAgent=no`, `StrictHostKeyChecking=yes`, `IdentitiesOnly=yes`, `IdentityAgent=...`, `AddKeysToAgent=no`, `BatchMode=yes`, or `PreferredAuthentications=publickey` to the configured command.
- Agent mode now exposes the isolated agent only through the child environment (`SSH_AUTH_SOCK` / `SSH_AGENT_PID`) and executes the same Syncoid argv that would be used without the agent.
- Restored original nested credential handling for the Syncoid Pexpect child: account-password and key-passphrase prompts temporarily disable `.out` logging, use direct `child.sendline(password)`, and restore logging without the newer `waitnoecho()` step.
- Retained `send_secret()` and its no-echo handling for the **direct Pexpect -> ssh-add** interaction only.
- `PassWord` is again passed to the Pexpect-through-Syncoid monitor even when the private agent is enabled, preserving the original fallback prompt behavior if Syncoid's nested SSH asks interactively.
- Preserved 0.4.18 stale receive-state recovery, including allowing Syncoid to reset its own invalid resumable receive stream and the associated Broken Pipe recovery-state handling.
- Preserved configurable ordinary Broken Pipe retries, JSON MQTT success/failure reporting, legacy retained MQTT, legacy Home Assistant availability publishing, email, system actions, dataset validation, and current exit-code handling.
- No configuration option was added, removed, renamed, or given a new required value. Existing 0.4.20 `.cfg` files are valid unchanged.
- Updated `README.md`, `commented_code_map.md`, example comments, and version metadata for the restored execution model.

## 0.4.20

Previous version: `0.4.19`.

- Separated structured JSON MQTT status from the original retained MQTT topic by adding dedicated `mqtt_json_topic`.
- JSON status is now an independent channel controlled by `MQTT_JSON_Status`; it may run alongside the original MQTT/Home Assistant outputs or by itself while `Use_MQTT = No`.
- Every JSON success/failure publish hard-codes `retain=False`; there is no JSON retain configuration option.
- Preserved the original `Use_MQTT` behavior unchanged: successful runs publish the configured `mqtt_message` retained to `mqtt_topic`.
- Preserved the original `Use_HomeAssistant` behavior unchanged: when enabled with legacy MQTT, successful runs additionally publish retained payload `online` to `HomeAssistant_Available`.
- Fatal failure reporting publishes only to the independent JSON channel; the historical success-only MQTT and Home Assistant availability signals are not emitted as failure reports.
- Added validation preventing an enabled JSON topic from matching the retained legacy `mqtt_topic` or retained `HomeAssistant_Available` topic.
- Updated the supplied Home Assistant JSON automation to listen on dedicated `/json-status` topics so it cannot consume the retained legacy channels by mistake.
- Updated `README.md`, `commented_code_map.md`, `config/example-Syncerate.cfg`, and version metadata for the independent MQTT channel behavior.
- Preserved replication, stale-resume recovery, Broken Pipe handling, SSH authentication, email, system action, dataset validation, and existing exit-code behavior.

## 0.4.19

- Updated `.gitignore` to ignore private `*.cfg` / `*.conf` files, configured source/destination list patterns, runtime logs/output, Python/build caches, temporary files, and local editor metadata while preserving the shipped example configuration.
- No Syncerate runtime behavior changed in this release.

## 0.4.18

Previous version: `0.4.17`.

- Removed Syncerate's automatic stale-resume retry that modified the Syncoid command with `--no-resume`.
- When Syncoid reports that the source snapshot used by an interrupted resumable receive no longer exists, Syncerate now keeps the same Syncoid process alive so Syncoid can run its own receive-state recovery.
- Added dedicated recognition of Syncoid's `resetting partially receive state because the snapshot source no longer exists` warning and report it to terminal/log as a nonfatal recovery action instead of treating it as a generic fatal warning.
- Added explicit recovery-state tracking so `Broken pipe` from the failed resume pipeline is logged as an expected secondary symptom and does not trigger `RetryBrokenPipe` while Syncoid is resetting the stale receive state.
- Added recognition of the replacement `INFO: Sending incremental` / `INFO: Sending full` stage; once it appears, Syncerate logs that stale receive recovery completed and restores normal Broken Pipe handling for the new transfer.
- Removed the obsolete `retry_without_resume` field and one-time resume-retry control flow from `SyncoidAttemptResult` and `run_replications()`.
- Corrected the private-agent command hardening call to pass the `SSHAgentSession` exactly once; this was found by release verification and avoids a runtime argument-count failure when `UseSSHAgent = Yes`.
- Updated `README.md`, `commented_code_map.md`, `config/example-Syncerate.cfg`, and version metadata for the current recovery behavior.
- Preserved dataset validation, SSH authentication modes, private-agent cleanup, normal Broken Pipe retry/exhaustion behavior, missing-destroy-snapshot handling, notifications, MQTT JSON security behavior, system action, and existing exit-code handling.

## 0.4.17

Previous version: `0.4.16`.

- Removed the configured `SyncoidCommand` from structured MQTT JSON status payloads so executed replication command details, endpoints, key paths, and command options are not deliberately exposed to MQTT subscribers.
- Added explicit JSON `title`, sourced from the existing `BackupTitle` configuration value with `Syncerate` as the fallback.
- Kept JSON `name` as a compatibility alias carrying the same title value so existing consumers that already read `name` do not break.
- Updated `config/HomeAssistant-Automation-For-MQTT-JSON.yaml` to prefer JSON `title`, fall back through `name`/`job`, and remove all executed-command text from success and failure Pushover messages.
- Updated `README.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` for the current MQTT JSON security behavior.
- Preserved JSON success/failure semantics, non-retained status publishing, Broken Pipe warning detail, bounded stderr/output, legacy retained MQTT mode, Home Assistant availability, SSH authentication modes, replication behavior, and exit-code handling.

## 0.4.16

Previous version: `0.4.15`.

- Added optional `MQTT_JSON_Status`, disabled by default so the existing retained `mqtt_message` success-only behavior remains unchanged unless explicitly enabled.
- When JSON status mode is enabled, the configured `mqtt_topic` receives non-retained JSON on successful replication completion and on fatal Syncerate failures that occur after configuration has loaded.
- JSON payloads include `status`, Boolean `success`, `name`, `job`, `command`, `exit_code`, `error`, bounded `stderr`, `warning`, and `skipped_datasets`.
- Broken Pipe warning-success runs remain `status: success`, set `warning: true`, and include the skipped dataset pairs.
- JSON status messages are deliberately non-retained so an old success cannot retrigger a Home Assistant automation after Home Assistant or an MQTT subscriber reconnects. The existing Home Assistant availability payload remains retained.
- Added best-effort MQTT failure reporting that preserves the original application exit code if publishing the failure report also fails. MQTT-originated failures do not recursively try to report themselves over MQTT.
- Added `config/HomeAssistant-Automation-For-MQTT-JSON.yaml` with five MQTT triggers and explicit success, failure, and default unknown branches. The duplicate MSI trigger IDs from the supplied automation were replaced with unique `msi_z170` and `msi_z87` IDs.
- Updated the Home Assistant example to use current MQTT trigger YAML with `topic` directly under each MQTT trigger and to consume `trigger.payload_json`.
- Updated `README.md`, `commented_code_map.md`, `config/example-Syncerate.cfg`, compatibility exports, and current version metadata.
- Preserved SSH-agent, legacy Pexpect authentication, Broken Pipe retry, resume, dataset validation, email, system action, legacy MQTT, Home Assistant availability, and exit-code behavior outside the new opt-in JSON mode.

## 0.4.15

Previous version: `0.4.14`.

- Added optional `UseSSHAgent` authentication mode, disabled by default so existing installations retain the legacy Pexpect-through-Syncoid behavior unless explicitly enabled.
- Added `SSHAgentKeyLifetimeSeconds`, defaulting to `3600`, and require it to be a positive whole number.
- Private-agent mode reuses the identity already configured in `SyncoidCommand --sshkey`; it fails before replication if agent mode is enabled without a usable key path or without `ssh-agent`/`ssh-add`.
- Added one isolated foreground `ssh-agent` per Syncerate run with a random mode-`0700` temporary directory, a dedicated mode-`0600` Unix socket, no inherited `SSH_AUTH_SOCK`/`SSH_AGENT_PID`, and no inherited `SSH_ASKPASS`.
- Added direct Pexpect control of `ssh-add` for encrypted-key passphrase entry. This uses the same direct `Pexpect -> OpenSSH` relationship that was verified to work on Ubuntu 26.04, instead of trying to type the passphrase through the nested `Syncoid -> ssh` process chain.
- Added a bounded OpenSSH identity lifetime and a pre-dataset identity check. If the private agent becomes empty after the lifetime expires, Syncerate reloads the same key before starting the next dataset.
- Hardened Syncoid SSH only while private-agent mode is enabled by prepending `ForwardAgent=no`, `StrictHostKeyChecking=yes`, `IdentitiesOnly=yes`, the exact private `IdentityAgent` socket, `AddKeysToAgent=no`, `BatchMode=yes`, and `PreferredAuthentications=publickey`. This prevents agent forwarding, automatic host-key trust, and interactive account-password fallback in agent mode.
- Private-agent cleanup removes identities with `ssh-add -D`, terminates the foreground agent, escalates to kill only when needed, and removes the temporary socket directory in a context-manager `finally` block.
- Preserved the existing `send_secret()`/Pexpect prompt path when `UseSSHAgent` is disabled, including `PassWord = No` safety behavior.
- Preserved Broken Pipe retry, resume, warning, notification, system-action, dataset validation, and exit-code behavior.
- Restored original project files `_config.yaml` and `_layouts/default.html`, which were missing from the 0.4.14 archive, without changing their contents.
- Updated `README.md`, `commented_code_map.md`, `config/example-Syncerate.cfg`, compatibility exports, and current version metadata.

## 0.4.14

Previous version: `0.4.13`.

- Added shared `send_secret()` handling for both SSH account-password prompts and encrypted private-key passphrase prompts.
- Before sending either credential, Syncerate now calls `child.waitnoecho(timeout=3)` so newer OpenSSH versions have time to finish switching the pseudo-terminal into no-echo credential-input mode.
- If no-echo is not observed within the 3-second timeout, the credential is still sent, preserving the previous behavior as a fallback.
- Pexpect output logging is disabled while waiting for and sending the secret, then restored in a `finally` block so credentials are not intentionally written to the `.out` logfile and logging is restored even if the operation raises.
- Kept `PassWord = No` safety behavior unchanged: an unexpected password/passphrase prompt remains a fatal authentication error instead of waiting indefinitely.
- Preserved all 0.4.13 Broken Pipe retry, retry-count, retry-wait, dataset continuation, warning-success, Syncoid warning, resume, exit-code, notification, and system-action behavior.
- Re-exported `send_secret()` from the compatibility `Syncerate.py` entry point alongside the other Syncoid-runner helpers.
- Updated `README.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` for the current credential-input behavior and version.

## 0.4.13

Previous version: `0.4.12`.

- Added optional `BrokenPipeRetryCount` configuration directly below `RetryBrokenPipe`.
- The value is the number of retries allowed after the initial attempt for each individual dataset pair.
- The retry counter is created inside the per-dataset loop, so every dataset starts with the full configured allowance.
- The option defaults to `1` when omitted, preserving the previous one-retry behavior.
- `0` skips an affected dataset immediately after its first detected Broken Pipe. Negative values and non-integers are rejected as configuration errors.
- `BrokenPipeRetryWaitSeconds` now applies before every configured Broken Pipe retry rather than describing only one retry.
- When a dataset exhausts its retries, only that dataset is skipped; the remaining dataset list continues and each later dataset receives its own retry count.
- Preserved the successful final exit code and exact warning-success mail subject when no other fatal error occurs.
- Updated terminal, log, output, and email wording so it reports retry exhaustion rather than assuming exactly two Broken Pipe occurrences.
- Updated `README.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` for all 22 current configuration options.

## 0.4.12

Previous version: `0.4.11`.

- Added optional `BrokenPipeRetryWaitSeconds` configuration directly below `RetryBrokenPipe` in the example configuration.
- The option controls how many whole seconds Syncerate waits before the one allowed Broken Pipe retry.
- The option defaults to `10` when omitted, preserving the previous behavior.
- `0` is accepted for an immediate retry. Negative values and non-integers are rejected as configuration errors.
- Updated warning-success email text to report the configured wait time instead of a hard-coded value.
- Updated `README.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` for the new option.
- Preserved the existing second-Broken-Pipe behavior, successful warning result, dataset-list continuation, exit code, and mail subject.

## 0.4.11

Previous version: `0.4.10`.

- Added a fixed 10-second wait before retrying a dataset after the first detected Broken Pipe.
- The wait occurs only when `RetryBrokenPipe` is enabled and only before the one allowed retry for that dataset pair.
- A second Broken Pipe still skips only the affected dataset, continues the remaining list, keeps the completed run successful when no other fatal error occurs, and uses the existing warning-success email subject.
- Updated the warning-success email body, `README.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` to explain the delay.
- Preserved all other Syncoid warning, retry, exit-code, notification, and safety behavior.

## 0.4.10

Previous version: `0.4.9`.

- Added optional `RetryBrokenPipe` configuration, disabled by default.
- Added case-insensitive detection of `Broken pipe` in Syncoid output.
- When enabled, the first Broken Pipe stops the current attempt and retries the same dataset pair once with the same effective command.
- If Broken Pipe appears on the retry, the affected dataset pair is recorded as skipped and Syncerate continues with the remaining dataset list.
- Kept the final process exit code successful (`0`) when the list completes and no other fatal error occurs.
- Added `ReplicationSummary` to carry nonfatal skipped-dataset information from the Syncoid runner to final notification handling.
- Added `broken_pipe_detected` to `SyncoidAttemptResult` so the process monitor returns the condition explicitly instead of using global state.
- Added warning-success logging to the terminal, `.log`, and `.out` output.
- Added the exact warning-success email subject `Syncerate Succsful - WARNING BROKEN PIPE` and included skipped dataset pairs in the email body.
- Preserved normal Syncoid exit-status behavior when `RetryBrokenPipe` is disabled or omitted.
- Updated `README.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` for the new option and behavior.

## 0.4.9

Previous version: `0.4.8`.

- Restored a prominent disclaimer and liability notice to `README.md`.
- Added an explicit AI-assisted / vibe-coded experimental-software warning.
- Tailored the risk description to Syncerate's actual behavior: Syncoid/ZFS replication, snapshots, target datasets, interrupted-receive handling, optional destructive Syncoid arguments, and the configured shell `SystemAction`.
- Clarified that Syncerate has no application-level dry-run mode.
- Added practical safeguards: inspect the command and dataset pairs, test with non-critical datasets, keep a separate verified backup, limit permissions, and verify logs and destination state.
- Updated current-version references to `0.4.9`.
- No application behavior or command handling was changed.

## 0.4.8

Previous version: `0.4.7`.

- Rewrote `README.md` as a current how-to guide for installing, configuring, and running Syncerate.
- Removed historical-version references and explanations that were only relevant to earlier implementations.
- Audited the README against `syncerate/cli.py`, `syncerate/config.py`, `syncerate/notifications.py`, `syncerate/datasets.py`, and `syncerate/syncoid_runner.py`.
- Documented every current command-line option: `-c` / `--conf`, `-h` / `--help`, and `--version`.
- Documented all 19 current configuration options and when each option is required or read.
- Corrected the required-option descriptions to match the loader: `Mail`, `PassWord`, `DateTime`, `LogDestination`, and `SystemAction` must remain present even when configured as `No`.
- Expanded practical explanations for source/destination pairing, per-destination Syncoid arguments, local and remote execution users, password handling, logging, email, MQTT, Home Assistant, system actions, safety behavior, and exit codes.
- Updated current-version references to `0.4.8`.
- No application behavior or command handling was changed.

## 0.4.7

Previous version: `0.4.6`.

- Split the application implementation from the single `Syncerate.py` file into the requested `syncerate/` package.
- Added `syncerate/__init__.py` as the single source of the application version.
- Added `syncerate/app.py` for application orchestration, successful-run processing, final error logging, and the top-level `main()` exception boundary.
- Added `syncerate/cli.py` for `argparse` command-line handling.
- Added `syncerate/config.py` for INI loading and optional Boolean normalization.
- Added `syncerate/datasets.py` for source/destination list parsing, validation, and `DatasetPair` creation.
- Added `syncerate/errors.py` for exit-code constants and `SyncerateError`.
- Added `syncerate/logging_setup.py` for timestamp creation, log paths, logger handlers, and safe startup configuration logging.
- Added `syncerate/models.py` for `AppConfig`, `RunContext`, `DatasetPair`, and `SyncoidAttemptResult`.
- Added `syncerate/notifications.py` for email, MQTT, Home Assistant MQTT availability, and error-mail handling.
- Added `syncerate/syncoid_runner.py` for password resolution, Syncoid command construction, `pexpect` monitoring, retries, and replication execution.
- Added `syncerate/system_actions.py` for the optional successful-run system command.
- Reduced `Syncerate.py` to an executable compatibility entry point that imports and re-exports the existing public classes, constants, and functions.
- Preserved the existing command line: `./Syncerate.py --conf ...`, `--help`, and `--version`.
- Preserved the version 0.4.6 runtime-state objects and kept importing both `Syncerate.py` and the package free of application startup work.
- Preserved lazy `paho-mqtt` loading and lazy Home Assistant configuration access.
- Preserved all dataset validation, Syncoid output matching, one-time `--no-resume` retry, unavailable-resume continuation, missing-destroy-snapshot handling, local effective-user behavior, remote SSH-user behavior, notification ordering, and exit codes.
- Updated `README.md`, `VERSIONING.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` for the modular application.

## 0.4.6

Previous version: `0.4.5`.

- Corrected the current release number to `0.4.6` so the project continues from version `0.4.5` without reusing an already-created version number.
- Updated `Syncerate.py`, `README.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` so every current-version reference is `0.4.6`.
- Rebuilt and reverified the complete project package.
- No application behavior was changed from version `0.4.5`.

## 0.4.5

- Completed the single-file runtime-state refactor while keeping all application code in `Syncerate.py`.
- Moved command-line parsing, configuration loading, timestamp creation, logger setup, dataset loading, password resolution, replication startup, success handling, and top-level error handling into `main()` and functions called by it.
- Made importing `Syncerate.py` side-effect free: importing defines constants, dataclasses, exceptions, and functions only; it does not require `--conf`, read files, create logs, ask for a password, or start Syncoid.
- Added `AppConfig` to carry configuration values explicitly instead of using runtime configuration globals.
- Added `RunContext` to carry the per-run timestamp and optional `.log`, `.err`, and `.out` paths.
- Added `DatasetPair` to keep each validated source, destination, and per-destination argument set together.
- Added `SyncoidAttemptResult` to return the child process, modified command, repeat state, resume-retry request, and known missing-destroy-snapshot state explicitly.
- Removed runtime globals including parsed arguments, raw configuration state, source/destination lists, resolved passwords, timestamp/log paths, and Syncoid control flags.
- Replaced internal `sys.exit()` calls in list validation, Syncoid monitoring, MQTT handling, mail handling, and error handling with `SyncerateError` exceptions or explicit result objects.
- Kept `sys.exit(main())` only at the executable program boundary.
- Preserved existing exit codes, command construction, source/destination validation, password behavior, lazy MQTT/HA behavior, notification order, one-time `--no-resume` retry, the exact nonfatal unavailable-resume warning, generic warning failure, known missing-destroy-snapshot handling, local effective-user behavior, and remote SSH-user behavior.
- Updated `README.md`, `commented_code_map.md`, and `config/example-Syncerate.cfg` for the refactored application behavior.

## 0.4.4

- Created the first intermediate build of the single-file runtime-state refactor.
- Began moving startup work into `main()` and replacing runtime globals with explicit state objects.
- This intermediate build was completed and fully documented in version `0.4.5`.

## 0.4.3

- Kept local Syncoid and ZFS execution under the effective user that starts `Syncerate.py`; no alternate local account is introduced.
- Added logging of the effective local username and UID before every Syncoid process starts.
- Documented that remote ZFS commands use the SSH user written in the remote source or destination endpoint.
- Added a dedicated handler for Syncoid's exact nonfatal `ZFS resume feature not available ... sync will continue without resume support` message.
- Changed that exact resume-capability message from fatal exit code `4` to a logged warning that waits for Syncoid's real final exit status.
- Kept unrelated Syncoid warnings fatal and preserved the existing resume-retry, authentication, dataset, repeated-pattern, and missing-destroy-snapshot safety behavior.
- Updated `README.md`, `commented_code_map.md`, and the example configuration for current version `0.4.3` behavior.

## 0.4.2

- Removed the GitHub Pages configuration file `_config.yaml` from the distributed project.
- Removed the GitHub Pages layout file `_layouts/default.html` from the distributed project.
- Kept all application, configuration, Home Assistant reference, and documentation files unchanged except for version references.
- Updated application and documentation version references to `0.4.2`.

## 0.4.1

- Removed the unconditional top-level `paho-mqtt` import.
- Added a lazy `paho-mqtt` import inside `send_mqtt_messages()` so the dependency is loaded only when MQTT publishing actually runs.
- Added a clear MQTT exit-code `10` error when MQTT is enabled but `paho-mqtt` is unavailable.
- Made `Use_MQTT` optional with a safe disabled fallback.
- Added support for `No`, `False`, `0`, and `Off` as disabled MQTT and Home Assistant values.
- Made `Use_HomeAssistant` optional.
- Moved Home Assistant option loading into the successful MQTT publishing path.
- Prevented Home Assistant configuration from being accessed during normal startup and configuration logging.
- Kept the Home Assistant availability topic unread unless Home Assistant support is enabled.
- Prevented disabled MQTT integration settings from being accessed for configuration logging.
- Added the application version constant and the `--version` command.
- Updated `config/example-Syncerate.cfg` with all available options and disabled MQTT and Home Assistant defaults.
- Replaced `README.md` with documentation for current application behavior only.
- Added `commented_code_map.md` describing every function, execution stage, command, and safety-related branch.
- Expanded `.gitignore` for Python bytecode, build caches, test caches, and temporary files.

## 0.4.0

Baseline version supplied for this work.

Observed baseline capabilities:

- Reads paired source and destination ZFS dataset lists.
- Validates equal list lengths and matching final dataset names.
- Builds safe argument-list Syncoid commands from `SourceDataSet` and `DestDataSet` placeholders.
- Supports dataset names containing spaces.
- Supports per-destination extra Syncoid arguments.
- Executes Syncoid through `pexpect` and handles known SSH, password, warning, resume, and connection patterns.
- Supports optional logs, email notifications, MQTT publishing, Home Assistant MQTT availability, and a successful-run system action.
