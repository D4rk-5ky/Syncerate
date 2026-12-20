# Syncerate commented code map

This document maps the modular Syncerate implementation in version `0.4.61`. It explains what every module, class, function, command stage, and safety branch does and why it exists.

## Application layout

```text
Syncerate.py
Syncerate.spec
build-pyinstaller.sh
requirements-build.txt
syncerate/
├── __init__.py
├── app.py
├── cli.py
├── config.py
├── datasets.py
├── errors.py
├── logging_setup.py
├── locking.py
├── live_status.py
├── models.py
├── notifications.py
├── syncoid_runner.py
└── system_actions.py
tests/
├── __init__.py
├── helpers.py
├── test_app_and_logging.py
├── test_broken_pipe_continuation.py
├── test_cli_contract.py
├── test_config.py
├── test_datasets.py
├── test_dataset_validation_reporting.py
├── test_locking.py
├── test_live_app_integration.py
├── test_live_status.py
├── test_mqtt_compatibility.py
├── test_no_matching_snapshots.py
├── test_notifications.py
├── test_packaging.py
├── test_privacy_hygiene.py
├── test_review_regressions.py
├── test_sandbox_findings.py
├── test_suite_hygiene.py
├── test_syncoid_runner.py
├── test_system_actions.py
├── test_transfer_progress.py
└── sandbox/                       (no __init__.py: not part of normal discovery)
    ├── README.md
    ├── sandbox_env.sh
    ├── run_sandbox_tests.sh
    ├── sandbox_support.py
    └── test_sandbox_e2e.py
```

The dependency direction is intentionally one-way:

```text
Syncerate.py
    -> syncerate.app
        -> cli / config / locking / datasets / logging_setup
        -> live_status / notifications / syncoid_runner / system_actions
            -> models / errors
```

Lower-level modules do not import `app.py` or `Syncerate.py`. This prevents circular imports and keeps each module independently testable.

Importing `Syncerate.py` or `syncerate` only defines/imports code. It does not:

- parse command-line arguments;
- require `--conf`;
- read a configuration file;
- create log files;
- read dataset lists;
- request a password;
- import `paho-mqtt`;
- start Syncoid;
- send notifications;
- execute a system action.

All runtime work begins when `main()` is called.

## `Syncerate.py`

This remains the executable used by existing commands:

```bash
./Syncerate.py --conf /path/to/Syncerate.toml
./Syncerate.py --help
./Syncerate.py --version
```

It imports and re-exports the existing public constants, classes, and functions so code that imports names from `Syncerate.py` remains compatible; `EXIT_OUT_OF_SPACE` is now re-exported as well. The only process exit is:

```python
if __name__ == "__main__":
    sys.exit(main())
```

Keeping `sys.exit()` at this boundary means internal modules return values or raise `SyncerateError` instead of terminating the interpreter unexpectedly.

## `syncerate/__init__.py`

### `VERSION` and `__version__`

```python
VERSION = "0.4.61"
__version__ = VERSION
```

This is the single authoritative application version. `cli.py` uses it for `--version`, and `Syncerate.py` re-exports it for compatibility.

## `syncerate/errors.py`

This module contains shared exit codes and the application exception. Keeping these values in a dependency-light module lets every other module use the same codes without circular imports.

### Exit-code constants

- `EXIT_OK = 0`: successful run.
- `EXIT_LIST_ERROR = 1`: source/destination parsing or validation failed.
- `EXIT_SCRIPT_ERROR = 2`: application/configuration failure or exhausted ordinary Broken Pipe retries.
- `EXIT_WARNING = 4`: resume support is unavailable and `ContinueWithoutResume` is false.
- `EXIT_PASSWORD_DENIED = 5`: password, SSH permission, or ZFS permission failure.
- `EXIT_CONNECTION_TIMEOUT = 6`: remote connection timed out.
- `EXIT_CONNECTION_REFUSED = 7`: remote connection was refused.
- `EXIT_DATASET_MISSING = 8`: Syncoid skipped a dataset.
- `EXIT_REPEATED_PATTERN = 9`: one output pattern repeated beyond its safety limit.
- `EXIT_MQTT_ERROR = 10`: optional MQTT dependency or publish operation failed.
- `EXIT_SYSTEM_ACTION_ERROR = 11`: reserved for system-action failures; current behavior still logs system-action exceptions without converting them to this code.
- `EXIT_OUT_OF_SPACE = 12`: a confirmed full-line, non-warning ZFS ENOSPC diagnostic. Fatal even when missing-dataset continuation or Broken Pipe retry is enabled.
- `EXIT_BACKUP_LOCKED = 13`: a prior run holds this TOML's exclusive lock; report the failure without starting replication.
- `EXIT_LOCK_ERROR = 14`: the lock file cannot be opened or safely held; fail closed instead of launching an unprotected run.

### `SyncerateError`

A known application exception carrying:

- `message`: text for the error log;
- `exit_code`: final process code;
- `kind`: `list`, `known_child`, `syncoid`, `mqtt`, `script`, `locked`, or `lock_error`;
- captured `pexpect` output when relevant;
- optional `dataset_validation_report`: the complete structured source/destination audit for a preflight list error. This avoids trying to reconstruct the dataset pairs from bounded error text after the failure.

It replaces internal `sys.exit()` calls. `app.main()` catches it, logs the correct diagnostics, optionally publishes a JSON MQTT failure status, optionally sends error mail, and returns its exit code.

## `syncerate/locking.py`

This module enforces mutual exclusion for the **full canonical TOML filename and directory**, rather than a globally shared application lock. It uses the Linux/POSIX kernel's advisory `fcntl.flock` (open descriptor lifetime); no lock switch is exposed because failing open is safer than running an accidental duplicate backup.

### `BackupLock` and `BackupLock.__init__(path, fd)`

Stores the canonical `.toml.lock` pathname and the locked, open descriptor. The owner alone retains this descriptor; a rejected instance never receives or releases the original run's descriptor.

### `BackupLock.acquire(config_path)` (classmethod)

1. Resolve absolute TOML path and symlink aliases with `Path.resolve()`. Different configuration paths (including matching basenames under different directories) retain independent locks; hard-link aliases with genuinely different names are independent by the pathname rule.
2. Open `<canonical-path>.lock` with `O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW` (where supported), permission mode `0600` on creation, and require a regular, single-hard-link inode. Reject unsafe symlinks/multi-linked files or failed filesystem access rather than running unlocked.
3. Attempt **non-blocking exclusive** `fcntl.flock(fd, LOCK_EX | LOCK_NB)`. A conflict immediately raises `SyncerateError(kind="locked", exit=13)`; other initialization problems raise `SyncerateError(kind="lock_error", exit=14)`.
4. For an owned lock, write marker, resolved config path, PID, hostname and UTC start time. The metadata helps diagnosis, but **file existence or a stale PID never decides ownership**. The kernel lock is authoritative.
5. Return an owner object that remains open until the caller calls `release()`. Any initialization exception closes the new descriptor without touching an existing owner.

### `BackupLock.release()`

Idempotently closes the file descriptor; normal completion, `main()`'s `finally`, and OS process teardown release the kernel lock. Intentionally **does not unlink the lock inode**, because deletion while a process holds a file lock permits a second process to create and lock a different inode for the very same configuration.

For multi-hosts or unusual shared/network mounts, `flock` propagation needs independent operator verification. Different `.toml` configs pointing to the same ZFS destination are intentionally **not mutually exclusive**. As a separate existing logging constraint, different configs sharing an identical `LogDestination`/`DateTime` value may use matching log filenames; operators should configure separate log directories for simultaneous jobs.

## `syncerate/live_status.py` — optional per-backup MQTT/HA monitor

All functions in this module are independent of legacy notification publishing.
Only the lock-owning run initializes `LiveBackupMonitor`. An error in optional
live reporting is logged but cannot change exit codes, retry policy, dataset
preflight validation, locked-run safety, mail, or legacy MQTT behavior.

### `utc_timestamp()`

Produces timezone-aware UTC ISO-8601 strings for event, heartbeat and result
metadata, allowing sensors on different hosts to be compared reliably.

### `backup_identity(config_path, hostname=None)`

Resolves the canonical TOML path (including symlink aliases), gets the hostname,
produces a short topic-safe hostname/config stem and appends 12 hex digits from a
SHA-256 hash of host plus full canonical path. The display name does not affect
identity; different hosts and directories get independent topics.

### `ha_entity_slug(text)`

Normalizes text to a Home Assistant entity object ID: lowercase `[a-z0-9_]`,
runs collapsed to one underscore, no leading/trailing underscore (falls back to
`syncerate`). Needed because backup IDs may contain `-`, which entity IDs do
not allow; an invalid `default_entity_id` would be rejected by Home Assistant.

### `discovery_messages(monitor)`

Creates **thirteen retained** Home Assistant MQTT Discovery messages: twelve live
sensors (status, current dataset, total/completed/failed datasets, transferred
bytes, elapsed seconds, heartbeat timestamp, current stream estimated bytes, observed bytes, percentage and reported bytes/second), plus one retained-last-result
sensor. Live sensors use `expire_after=3*LiveHeartbeatSeconds` to detect a lost
heartbeat; last result is not expired. All sensors share one device identifier
based on the backup's stable ID. Progress fields are numeric measurements;
JSON null maps to unknown through the plain value template. The percentage sensor
also exposes the full current Syncoid heading and counter-observation timestamp
as attributes, avoiding HA's short sensor-state length limit. Returns no messages
when discovery is disabled. Every entry carries the legacy `object_id` (for
Home Assistant before 2026.4) and `default_entity_id = "sensor." +
ha_entity_slug(...)` (Home Assistant 2026.4+ ignores `object_id` and only
honours `default_entity_id`). `unique_id` is unchanged, so entities already in
the Home Assistant registry keep their IDs.

### `LiveBackupMonitor.__init__(config, logger, *, dry_run=False)`

Builds a per-process/run UUID, topics, initial `running` state, timestamp,
mutable counters guarded by a short local threading lock, connection status,
and a stop event. Current stream progress starts unknown (JSON null). No network call is made in the constructor.

### `LiveBackupMonitor._publish(topic, payload, *, retain=False, qos=0)`

Queues a message only when the background MQTT connection is available; never
waits for broker acknowledgement or raises a replication-visible error. Logs
queue/publish failures. The final result/discovery use QoS1 and retain; live
status and events are not retained.

### `LiveBackupMonitor._payload()`

Copies counters under the local lock and adds current monotonic runtime, backup
name and ID, host, run ID, dry-run marker and UTC heartbeat timestamp, encoded
as JSON. No password, full TOML, SSH key or Syncoid command is transmitted.

### `LiveBackupMonitor._heartbeat()`

Background daemon thread that waits the configured N seconds, then publishes
fresh non-retained status until the stop event is set. It never calls ZFS or
changes Syncoid state.

### `LiveBackupMonitor._on_connect(client, userdata, flags, reason_code, properties=None)`

Paho 1.x/2.x callback (optional properties argument). On a successful broker connection or reconnect, republishes
retained Discovery config and the current non-retained state. Optionally emits
the start event at most once, and re-emits a completed retained result if
available. Broker rejection/callback exceptions are logged nonfatally.

### `LiveBackupMonitor._on_disconnect(client, userdata, disconnect_flags, reason_code=None, properties=None)`

Clears broker-connected state so a temporarily unreachable broker cannot be
mistaken for a successful publication. Automatic Paho reconnect remains active.

### `LiveBackupMonitor._event(event_type, **fields)`

Creates a non-retained JSON event on the backup's dedicated events topic for
optional start, completion, failure or duplicate reporting. Include backup
identity, unique run ID, UTC timestamp and applicable error/exit information.

### `LiveBackupMonitor.start()`

Lazily imports optional Paho MQTT, creates the appropriate Paho 1.x or native 2.x persistent client with existing
broker credentials, configures bounded reconnect delays, starts its network
loop and independent heartbeat daemon. Any initialization error merely warns;
the backup proceeds even if live MQTT support is unavailable.

### `LiveBackupMonitor.progress(stage, pair, summary)`

Runner callback called when a pair starts (clearing all prior stream fields), finishes a transfer attempt,
completes or is skipped due to missing data. The runner increments
`attempted_datasets` before a pair starts, so `summary.failed_datasets`
(attempted minus completed) includes the pair that is still running. For the
in-progress stages `started` and `updated` the monitor therefore subtracts that
one pair; `failed`, `completed` and `finish()` use the exact counts. Without
this, the live "Failed datasets" sensor showed 1 during every healthy transfer. Copies the existing exact dataset
counters and most recently measured transfer total; no extra ZFS work and no
new timeout/retry behavior. Sends an immediate status update after non-start
stages (including the start of a new pair), in addition to periodic heartbeats.

### `LiveBackupMonitor.transfer_progress(snapshot)`

Copies the parser's current stream estimate, observed maximum byte count,
unclamped percentage and last reported byte rate into the existing locked
state. Records a UTC `progress_observed_at` timestamp only when a byte counter
was observed, and ignores callbacks after completion. Does no network I/O;
`_heartbeat`, connection refreshes, dataset lifecycle publications and `finish`
reuse the cached readings in their existing status payload. A new stream or
attempt clears unknown values instead of carrying forward an old estimate.
`current_transfer` keeps the complete Syncoid heading so recursive child and
snapshot identity are available without guessing the whole pair's remaining size.

### `LiveBackupMonitor.planned(total)`

Publishes the validated dataset count after the original preflight check; a
mismatch never starts replication but can still be reported as a final failure.

### `LiveBackupMonitor.finish(status, exit_code, *, error="", summary=None)`

Idempotently snapshots final counters, stops heartbeats, publishes non-retained
terminal state and retained `last_result`, and optionally emits a non-retained
completion/failure event. A short bounded delivery grace period helps fast
runs; monitoring failures never replace real replication/notification errors.

### `LiveBackupMonitor.stop()`

Stops the heartbeat thread and releases the Paho network loop/client in the
application `finally` block, before releasing the TOML lock; prevents a
completed job from continuing to send a running heartbeat. It is idempotent:
after cleanup it sets the client to `None`, because a successful run calls it
once before `SystemAction` (to flush the final result) and again in `finally`.

### `publish_duplicate_event(config, logger, *, reason, exit_code)`

Best-effort one-shot event attempted **only** when lock acquisition fails.
Uses an independent daemon sender with a one-second maximum wait. Critically
publishes ONLY a non-retained `duplicate_rejected` event, never live status,
Discovery or retained last-result topics, so the lock owner remains RUNNING.

### `app.main()` and `syncoid_runner.run_replications()` integration

`main()` owns the monitor **only after** successfully acquiring `BackupLock`,
starts it before preflight and stops it before releasing the lock. All normal
success/dry-run and known/unexpected error boundaries call `finish()`. Lock
rejections never initialize the owner monitor; their independent event is
optional and cannot overwrite the current owner's state. The runner gains an
optional `progress_callback(stage, dataset_pair, summary)` keyword argument
with a default of `None`, plus a separate `transfer_callback(snapshot)` passed
through each `ssh_command` attempt to `TransferByteCounter`. The latter updates
only local measurement state; it never publishes on every line. Existing calling
code is unchanged unless live monitoring is enabled. It records existing counters, without changing
replication, resume, ENOSPC, Broken Pipe or missing-dataset handling.

## `config/HomeAssistant-Live-Backup-Alerts.yaml`

Optional Home Assistant automation examples, not loaded by Syncerate itself.
The wildcard `syncerate/+/events` MQTT trigger can dispatch failure and duplicate
notifications through the user's `notify.pushover` service. The live status
sensor trigger uses `from: running` and `to: unavailable` to avoid raising a
false interruption alarm when a completed sensor expires normally. An optional
four-hour running-state duration trigger can highlight a backup that takes
unusually long. Replace the example entity IDs and notification service name;
these automations are separate from Syncerate's own success/failure mail path.

## `tests/test_live_status.py`

The `LiveStatusTests` methods verify the individual guarantees:

- `test_identity_distinguishes_host_and_directory_and_resolves_symlinks()`: path/host identity independence and same-path alias stability.
- `make_connected()`: constructs a fake connected MQTT client with isolated message capture to avoid an actual broker.
- `test_ha_discovery_is_retained_unique_and_live_expires()`: discovery entity/topic names, per-device grouping, live sensor expiry and absence of last-result expiry.
- `test_progress_and_end_result_retention_and_event_controls()`: current dataset and counters, retained final result, non-retained status and exactly-once terminal event.
- `test_failure_retains_result_and_does_not_claim_unattempted_are_failed()`: partial-attempt failure statistics and failure event exit code.
- `test_opt_out_discovery_and_events()`: optional Discovery/events disabled without suppressing last result.
- `test_unavailable_broker_is_best_effort_even_if_start_fails()`: missing Paho cannot abort the run or delay the shutdown indefinitely.
- `test_background_paho_client_start_publishes_discovery_then_live_state()`: fake Paho v2 network setup, credentials, callbacks, startup event and graceful cleanup.
- `test_duplicate_event_never_writes_live_or_last_result()`: rejection event cannot overwrite the lock owner's live status/result.
- `test_broker_credentials_required_for_live_only_and_option_validation()`: live-only broker validation, heartbeats and documented defaults.

The `FakeClient` methods `__init__()`, `publish()`, `disconnect()`, and `loop_stop()` provide deterministic simulated MQTT queueing and teardown; no network request occurs.

## `tests/test_live_app_integration.py`

The `LiveAppIntegrationTests` methods are ` _files()` (constructs safe test TOML and source/destination list files), `test_monitor_instantiated_after_lock_only_and_finished_on_dry_run()` (lifecycle and real lock order), `test_failed_preflight_produces_live_failed_result_but_never_replicates()` (no transfer for mismatched names), `test_live_progress_callback_flows_into_runner_without_changing_legacy_defaults()` (optional runner injection without changing normal callers), and `test_duplicate_start_never_creates_status_monitor_or_releases_owner()` (no owner publications from rejected launches). Test patching replaces actual replication and MQTT delivery to avoid production side effects.

## `syncerate/models.py`

This module contains typed runtime state only. It does not start work or import higher-level modules.

### `AppConfig`

Immutable validated configuration state loaded from one TOML file. The loader converts category-owned TOML keys into typed fields so runtime code does not have to reparse raw strings.

Important fields:

- `config_path`: selected TOML path used in diagnostics;
- `raw_config`: parsed nested TOML dictionary retained for safe startup configuration logging;
- `mail_option` / `send_mail_on_success`: `[mail]` recipient-or-`"No"` control and its native Boolean success gate;
- `system_option`: `[runtime].SystemAction`, a trusted success-only command or `"No"`;
- `dry_run`: `[runtime].DryRun`, default `false`; CLI `--dry-run` may only force it on;
- `continue_on_missing_dataset`: `[runtime].ContinueOnMissingDataset`, default `false`; false stops after recording the first recognized missing dataset/pool, true continues later pairs, and either mode keeps the run failed;
- `continue_on_no_matching_snapshots`: `[runtime].ContinueOnNoMatchingSnapshots` (0.4.61), default `false`. Applies when Syncoid refuses a pair with `Target ... exists but has no snapshots matching with ...!`: false keeps the historical stop (exit `2`), true records the pair and continues later pairs; either mode keeps the run failed;
- `use_mqtt` / `send_mqtt_on_success` / `mqtt_json_status`: typed `[mqtt]` feature switches;
- `broker_address`, `broker_port`, `mqtt_username`, `mqtt_password`, `mqtt_topic`, `mqtt_message`, `mqtt_json_topic`: validated `[mqtt]` transport/payload settings, stored directly instead of lazily rereading the raw config;
- `use_home_assistant` / `home_assistant_available`: typed `[home_assistant]` settings;
- `datetime_format` / `log_destination`: `[logging]` filename format and destination, with string `"No"` normalized to `None`;
- `backup_title` / `backup_comment`: optional `[backup]` metadata; TOML multiline strings are supported for comments;
- `source_list_path`, `destination_list_path`, `syncoid_command`: `[syncoid]` dataset-list and command-template settings;
- `continue_without_resume`, `retry_broken_pipe`, `broken_pipe_retry_count`, `broken_pipe_retry_wait_seconds`: `[runtime]` replication runtime/error-handling policy settings;
- `continue_on_broken_pipe` (default `false`) and `broken_pipe_max_datasets` (default `0` = no limit): `[runtime].ContinueOnBrokenPipe` / `BrokenPipeMaxDatasets`, added in 0.4.59. They decide whether a pair that exhausted its Broken Pipe retries stops the run or is skipped so later pairs continue, and how many skipped pairs are allowed before the run is stopped;
- `password_option`, `use_ssh_agent`, `ssh_agent_key_lifetime_seconds`: `[ssh]` credential/agent settings.

Native TOML Booleans are retained as Python `bool` values; quoted `"true"`/`"false"` strings are rejected by the loader. String-valued controls such as `PassWord = "No"`, `Mail = "No"`, `LogDestination = "No"`, and `SystemAction = "No"` remain strings because those settings can also hold real values.

Properties:

- `mail_enabled`: true when `Mail` is not the string `"No"`; centralizes the mail-disable rule.
- `system_action_enabled`: true when `SystemAction` is not `"No"`; prevents callers from duplicating string normalization.
- `logging_enabled`: true only when `LogDestination` was normalized to a real directory.

### `RunContext`

Immutable per-run timestamp and optional `.log`, `.err`, and `.out` paths. `logging_enabled` reports whether file logging is active. Keeping these paths in per-run state avoids mutable module globals.

### `DatasetPair`

One preflight-validated source dataset, destination dataset, and tuple of destination-side extra arguments. It is the unit processed sequentially by the replication runner.

### `DatasetComparison`

One immutable, 1-based line-by-line preflight comparison holding the full source and destination (or `None` for missing entries) and a plain-English mismatch reason. Separate from `DatasetPair`: invalid or unmatched paths must never become runnable replication work.

### `DatasetValidationReport`

The source/destination counts plus **all** validated matching and mismatching comparisons, with list order preserved inside each category. This report travels on `SyncerateError.dataset_validation_report` and is reused by email, MQTT and terminal output.

### `SyncoidAttemptResult`

Mutable result from one monitored Syncoid child attempt. It carries the child/argv, repeated-pattern and warning state, Broken Pipe state, recognized missing-dataset/pool evidence, Syncoid's "no matching snapshots" refusal (`no_matching_snapshots_detected` plus the `Target ... !` sentences in `no_matching_snapshots_messages`, 0.4.61), whether bounded missing-data cleanup had to force-stop the child, measured `pv` bytes, and transfer-measurement completeness. Returning this structure lets higher layers distinguish safe continuation cases from ordinary fatal exits without reparsing raw output.

### `SSHAgentSession`

One isolated private `ssh-agent` process plus its temporary directory/socket/environment, identity path, `ssh-add` path, and key lifetime. Explicit state makes teardown deterministic.

### `MissingDatasetFailure`

One failed `DatasetPair` plus the recognized ZFS/Syncoid messages proving a dataset or pool was missing. These records feed exit-code-8 logs, MQTT JSON, and email reports.

### `NoMatchingSnapshotsFailure`

One `DatasetPair` that Syncoid refused because the existing target shares no snapshot or bookmark with its source, plus Syncoid's `Target ... exists but has no snapshots matching with ...!` sentence(s) without the `CRITICAL ERROR:` prefix. Added in 0.4.61. These records feed the logs, the failure mail and the MQTT JSON `failed_datasets` reasons.

### `ReplicationSummary`

Aggregate state for the configured dataset list: exhausted Broken Pipe pairs, missing-dataset/pool failures, "no matching snapshots" refusals (`no_matching_snapshot_failures`), transferred bytes and measurement completeness, plus dataset counters. `total_datasets` is optional until validation completes; `attempted_datasets` increments once per pair, not per retry; `completed_datasets` increments only after Syncoid exits zero. The object is created in `main()` before replication and passed into `run_replications()`, so an exception does not erase earlier successful/failed pair statistics.

Properties:

- `failed_datasets`: computed as attempted minus completed; not-yet-attempted pairs are excluded. This avoids incorrectly labeling future pairs as failed after an early fatal error.

- `broken_pipe_failed_datasets` (field): pairs skipped after exhausting their Broken Pipe retries while `ContinueOnBrokenPipe` is enabled, in run order. Before 0.4.59 nothing filled this list.
- `has_broken_pipe_warning`: true when at least one pair exhausted its configured ordinary Broken Pipe retries and was skipped. Despite the historical name, `main()` treats it as a failure (exit `2`, or `8` together with missing data).
- `has_missing_dataset_failure`: true when at least one missing dataset/pool failure was recorded. This drives the final exit-code-8 failure path whether continuation was disabled or enabled.
- `no_matching_snapshot_failures` (field) and `has_no_matching_snapshot_failure` (0.4.61): pairs Syncoid refused for lack of a common snapshot, in run order. Filled in both policy modes (and together with a missing-dataset failure from the same attempt) so every failure report can name the pair. When the list finished with continuation enabled, `main()` turns a non-empty list into the final exit-`2` failure.

## `syncerate/cli.py`

### `parse_arguments(argv=None)`

Creates the `argparse` parser only when called.

Supported flags/commands:

```bash
./Syncerate.py --conf /path/to/Syncerate.toml
./Syncerate.py -c ./config/Syncerate.toml
./Syncerate.py --conf ./config/Syncerate.toml --dry-run
./Syncerate.py --help
./Syncerate.py --version
```

- `--conf FILE` / `-c FILE`: required for real and dry runs; selects the TOML file and has no hidden/default path. Relative paths stay relative to the caller's current working directory.
- `--dry-run`: one-way override that forces application dry-run on even when `[runtime].DryRun = false`. It never forces a configured dry run off. Dry run validates configuration/dataset pairing and builds/reports each exact command, but does not resolve/request credentials, start the private SSH agent, start Syncoid, transfer data, or execute `SystemAction`. Success notifications still obey `[mail].SendMailOnSuccess` and `[mqtt].SendMQTTOnSuccess`; handled failures use the independent failure-notification path.
- `-h` / `--help`: argparse built-in help; prints full syntax/descriptions/examples and exits before runtime work.
- `--version`: argparse version action using `%(prog)s` plus the authoritative `VERSION`; exits before configuration/runtime work.

`RawDescriptionHelpFormatter` preserves the multi-line examples. The optional `argv` argument lets tests exercise parsing without mutating process arguments.

## `syncerate/config.py`

This module owns the TOML schema, parsing, type validation, and startup validation. It uses Python 3.11+'s built-in `tomllib`; no runtime third-party TOML dependency is required.

### `CONFIG_SECTIONS`

Ordered tuple derived from `CONFIG_OPTION_LOCATIONS`, so startup logging follows the same category order as the schema/example and cannot drift independently. Unknown tables are not echoed by the startup logger.

### `CONFIG_OPTION_LOCATIONS`

Single schema map assigning every supported configuration key to its owning table. Regression tests compare both `load_app_config()`'s actual helper-based option accesses and `config/example-Syncerate.toml` against this map exactly, preventing a supported option from being added to code without also being represented in the example. It currently contains 40 options.

### `option_is_enabled(value)`

Small legacy compatibility helper retained for external imports from older releases. It recognizes the historical enabled text values (`YES`, `TRUE`, `1`, `ON`), but the TOML loader itself does **not** use it: Boolean settings must be native TOML `true`/`false`.

### `validate_syncoid_command_template(command_template)`

Parses `SyncoidCommand` with `shlex.split()`, rejects empty/malformed commands, and requires exactly one `SourceDataSet` and one `DestDataSet` placeholder. Validation happens during config loading and command construction so unsafe/malformed templates fail before a child process starts.

### `_section(raw_config, name)`

Returns one TOML table as a dictionary. Omitted optional tables are treated as empty; a non-table value under a recognized table name is rejected.

### `_required_text(section, section_name, option_name)`

Reads a required non-empty TOML string and reports errors with its qualified `section.option` name. It centralizes required string type/emptiness checks.

### `_optional_text(section, section_name, option_name, *, fallback="", strip=True)`

Reads an optional TOML string, returns a caller-provided fallback when omitted, rejects non-string values, and optionally preserves leading/trailing content for payload/password/comment fields where stripping would change meaning.

### `_boolean(section, section_name, option_name, *, fallback=False)`

Reads a native TOML Boolean and rejects quoted strings, integers, and other substitutes. This avoids the old INI ambiguity where a typo could be misinterpreted as disabled.

### `_integer(section, section_name, option_name, *, fallback)`

Reads a true TOML integer while explicitly rejecting booleans, floats, and strings. Callers add range validation for ports, retry counts/waits, and SSH-agent lifetime.

### `load_app_config(config_path)`

Loads the selected TOML file with `tomllib`, retrieves each category, validates required/optional values and ranges, validates `SyncoidCommand`, and returns immutable `AppConfig`.

Category ownership is intentional:

- `[backup]`: `BackupTitle`, `BackupComment`;
- `[syncoid]`: list paths and command template;
- `[ssh]`: `PassWord`, `UseSSHAgent`, key lifetime;
- `[mail]`: `Mail`, `SendMailOnSuccess`;
- `[mqtt]`: MQTT enable/success/JSON switches plus broker credentials/topics/payload;
- `[home_assistant]`: HA enable and availability topic;
- `[logging]`: `DateTime`, `LogDestination`;
- `[runtime]`: `DryRun`, `SystemAction`, `ContinueOnMissingDataset`, `ContinueOnNoMatchingSnapshots`, `ContinueWithoutResume`, `RetryBrokenPipe`, `BrokenPipeRetryCount`, `BrokenPipeRetryWaitSeconds`, `ContinueOnBrokenPipe`, `BrokenPipeMaxDatasets`.

`ContinueOnMissingDataset` defaults to `false`; if omitted or false, the first recognized missing dataset/pool is recorded and stops the remaining pair list. When true, later configured pairs are attempted, but the final result still fails with exit code `8` and failure reporting. `ContinueOnNoMatchingSnapshots` (0.4.61) is an optional native Boolean that defaults to `false`, so a configuration without it behaves exactly as 0.4.60. `SendMailOnSuccess`, `SendMQTTOnSuccess`, and `ContinueWithoutResume` default to `true` to preserve established behavior when omitted.

Enabled MQTT channels trigger broker/port/topic validation before replication. `mqtt_json_topic` must not collide with retained legacy/HA topics. Secrets and payload/topic fields are copied into typed `AppConfig` fields so notification code no longer reparses raw configuration.

`ContinueWithoutResume`, `RetryBrokenPipe`, `BrokenPipeRetryCount`, and `BrokenPipeRetryWaitSeconds` are runtime policy options. A migration guard rejects those four names if they are mistakenly left in `[syncoid]`, so an older-category setting cannot be silently ignored and replaced by a default.

Malformed TOML and invalid startup settings become clear configuration errors before dataset access, credential prompts, MQTT imports, or external commands.

## `syncerate/logging_setup.py`

### `create_run_context(app_config, *, suffix="")`

Creates the current timestamp and derives:

```text
Syncerate-<timestamp>.log
Syncerate-<timestamp>.err
Syncerate-<timestamp>.out
```

When logging is disabled it returns a context with no file paths.

The optional `suffix` is normally empty. Duplicate/lock-error launches use a unique suffix containing the PID and UUID token, so separate rejection `.log`/`.err` paths cannot truncate the first run's files when their normal timestamp would coincide. This is essential because log handlers open log files with `mode="w"`.

### `get_logger(run_context)`

Configures the named `syncerate` logger.

Always adds:

- INFO output to the terminal.

When file logging is enabled, also adds:

- an INFO `.log` handler;
- an ERROR-only `.err` handler.

Both file handlers are opened with `encoding="utf-8"`. The default would follow
the process locale; under a Latin-1 or ASCII locale non-ASCII text (for example
a Danish `BackupComment`) was then written in a different encoding or dropped,
and `MailTo()`, which reads the files back as UTF-8, failed to send the mail.

Existing handlers are closed and removed first so repeated `main()` calls in tests do not duplicate output.

### `get_console_logger()`

Creates a terminal-only logger for errors occurring before configuration or log-path creation completes.

### `_format_multiline_value_lines(prefix, value)`

Returns aligned physical text lines for one labelled multiline value. Both the logger path and the plain-text email/final-summary formatter reuse this helper so continuation indentation is defined in one place.

### `log_multiline_value(logger, prefix, value)`

Writes `_format_multiline_value_lines()` one physical line at a time. This keeps every comment/configuration line inside a real logging record so terminal and `.log` output retain timestamps/levels instead of allowing embedded newlines to create unprefixed text.

### `log_backup_metadata(app_config, logger)`

Shared title/comment renderer used by startup logging. It reuses `log_multiline_value()` so one-line and multiline `BackupComment` values follow the same formatting path without duplicated line handling. When both `BackupTitle` and `BackupComment` are present, it writes one blank logging record between them for readability; title-only/comment-only configurations avoid the extra blank line.

### `format_runtime_duration(elapsed_seconds)`

Converts the non-negative monotonic elapsed duration to `HH:MM:SS.mmm`. Millisecond precision is retained for short runs and hours are not limited to two digits.

### `format_transfer_size(transferred_bytes)`

Formats the non-negative measured byte total using 1024-based thresholds and automatically selects `KB`, `MB`, `GB`, or `TB`, always with two decimal places. Values below 1 KiB are intentionally rendered as a fractional `KB` so the final summary stays inside the requested unit set instead of adding a separate bytes unit.

### `format_missing_dataset_failures(replication_summary)`

Formats every recorded missing-data failure as `source -> destination` followed by the matched ZFS/Syncoid lines. It is shared by the top-level error diagnostics and failure email so the same pair/reason formatting is not duplicated.

### `format_no_matching_snapshot_failures(replication_summary)`

Formats every `NoMatchingSnapshotsFailure` as `- source -> destination` followed by Syncoid's indented `Target ... !` sentence (or a generic sentence when none was captured). Shared by `main()`'s final error, the terminal/`.log`/`.err` diagnostics, and every failure email variant that lists refused pairs (0.4.61).

### `format_broken_pipe_failures(replication_summary)`

Formats every pair in `broken_pipe_failed_datasets` as `- source -> destination` followed by `Broken Pipe retries exhausted; dataset skipped.` One formatter is shared by the runner's limit error, `main()`'s final error and its missing-data combination, the terminal/`.log`/`.err` diagnostics, and the failure email, so all of them list the same pairs.

### `format_final_run_summary(app_config, elapsed_seconds, replication_summary=None, *, dry_run=False, planned_dataset_count=None)`

Builds the canonical plain-text final summary shared by logging and email. It renders `Final run summary`, one blank line, then the optional metadata. When both metadata fields exist it renders `BackupTitle`, one blank line, the multiline `BackupComment` with aligned continuation lines, and another blank line. For real-run summaries it always renders `Data transferred`, using `format_transfer_size()` only when measurement is complete, otherwise `Unavailable`. It places `Total datasets`, `Completed datasets`, `Failed datasets`, then `Total runtime` in that order. After assembling all sections it inserts an empty line between any adjacent non-empty physical lines without removing existing empty lines, so each metadata line (including multiline-comment continuations), real-run or dry-run statistic, and runtime is separated by at least one empty line in terminal, `.log`, and both email variants. Unknown totals from preflight failures are rendered `Unavailable`, not guessed. For `dry_run=True`, the summary instead renders `Run mode : DRY RUN (no replication performed)`, the planned-count line when known, then the three dataset statistics with zero completed and failed; it omits `Data transferred` because no child process was started. The missing-dataset/pool path follows `continue_on_missing_dataset`: false stops after recording the first recognized missing dataset/pool; true continues later pairs but keeps the run failed. A continue-enabled run that reaches the end may pass the completed summary and report its measured transfer total alongside exit code `8`. Keeping this as plain text prevents terminal, `.log`, and email layouts from drifting apart.

### `log_final_run_summary(app_config, elapsed_seconds, logger, replication_summary=None, *, dry_run=False, planned_dataset_count=None)`

Writes `format_final_run_summary()` one physical line at a time through the normal logger, wrapped in the existing separator block. On real success this happens before mail is constructed, so the file handler has already written/flushed both the transfer total and runtime into `.log`. Dry-run success/failure uses the same logger path with the explicit dry-run mode/planned-count fields and no transfer claim. Interrupted failure paths now pass the shared in-progress summary, mark transferred byte measurement unavailable on a fatal in-progress child failure, and show the accurate pair totals. A continue-enabled missing-data failure may still pass its final measured transfer total.

### `log_startup_configuration(app_config, run_context, logger)`

Logs startup details while hiding secrets.

It logs only the recognized TOML tables in `CONFIG_SECTIONS`, never arbitrary extra tables. It omits `PassWord`, MQTT username/password, common secret-like option names (`password`, `secret`, `token`, `credential`, API-key forms), and disabled integration-only settings. This preserves useful diagnostics while reducing the chance that a future secret option is echoed accidentally.

The startup `Backup information` heading is followed by a blank logging record before the metadata for readability. Backup metadata and other configuration values are emitted through `log_multiline_value()`, so TOML multiline strings cannot inject unprefixed physical lines into the output.

On a structured preflight mismatch, `app.main()` preserves the original exit code `1` and holds the TOML safelock through failure mail/MQTT. It reports `Total datasets` as the source-list count but zero replication-attempt failures, and renders the full comparison audit last in the terminal after notification output. Malformed list parsing stays a fatal preflight error.

## `syncerate/datasets.py`

### `missmatchinglists(Lenght, Names, logger)`

Logs either a list-length error or final-dataset-name mismatch, then raises `SyncerateError` with exit code `1`.

The original parameter names and messages are preserved for behavior compatibility.

### `read_dataset_list(path)`

Reads active lines from a source or destination file using `utf-8-sig`, so a UTF-8 byte-order mark written by some editors is removed instead of becoming an invisible first character of the first dataset name. It strips surrounding whitespace (including CR from CRLF files) and ignores:

- blank lines;
- lines beginning with `#`.

Dataset names containing internal spaces remain intact.

### `parse_destination_line(line)`

Splits optional destination-specific arguments from the first exact `: ` separator.

Example:

```text
backup@host:Pool/Data: --recvoptions="o compression=zstd"
```

becomes:

- destination: `backup@host:Pool/Data`;
- extra argv: `--recvoptions=o compression=zstd`.

The SSH `host:dataset` colon is not followed by a space, so it is not confused with the separator. Splitting only once also allows a quoted extra-argument value to contain later `: ` text. `shlex.split()` preserves quoted argument grouping and reports malformed quoting.

### `parse_destination_list(destination_lines)`

Runs `parse_destination_line()` for every destination and returns matching dataset and argument lists. It is retained as a separately testable parser helper.

### `compare_dataset_names(sources, destinations)`

Audits every index through the **maximum** list length, including the last entry and any surplus source/destination line. Case-sensitive comparison checks the final path component only; trailing slashes, missing entries and differing final names are recorded as mismatches with reasons. It does not stop at the first failure or silently truncate to `zip()` length. Returns `DatasetValidationReport` without invoking Syncoid.

### `format_dataset_validation_report(report)`

Creates the single reusable human-readable mismatch-first report: counts, indexed mismatch details with reasons, then all matching pairs. Used in preflight `.log/.err`, failure mail before the final summary, and at the **bottom of terminal output after notification attempts**. The second terminal rendering ensures notification status chatter does not bury the actionable failure list.

### `load_dataset_pairs(app_config, logger)`

Loads, logs, validates, and combines both files.

It verifies:

1. both files contain at least one active dataset;
2. source and destination counts match;
3. neither side ends with `/`, preventing an accidental empty final component;
4. the final dataset component in each positional pair matches.

It compares **all** indices via `compare_dataset_names` and returns `list[DatasetPair]` with preserved destination-only options **only if every pair passes**. For a failed list it attaches the full `DatasetValidationReport` to `SyncerateError(kind="list", exit=1)`, logs the complete report before notification attachments are prepared, and prevents any Syncoid subprocess from starting. A failure on the last line blocks even the first valid pair. Existing `missmatchinglists()` remains as a compatibility export, but the normal preflight now uses the comprehensive report.

## `syncerate/notifications.py`

This module contains all optional email, MQTT, and Home Assistant behavior.

### `NO_MATCHING_SNAPSHOTS_FIX_TEXT` and `no_matching_snapshots_mail_text(replication_summary, heading=...)`

`NO_MATCHING_SNAPSHOTS_FIX_TEXT` is the plain explanation added to failure mail for a "no matching snapshots" refusal: nothing was destroyed, check the target, replace it by hand if allowed, what Syncoid's `--force-delete` would destroy, and that more snapshot retention prevents it. `no_matching_snapshots_mail_text()` returns `""` when the summary has no refused pairs, otherwise a heading, the pairs from `format_no_matching_snapshot_failures()` and that explanation. It is used by the dedicated refusal mail, the missing-dataset (exit `8`) mail, the Syncoid-error mail (the unchanged stop when continuation is disabled) and the generic error mail, so an earlier refused pair is never left out of a later failure mail (0.4.61).

### `BROKEN_PIPE_SUCCESS_SUBJECT`

Retains the compatibility email subject for callers supplying a Broken Pipe warning summary: `Syncerate Succsful - WARNING BROKEN PIPE`. Keeping it in one constant prevents the logged/body wording and mail subject from drifting apart.

### `backup_header_text(app_config)`

Builds the legacy optional backup-title/comment email prefix. It remains public and exported through `Syncerate.py` for compatibility with existing imports/manual `MailTo()` usage. Runtime-aware normal application mail uses the helper below.

### `run_summary_header_text(app_config, runtime_seconds, replication_summary=None, *, dry_run=False, planned_dataset_count=None)`

Builds the email header from the shared `format_final_run_summary()` formatter whenever a runtime is supplied, followed by the normal separator. Real success callers (including compatibility warning-summary callers) pass their completed `ReplicationSummary`, so email gets the same title/blank-line/comment/blank-line/transfer-total/runtime layout already written to terminal and `.log`. Dry-run callers forward `dry_run=True` plus the planned pair count, producing the explicit no-replication summary instead of a transfer total. Failure callers pass the available completed or partial replication summary, including counters retained after a fatal current-pair error. Failures before validation may have no summary; unattempted pairs are never counted as failed transfers. If a legacy/manual caller supplies no runtime, it falls back to `backup_header_text()` rather than dropping the old metadata.

### `summary_header(replication_summary=None)` (nested inside `MailTo`)

Small local formatter that forwards the already captured runtime plus `DryRun`/planned-pair state into `run_summary_header_text()`. Keeping this in one nested helper prevents the many mail variants from accidentally formatting real-run and dry-run summaries differently.

### `inline_failure_logs()` (nested inside `MailTo`)

Reusable failed-mail body builder: reads `.err` and, when present, `.out` (with `errors="replace"`, so an undecodable byte can never prevent the failure mail) and includes their contents after the final run summary/failure reason. The same log files are also sent as attachments by the existing mail branches; the helper consolidates previously duplicated read/format code and adds inline logs to the missing-dataset branch.

### `send_mail(subject, body, recipient, attachment_files=None)`

Runs the local command:

```bash
mail -s <subject> <recipient> --attach <file> ...
```

The email body is passed on standard input. The function returns the command exit code and stderr instead of terminating the application.

### `WasMailSent(mail_exit_code, popen_stderr, logger)`

Logs whether the local mail program accepted the message. It keeps the existing public function name for compatibility.

### `MailTo(app_config, run_context, logger, ..., ReplicationSummaryData=None, DryRun=False, DryRunReportText="", DryRunDatasetCount=None, ErrorMessage="", ValidationReport=None, FailureKind="")`

Builds the current success and failure message variants:

- successful real run;
- successful dry run;
- a Broken Pipe warning summary supplied by a compatibility caller (current execution never reports skipped pairs as success);
- Broken Pipe continuation failure (exit `2` with a summary whose `broken_pipe_failed_datasets` is non-empty): subject `Error running Syncerate.py - Broken Pipe retries exhausted`, a sentence saying whether the list was completed or `BrokenPipeMaxDatasets` stopped it, that `SystemAction` was not run, and every skipped pair; logs are attached or inlined as for other failures;
- "no matching snapshots" continuation failure (`FailureKind="no_matching_snapshots"` from `send_error_mail()`, 0.4.61): subject `Error running Syncerate.py - Target has no matching snapshots`, a sentence that `ContinueOnNoMatchingSnapshots` let the list finish but the run failed with exit `2` and `SystemAction` did not run, every refused pair with Syncoid's sentence and the fix explanation, and any pairs skipped after Broken Pipe. Routed by error kind rather than exit code, because exit `2` is shared with unrelated failures;
- missing ZFS dataset/pool failure (fail-fast or continue-list), which also lists pairs skipped after Broken Pipe and refused "no matching snapshots" pairs when they happened;
- script error;
- Syncoid error;
- MQTT error.

When called from `main()`, `RuntimeSeconds` carries the already captured monotonic run duration. Real successful calls pass `ReplicationSummaryData`; successful dry-run calls instead pass `DryRun=True`, the planned-pair count, and the exact dry-run report. Dry-run success gets a clearly marked subject/body saying that no replication occurred and, when file logging is enabled, attaches the available `.log` only because no Syncoid `.out` is created. Dry-run failures reuse the normal error variants but prefix the subject with `DRY RUN` and use the dry-run summary. The special real missing-data failure passes its `ReplicationSummaryData`, reports exit code `8`, lists every recorded source/destination pair plus its matched ZFS/Syncoid reason, and states whether `ContinueOnMissingDataset` stopped the list after the first failure or allowed later pairs to run. It can include the measured transfer total accumulated before failure handling completed. For compatibility callers supplying a Broken Pipe warning summary, the subject remains exactly `Syncerate Succsful - WARNING BROKEN PIPE`. When logging is enabled normal real-run variants attach available `.log`, `.err`, and `.out`; when logging is disabled they send text only. When an out-of-space error (`12`) reaches the generic error-mail branch, `ErrorMessage` supplies the observed ZFS diagnostic and the mail subject identifies the full destination; the diagnostic appears in the body even without file logging. Other generic error-mail variants include their message when available. It does not call `sys.exit()`.

### `mqtt_error_output(error, max_chars=4000)`

Collects the most useful captured child/Syncoid output for a JSON failure report. It joins available Pexpect/Syncoid error text and keeps only the last 4000 characters by default so an MQTT error payload cannot grow without bound. It never includes configuration credentials directly.

### `build_mqtt_status_payload(app_config, *, success, exit_code, error_message="", stderr_text="", replication_summary=None, dry_run=False, dry_run_dataset_pairs=None, validation_report=None)`

Builds the structured Home Assistant status JSON. The payload contains:

- `status`: `success` or `failure`;
- `success`: real JSON Boolean;
- `title`: `BackupTitle` or `Syncerate`;
- `name`: the same title value kept as a compatibility alias for older automations;
- `job`: `syncerate`;
- `dry_run`: real JSON Boolean identifying planning versus real execution;
- `planned_datasets`: source/destination objects for a successful dry-run report, otherwise normally empty;
- `exit_code`;
- `error`;
- `stderr`;
- `warning`;
- `skipped_datasets`;
- `failed_datasets`.

On a preflight pair validation failure (`1`), `validation_report` adds all indexed `matching_datasets` and `mismatching_datasets`, the source/destination list counts, and includes the mismatches in the backward-compatible `failed_datasets` array. These values are full paths plus explicit reason; no dataset transfer was attempted. These fields are absent for normal jobs to preserve the existing successful-publish schema.

The configured `SyncoidCommand` is deliberately excluded from MQTT JSON so connection endpoints, key paths, and command options are not exposed to MQTT subscribers. For compatibility callers supplying a Broken Pipe warning summary, the payload retains the success status, warning flag, and skipped dataset list. Current execution publishes a failure with code `2` on retry exhaustion. With `ContinueOnBrokenPipe`, each skipped pair is listed in `skipped_datasets` and also in `failed_datasets` with the reason `Broken Pipe retries exhausted; dataset skipped.`, so Home Assistant automations that only read `failed_datasets` still see it. `warning` is computed as `success and has_broken_pipe_warning`, so a failure event never claims to be a successful run with warnings. Missing dataset/pool runs publish `status: failure`, exit code `8`, and structured source/destination/reason objects in `failed_datasets`. Pairs Syncoid refused for lack of a common snapshot (0.4.61) are appended to `failed_datasets` after the missing-data entries, with Syncoid's `Target ... !` sentence as `reason`. `json.dumps()` is used instead of hand-built JSON so quotes, newlines, and non-ASCII text are escaped correctly.

### `send_mqtt_messages(app_config, logger, *, success=True, exit_code=0, error_message="", stderr_text="", replication_summary=None, dry_run=False, dry_run_dataset_pairs=None, validation_report=None)`

Publishes real success signals, safe dry-run reports, and non-retained failure JSON using the shared payload builder.

Important behavior:

1. The function can be reached when either `Use_MQTT` or `MQTT_JSON_Status` is enabled.
2. `paho.mqtt.publish` is imported lazily only when an MQTT publish is actually attempted.
3. On a successful **real** run with `Use_MQTT = Yes`, the configured `mqtt_message` is published to `mqtt_topic` with `retain=True`, preserving historical Syncerate behavior.
4. On that same real legacy path, validated `app_config.use_home_assistant` additionally publishes retained payload `online` to `HomeAssistant_Available`.
5. A successful dry run never emits either retained signal. It publishes exactly one non-retained JSON planning report: `mqtt_json_topic` when structured status is enabled, otherwise `<mqtt_topic>/dry-run` for legacy-only MQTT. This prevents a planning run from looking like a completed backup to retained consumers.
6. `MQTT_JSON_Status = Yes` independently publishes structured real success/failure JSON to `mqtt_json_topic` with `retain=False`; dry-run success uses that same dedicated topic with `dry_run: true`.
7. When `Use_MQTT` is enabled without `MQTT_JSON_Status`, failures use JSON on `<mqtt_topic>/error`. When JSON status is enabled, its dedicated topic takes precedence and no duplicate error is published. A dry-run failure carries `dry_run: true`.
8. `app.successfull_run()` calls this function for success only when `send_mqtt_on_success` is true. The function also accepts `success=False` for the independent failure path.
9. Fatal failure calls produce only JSON status; the old success-only MQTT and HA availability signals are not emitted for a failed run.
10. Publish/dependency failures still raise `SyncerateError` with exit code `10`.

### `send_mqtt_failure_status(error, app_config, logger, replication_summary=None, *, dry_run=False)`

Best-effort fatal-failure publisher used by the top-level exception boundary whenever either `Use_MQTT` or `MQTT_JSON_Status` is enabled. `SendMQTTOnSuccess` is intentionally not consulted here: disabling success MQTT must never hide configured failure reporting. Any attached `error.dataset_validation_report` is forwarded to `send_mqtt_messages` so every matching/nonmatching pair appears in failure JSON, even if the console report is long. The optional retained `ReplicationSummary` is forwarded for all failure paths so existing missing-pair JSON details are preserved, and `dry_run=True` is forwarded when the error occurred during planning so the JSON cannot be mistaken for a failed real replication. It calls `send_mqtt_messages()` with `success=False`, so one non-retained JSON failure event is published on `mqtt_json_topic` when JSON status is enabled, or `<mqtt_topic>/error` for `Use_MQTT` alone. If that MQTT publish also fails, the secondary failure is logged but the original application exit code is preserved. MQTT-originated errors are skipped to prevent recursion.

### `send_error_mail(error, app_config, run_context, logger, runtime_seconds=None, replication_summary=None, *, dry_run=False, dry_run_dataset_count=None)`

Chooses the correct `MailTo()` variant from the error kind and forwards the captured runtime. Kind `no_matching_snapshots` (0.4.61) calls `MailTo(Exit_Code=..., FailureKind="no_matching_snapshots")`. It checks only whether `Mail` itself is enabled; `SendMailOnSuccess` is intentionally ignored so disabling successful-run mail never suppresses configured error mail. Dry-run state/planned count is forwarded so planning failures are explicitly labelled rather than looking like real replication failures. It forwards the retained `ReplicationSummary` for every error category, including Syncoid and MQTT failures, to keep partial run totals in failed mail. Failure reason is placed after the final summary, then `.err`/`.out` are embedded in the message body when logging is available and attached together with `.log`. It also forwards any structured `error.dataset_validation_report` to `MailTo(ValidationReport=...)`; preflight mismatch mail uniquely begins with the complete mismatches-first report, followed by the established final summary, failure reason, inline logs and attached log files. It forwards `error.message` to `MailTo(ErrorMessage=...)` so the exact reason is shown even without file logging. Notification failure is caught and logged so it cannot replace the original application exit code.

## `tests/test_dataset_validation_reporting.py`

### `DatasetValidationReportingTests` and test methods

`test_all_entries_including_final_and_surplus_lines_are_audited()` verifies that the last entry and surplus rows are included and matches are distinguished from mismatches; `test_trailing_slash_and_empty_lists_fail_closed()` confirms malformed names cannot appear as valid pairs; `test_preflight_failure_mail_mqtt_and_terminal_report_all_mismatches()` verifies the full real `main()` failure route with mail, both legacy and JSON MQTT modes, logging enabled/disabled, ordering, preserved log attachments, and the final terminal footer, while asserting no credentials, replication, or system action; `test_last_dataset_mismatch_stops_dry_run_too()` verifies preflight rejects a mismatch at the final line. These checks use mocks instead of live ZFS or notification services.

## `syncerate/system_actions.py`

### `SystemAction(app_config, logger)`

Runs the configured successful-run shell command.

When a success email was actually sent (`Mail` enabled **and** `SendMailOnSuccess = true`), the existing two-minute delay is preserved to allow the mail command time before a shutdown or similar action. Otherwise the command runs immediately; waiting for an email that was never sent served no purpose.

It uses:

```python
subprocess.run(command, shell=True, check=False)
```

The function has one execution path for mail/no-mail cases. It logs execution exceptions and non-zero shell return codes explicitly instead of raising the reserved exit code `11`, preserving the established best-effort post-success behavior. When mail is enabled it still waits exactly 120 seconds before the action.

## `syncerate/syncoid_runner.py`

This module contains all credential resolution, Syncoid command construction, `pexpect` monitoring, retry behavior, and transfer result handling.

### `resolve_password(app_config, logger)`

Handles:

- `PassWord = Ask`: securely prompts with `getpass()`;
- `PassWord = No`: returns `None`;
- any other value: treats it as the configured literal credential.

The credential is never written to logs.

### `safe_text(value)`

Converts optional `pexpect` values into safe strings. `None` becomes an empty string so error construction does not fail while handling another failure.

### `fail_out_of_space(child, logger, diagnostic)`

Called immediately after a complete, non-warning ZFS ENOSPC line is matched, including a last line without a newline when EOF arrives. Logs a bounded tail of preceding Syncoid/ZFS/mbuffer output, captures the exact failing line, and checks whether Pexpect's child PID is verifiably its **own session and process-group leader**. Only in that verified case does it signal that dedicated group with TERM and KILL to stop Syncoid's inherited pipeline children; otherwise it terminates only the known child. Flushes/closes the `.out` logfile and raises `SyncerateError(kind="known_child", exit_code=12)` so `app.main()` runs existing failure mail/MQTT handling. Never alters datasets, triggers a retry, or allows successful-run actions.

### `send_secret(child, password, output_handle, logging_enabled, *, wait_for_noecho=True)`

Central secret-sending helper. It detaches the Pexpect logfile, optionally waits up to three seconds for terminal echo to turn off, sends the secret, and always restores the logfile in `finally`. If the direct-child path expects no-echo and it never activates, the helper refuses to send the secret and raises code `5`.

Direct `ssh-add` uses the default no-echo safety check. Nested Syncoid password/passphrase prompts reuse the same logfile-safe helper with `wait_for_noecho=False`, preserving the established 0.4.21 direct-send behavior while removing duplicated detach/restore code.

### `extract_ssh_key_path(command_template)`

Parses `SyncoidCommand` with `shlex.split()` and returns the last `--sshkey FILE` or `--sshkey=FILE` value, matching Syncoid's single scalar key option. Private-agent mode deliberately reuses the existing Syncoid key setting instead of introducing a second identity path that could drift out of sync. A malformed `--sshkey` fails before replication starts.

### `start_private_ssh_agent(app_config, logger)`

Creates one isolated agent for the whole Syncerate run. It:

1. requires an existing regular file selected by `--sshkey`;
2. requires `ssh-agent` and `ssh-add`;
3. creates a random `syncerate-ssh-agent-*` temporary directory and forces mode `0700`;
4. discards any inherited `SSH_AUTH_SOCK`, `SSH_AGENT_PID`, and `SSH_ASKPASS`;
5. forces `SSH_ASKPASS_REQUIRE=never`;
6. starts `ssh-agent -D` in the foreground with a fixed private socket and configured identity lifetime;
7. waits up to five seconds for the Unix socket and validates that it is actually a socket;
8. forces the socket mode to `0600`;
9. returns `SSHAgentSession` with the environment that only points at this agent.

Running the agent in the foreground gives Syncerate a real child PID it can terminate directly instead of parsing/evaluating shell output. The bounded OpenSSH identity lifetime limits how long an orphaned agent can still authenticate if the parent is terminated without running Python cleanup.

### `add_identity_to_private_agent(session, password, logger)`

Runs `ssh-add -q -t <lifetime> <identity>` under Pexpect **directly**, which is the path verified to accept the encrypted-key passphrase on newer OpenSSH. It matches the complete `Enter passphrase for ...:` prompt, reuses `send_secret()` for no-echo input, never attaches the Syncerate output logfile, and fails instead of repeatedly sending the same rejected secret. Unencrypted keys can load with `PassWord = No`; encrypted keys require a resolved passphrase.

### `private_agent_has_identity(session)`

Checks that the private agent process is alive and runs `ssh-add -l` against only its socket. Return code `0` means an identity is present, `1` means the bounded lifetime expired or the agent is empty, and other statuses are treated as an agent failure. This check avoids blindly assuming a long Syncerate job still has a usable key.

### `ensure_private_agent_identity(session, password, logger)`

Runs before each dataset when agent mode is enabled. If the isolated agent became empty because the configured lifetime expired, it reloads the same identity using direct Pexpect/`ssh-add`. An already-authenticated Syncoid SSH control connection does not need the key to remain loaded, so refresh is only needed before starting the next dataset.


### `stop_private_ssh_agent(session, logger)`

Best-effort cleanup first asks the private agent to remove all identities with `ssh-add -D`, then terminates the foreground agent, escalates to kill only if it fails to stop within three seconds, and removes the random socket directory. Cleanup errors are logged instead of hiding the original replication/application error.

### `private_ssh_agent(app_config, password, logger)`

A context manager around the complete replication list. When `UseSSHAgent` is disabled it simply yields `None`, preserving legacy behavior. When enabled it starts the isolated agent, loads the key, yields the session to `run_replications()`, and always calls cleanup in `finally` for normal completion and Python exceptions.

### `close_child_logfile(child, logger=None)`

Flushes and closes the per-child `.out` handle without closing the child itself. It clears `child.logfile` to prevent duplicate closes.

### `die(...)`

Converts the former internal termination paths into `SyncerateError`.

For a known child-output error it:

1. captures `child.before`, `child.after`, and `child.buffer`;
2. force-terminates the child;
3. closes the output logfile;
4. raises a categorized error.

For a completed Syncoid child with a nonzero status, it captures the last output and raises a `syncoid` error. It never calls `sys.exit()`.

### `log_command_debug(command_list, logger)`

Logs three representations of the command:

- shell-style with `shlex.join()`;
- raw Python argv list;
- each indexed argument.

This is important for proving that dataset names containing spaces remain one process argument.

### `build_syncoid_command(command_template, source_dataset, destination_dataset, extra_args=None)`

Builds an argv list safely:

1. parses the command template with `shlex.split()`;
2. replaces `SourceDataSet` and `DestDataSet` inside already-separated arguments;
3. appends destination-specific arguments.

Replacing placeholders after splitting preserves spaces inside dataset names.

### `format_dry_run_report(app_config, dataset_pairs)`

Builds the application-level dry-run planning report without executing anything. It reuses `build_syncoid_command()` for every validated `DatasetPair`, so the command displayed to the user is generated by the exact same argv construction code as a real run. The report states that no replication occurred, records the planned-pair count, shows whether successful email/MQTT and failure email/MQTT are configured, and lists each `source -> destination` plus the shell-style planned command. This is intentionally pure formatting/planning: it does not resolve passwords, start an agent, spawn Syncoid, query ZFS, or execute post-run actions. It also shows a `Broken Pipe policy` line from `broken_pipe_policy_text()`, lists any `shared_source_warnings()` and `broken_pipe_policy_warnings()` as `WARNING` lines, and reports `Syncoid executable` using `find_syncoid_executable()`: the resolved path, or `NOT FOUND - a real run would fail` plus the `missing_syncoid_message()` explanation. This is informational only and never fails the dry run, so configurations stay testable on machines without Syncoid.

### `_syncoid_identifier(command)`

Returns the last `--identifier` value (`--identifier=NAME` or `--identifier NAME`) in a built Syncoid argv, or `None`.

### `shared_source_warnings(app_config, dataset_pairs)`

Groups the validated pairs by source and builds each pair's real argv with `build_syncoid_command()` (template plus per-destination arguments). For a source used by two or more pairs that create Syncoid sync snapshots (no `--no-sync-snap`), it returns a warning unless every such pair has a distinct `--identifier`. Reason, confirmed on real ZFS by the sandbox: Syncoid names sync snapshots `syncoid_<host>_<time to the second>` and prunes older ones, so without identifiers the second pair can fail with `dataset already exists` and each run deletes the other destination's incremental base. It only warns: rejecting such lists would break existing configurations.

### `broken_pipe_policy_text(app_config)`

Returns one human-readable line describing the effective ordinary Broken Pipe policy: disabled; retry N times then stop the run; or retry N times then skip and continue, with or without a skipped-pair limit. It is used only for the dry-run report and has no runtime effect.

### `broken_pipe_policy_warnings(app_config)`

Returns warnings for Broken Pipe options that are set but have no effect: `ContinueOnBrokenPipe = true` without `RetryBrokenPipe = true`, and a non-zero `BrokenPipeMaxDatasets` without both `RetryBrokenPipe` and `ContinueOnBrokenPipe`. `main()` logs them at WARNING level at startup and the dry-run report shows them. They are warnings, not configuration errors, so existing files keep running unchanged.

### `_skip_broken_pipe_pair(app_config, dataset_pair, summary, logger)`

Called by `run_replications()` when a pair has exhausted its Broken Pipe retries and `ContinueOnBrokenPipe` is enabled. It appends the pair to `summary.broken_pipe_failed_datasets` and logs `Broken Pipe retries exhausted for ...` at ERROR level, which reaches the terminal, `.log` and `.err`. It then returns `True` with a `Skipping this dataset pair and continuing ...` line, or `False` with a `stopping the run` line once the number of skipped pairs has reached a non-zero `BrokenPipeMaxDatasets`.

### `find_syncoid_executable(command, environment=None)`

Returns the executable that would run for `command[0]`: an absolute or relative path is accepted only if it is an executable regular file; a bare name is resolved with `shutil.which()` against the PATH the child will receive (`environment`, else the current process). Returns `None` when nothing is found. Added because the 0.4.57 sandbox run showed that cron's `PATH=/usr/bin:/bin` does not contain the packaged `/usr/sbin/syncoid`.

### `missing_syncoid_message(program, environment=None)`

Builds the user-facing explanation for an unavailable Syncoid: the program name, the PATH that was searched, the reason (scheduled jobs often have a shorter PATH) and the fix (an absolute path such as `/usr/sbin/syncoid` in `SyncoidCommand`). Shared by `ssh_command()` and the dry-run report so both say the same thing.

### `effective_user_name()`

Returns the username belonging to the effective UID. It falls back to `UID <number>` when no passwd entry is available.

This confirms that local commands run as the user executing Syncerate. Remote commands remain under the SSH user written in the endpoint.

### `pv_amount_to_bytes(amount_text, unit_text)`

Converts one parsed `pv` progress amount to integer bytes. It accepts both period and comma decimal separators, binary `B/KiB/MiB/GiB/TiB/PiB/EiB` units, and decimal `KB/MB/GB/TB/PB/EB` units. The estimate parser reuses this conversion after normalizing Syncoid's legacy KB/MB/GB labels to KiB/MiB/GiB, matching its 1024-based `readablebytes` formatter. Estimates never replace measured run totals.

### `TransferByteCounter`

Stateful stream-aware parser used by one monitored Syncoid attempt. It watches Syncoid transfer-start lines and normal `pv -b` progress output, keeps only the maximum byte value seen for the current send stream, commits that value when the next stream starts, and sums streams without double-counting carriage-return progress refreshes.

#### `__init__(measurement_possible=True, progress_callback=None)`

Initializes the total/current-stream byte state and records whether progress measurement is expected at all. Keeping this state per Syncoid attempt avoids mutable process-global accounting; setting `measurement_possible=False` for `--quiet` prevents Syncerate from presenting an invented transfer size.

#### `_notify_progress()`

Builds an independent snapshot of current stream heading, estimate, observed
bytes, approximate percentage and reported bytes/second. Unobserved values
remain null. Calculates percentage only with a positive estimate, allows values
above 100%, and never sets completion. Traps callback exceptions, warns once
and disables that callback for this attempt without affecting byte accounting.

#### `write(text)` and `flush()`

Pexpect `logfile_read` adapter: `write` forwards freshly read output to `feed`
immediately, even while `expect()` waits for a prompt/error/EOF. `flush` is a
no-op because a read boundary may split any field; only CR/LF and finalization
end a parser line. This observer does not consume Pexpect matcher input or
see the passwords sent with `sendline`. The raw `.out` logfile remains separate.

#### `_finish_current_transfer()`

Commits only the maximum byte counter observed for the active stream and resets its temporary state. If a stream started but never exposed a byte counter, it marks the attempt incomplete; this prevents carriage-return refreshes from being double-counted and prevents missing measurements from being guessed.

#### `_start_transfer()`

Finishes the previous stream and starts a fresh stream-accounting window. This is required because one Syncoid invocation can perform several send streams and each stream's `pv` counter restarts from zero.

#### `_process_line(line)`

Recognizes Syncoid transfer-start lines anchored at the line start (ignoring warning/debug examples) and extracts `(~ amount unit)` estimates using `_TRANSFER_ESTIMATE_RE`. Resets live readings on each stream, including resumed/recursive sends. Parses byte counters through `_PV_PROGRESS_RE` and the last reported byte rate through `_PV_RATE_RE`, updating only the maximum byte value for the active stream and notifying the local cache. It also tolerates a parseable `pv` line without a recognized heading so compatible Syncoid/custom output is still measured instead of discarded.

#### `feed(text)`

Consumes arbitrary Pexpect output chunks, joins them with any buffered partial line, and treats both carriage return and newline as progress boundaries. This is necessary because `pv` commonly refreshes one terminal line with `\r` rather than emitting only newline-terminated records.

#### `finish()`

Processes any final partial buffered line, commits the last stream, and returns `(total_bytes, measurement_complete)`. Centralizing finalization ensures EOF and other monitored exit paths use the same complete accounting result.

The counter measures bytes actually sent through Syncoid's stream pipeline. Repeated progress updates are not double-counted, while a Broken Pipe retry is a new attempt and therefore its actually retransmitted bytes are intentionally included in the run total.

### `build_attempt_result(child, modified_command, transfer_counter, *, repeated_pattern, ignored_missing_destroy_snapshot, broken_pipe_detected=False, missing_dataset_or_pool_detected=False, missing_dataset_or_pool_messages=(), missing_dataset_cleanup_forced=False)`

Finalizes the attempt's `TransferByteCounter` and constructs one `SyncoidAttemptResult` with process/error flags, recognized missing-data evidence, forced-cleanup state, and measured byte fields. Centralizing this return path ensures EOF, Broken Pipe, missing-data timeout, and repetition-stop exits cannot forget to finalize accounting.

### `log_failure_output_lines(logger, text, *, heading, max_lines=40)`

Splits raw Pexpect child text on CR/LF boundaries, drops blank records, keeps only a bounded tail, and logs those lines at ERROR level. This deliberately duplicates useful Syncoid/ZFS/mbuffer failure context into `.err` while the complete raw stream remains in `.out`; the bound prevents a long progress stream from making `.err` unreasonably large.

### `read_warning_line(child, prefix)`

Consumes the remainder of a matched warning up to CR, LF, or EOF and returns the complete text, including the prefix already matched by `ssh_command()`. This prevents words inside a warning from reaching password, connection, missing-dataset, or Broken Pipe handlers when output is delivered in several chunks. Pexpect continues writing raw output to the configured `.out` logfile. A final unterminated warning is processed at EOF.

Output measurements are fed exactly once through `child.logfile_read`, rather
than replaying `before`/`after` after pattern matches. Initial callback clears
previous-attempt progress, including retry measurements. Error patterns, warning
consumption, timeouts and cleanup policy are unchanged.

### `ssh_command(syncoid_command, password, run_context, logger, retry_broken_pipe=False, process_env=None, continue_without_resume=True, transfer_callback=None)`

Starts Syncoid under Pexpect using an argv list and optional private-agent environment. If Pexpect cannot start the program (`pexpect.ExceptionPexpect`, e.g. `syncoid` not on PATH), the error is logged and raised as `SyncerateError(kind="script", exit 2)` with `missing_syncoid_message()`; previously it escaped as an unhandled traceback ("Unhandled script error"). The child is decoded as UTF-8 with `codec_errors="replace"`: SSH banners, remote shells and ZFS can emit bytes that are not UTF-8, and with strict decoding a single such byte raised `UnicodeDecodeError` and aborted the whole run with exit 2. The same applies to the `ssh-add` child.

`PATTERN_PROGRESS_REFRESH` (`\r(?=[^\r\n])`, the last pattern) consumes output up to a lone carriage return that is followed by more output, i.e. pv/mbuffer progress redraws. Pexpect keeps all unmatched output in its buffer and re-scans the whole buffer on every read; without this pattern, hours of pv refreshes made each read slower (about 0.35 s per read after 12 hours) and CPU use grew with transfer duration. Because it is listed last, any other pattern starting at or before the same position wins a tie, and no other pattern can span a lone CR. `\r\n` line endings are never consumed, including when the `\n` arrives in a later read. The raw `.out` logfile and the `TransferByteCounter` (`logfile_read`) still receive all output unchanged. A side effect is that `child.before` (used for bounded error context) no longer contains megabytes of progress redraws. The monitor processes warnings as complete lines before considering error/prompt matches on the same line. Labels `WARN` and `WARNING` are matched case-insensitively at a line boundary, with optional indentation. A following delimiter is required so an ordinary word such as `WARNINGS` is not mistaken for a warning.

Warning behavior:

1. Read the whole line through `read_warning_line()` before classifying its contents.
2. If the warning body begins `ZFS resume feature not available`, log it. Continue when `continue_without_resume` is true; otherwise terminate the child through `die()` with code 4. The normal application error boundary then handles error notifications.
3. Recognize only the exact disappeared-dataset skip warning as missing-data evidence, record its full text, and wait for the real child status. Ignore other ordinary warning lines, including generic skips, cleanup, and known-host warnings.
4. Retain silent bookkeeping for Syncoid's stale receive-state reset announcement. This preserves the existing handling of a subsequent non-warning Broken Pipe during recovery; the warning itself never fails the run.
5. Exclude warning text from transfer accounting while preserving the preceding line boundary, so words resembling transfer headings cannot change the byte total. Raw `.out` capture remains intact.

Non-warning behavior remains:

- SSH host-key confirmation is answered with `yes`.
- Real password/passphrase prompts use `send_secret()`; no configured password yields code 5.
- Permission denied, connection timeout, and connection refusal use codes 5, 6, and 7.
- The known missing destroy-snapshot message is remembered without masking a later non-zero exit.
- Missing stale-resume source output marks recovery active. Fresh `INFO: Sending incremental/full` output clears it.
- A non-warning Broken Pipe follows recovery and optional retry handling. When missing-data evidence is already recorded, wait for the actual child status instead of treating its secondary Broken Pipe as a separate retry condition.
- Complete non-warning ZFS receive/create/write ENOSPC errors matching `_ZFS_OUT_OF_SPACE_TEXT` are immediately fatal through `fail_out_of_space()`; the line must match in full (or complete at EOF). Resume recovery, ordinary Broken Pipe retry, and missing-dataset continuation never override the failure. Warnings/debug echoes do not match.
- Complete non-warning missing dataset/pool and destination-parent/receive errors matching `_ZFS_MISSING_DATASET_OR_POOL_TEXT` record deferred failure evidence. The optional line prefix accepts `CRITICAL ERROR:` (with an optional `getzfsvalue ...:` context) and the plain `ERROR:` that Syncoid 2.2.0 prints for a missing source dataset; the remainder must still be a definitive missing-dataset/pool diagnostic, so unrelated `ERROR:` lines and missing snapshots never match. Before 0.4.57 the plain prefix was not accepted, so on Syncoid 2.2.0 a missing source ended as an unknown Syncoid crash (exit 2) and `ContinueOnMissingDataset` was ignored. The monitor immediately copies bounded preceding raw child context plus the exact matched line into ERROR logging, starts one fixed 5-second cleanup deadline, and does not extend that deadline if more missing-data lines arrive. EOF copies any trailing failure output (for example a receive failure) into `.err`. Generic no-datasets messages and missing snapshots/bookmarks do not qualify.
- During that fixed cleanup window, ordinary authentication/connection/fatal pattern handling remains active. A secondary Broken Pipe remains part of the already-recognized missing-data failure. If Syncoid reaches EOF, its real exit status is preserved. If it does not exit before the deadline, Pexpect's timeout path force-terminates only that already-failed attempt and returns explicit `missing_dataset_cleanup_forced` state so the outer list cannot hang forever.
- Syncoid's "no matching snapshots" refusal (`PATTERN_NO_MATCHING_SNAPSHOTS`, 0.4.61): a complete line matching `_SYNCOID_NO_MATCHING_SNAPSHOTS_TEXT` (Syncoid 2.2.0's single `CRITICAL ERROR: Target ...!` line, or 2.3.0's tab-indented `Target ...!` line after a separate `CRITICAL ERROR:` line) is recorded with `no_matching_snapshots_message()` and logged at ERROR level. The child is not interrupted: Syncoid exits on its own with status `2`, after first finishing any remaining recursive children. A final line without a line ending is also recognized at EOF. The pattern is listed just before the progress-refresh pattern, which must stay last.
- EOF returns the actual child and attempt summary; `run_replications()` checks its exit status or signal.

Only automatically answered interactive host-key/password/passphrase patterns are limited to five matches. Warnings and normal transfer progress have no repetition limit. Error-looking text within an ordinary warning is ignored, but a following separate non-warning error is handled normally.

### `run_replications(app_config, run_context, dataset_pairs, password, logger, ssh_agent_session=None, *, summary=None)`

Runs all validated pairs sequentially.

For each pair it:

1. builds the command exactly from `SyncoidCommand`, the dataset pair, and per-destination arguments;
2. when private-agent mode is active, verifies/reloads the one agent identity but **does not modify the Syncoid argv**;
3. logs extra arguments and argv details;
4. passes `app_config.continue_without_resume` to `ssh_command()` for every attempt, with Pexpect controlling Syncoid in both agent and non-agent modes; agent mode only adds the isolated `SSH_AUTH_SOCK` environment and still passes `PassWord` to the original nested-prompt handler;
5. leaves stale interrupted-receive recovery inside the same Syncoid process instead of constructing a second resume-bypass command;
6. when enabled, gives each dataset its own `app_config.broken_pipe_retry_count` allowance and waits `app_config.broken_pipe_retry_wait_seconds` before every ordinary Broken Pipe retry;
7. never retries or continues after fatal ZFS ENOSPC: `ssh_command()` raises code `12` before it can return an attempt summary, and the application failure handler notifies according to enabled channels;
8. when ordinary Broken Pipe retries are exhausted: with `ContinueOnBrokenPipe = false` (default) raises a script error with code `2`, stopping the whole list (zero retries fails on the first ordinary Broken Pipe). With `true` it calls `_skip_broken_pipe_pair()`, reports the pair as `failed` to the live-progress callback, and either moves to the next pair or, once `BrokenPipeMaxDatasets` skipped pairs are reached, raises a `broken_pipe` `SyncerateError` (code `2`) whose `child_before` lists the skipped pairs. A pair that succeeds on a retry is never recorded, so it does not count toward the limit;
8. closes the child;
9. when `ssh_command()` force-stopped a process that failed to exit within the fixed missing-data cleanup window, treats the deliberate termination as an already-confirmed missing-data attempt rather than converting its signal into an unrelated fatal error;
10. otherwise, only when recognized runtime missing-data evidence was observed, accepts Syncoid exit `0`, `1`, or `2` for the missing-data policy path; exit codes alone never qualify;
11. records the pair as `MissingDatasetFailure`; if `app_config.continue_on_missing_dataset` is false (the default), returns the summary immediately so the application reports exit `8`, while true skips only that failed pair and continues to the next configured pair;
12. converts other signal termination to `128 + signal`;
13. preserves any other real Syncoid exit code immediately, including an exit outside `0`/`1`/`2` after earlier missing-data text, so a later unrelated failure is not masked;
11a. when the same attempt also carried a "no matching snapshots" refusal, records it as `NoMatchingSnapshotsFailure` too, so the pair is reported under both reasons, while `ContinueOnMissingDataset` alone decides whether to continue (the 0.4.60 behaviour);
11b. otherwise, when the attempt carried the refusal **and** Syncoid exited `2` (`_SYNCOID_NO_MATCHING_SNAPSHOTS_EXIT_CODE`), records a `NoMatchingSnapshotsFailure` and logs Syncoid's sentence and that nothing was destroyed. With `ContinueOnNoMatchingSnapshots = true` it reports the pair as `failed` to the live-progress callback and moves to the next pair. With `false` (default) it logs that the run stops and falls through to the unchanged non-zero-exit handling below (`die()`, exit `2`, kind `syncoid`). The sentence with any other exit status is not classified;
14. treats the missing-destroy-snapshot message as nonfatal only if Syncoid ultimately exits `0`; any other exit remains authoritative;
15. adds each attempt's actual measured bytes to the run-level `ReplicationSummary` and ANDs its completeness flag into the run-level measurement status.

Skipped Broken Pipe pairs remain attempted but not completed, so they appear in `failed_datasets`. The function returns normally after the list completes, and `main()` turns a non-empty skip list into the final failure.

It accepts an optional caller-owned `summary` object: on each pair it increments `attempted_datasets` once before starting that pair, and after a verified exit-zero result increments `completed_datasets` once. It sets `total_datasets` from the validated input list. The caller retains counters if an in-progress attempt throws a fatal exception. The function returns `ReplicationSummary`, including any accumulated missing-data failures, instead of raising code `8` itself. With `ContinueOnMissingDataset = False`, it returns immediately after the first recorded missing-data pair so `app.main()` can report the normal code-`8` failure. With the option enabled, it continues later pairs and returns all recorded missing-data failures after the list completes. `broken_pipe_retries_used` is initialized inside the dataset loop, so every dataset pair receives the full configured retry count independently. Bytes transferred by failed Broken Pipe attempts remain part of the total because those bytes really crossed the send pipeline before the retry; the replacement attempt contributes its own bytes separately. No transfer is started in parallel, preserving sequential behavior.

## `syncerate/app.py`

### `log_syncerate_error(error, logger)`

Writes the appropriate final diagnostics for:

- known matched child errors;
- deferred missing ZFS dataset/pool failures, including every recorded pair/reason and the final script exit code;
- `no_matching_snapshots` failures (0.4.61): pairs Syncoid refused because the target has no snapshot in common with the source, the reason, every refused pair with Syncoid's sentence and the exit code;
- `broken_pipe` failures (0.4.59): pairs skipped after exhausting Broken Pipe retries, the reason, every skipped pair and the exit code;
- unknown Syncoid nonzero exits;
- MQTT failures;
- general script failures.

List validation already writes its detailed message in `datasets.py`, so it is not duplicated here.

### `successfull_run(app_config, run_context, logger, replication_summary=None, runtime_seconds=None, *, dry_run=False, dry_run_report="", dry_run_dataset_pairs=None, before_system_action=None)`

Runs the common successful-completion stage for both real replication and application-level dry run. For compatibility, real callers can also supply a Broken Pipe warning summary; current `main()` stops on retry exhaustion before reaching that compatibility case:

1. for real runs only, append successful-run text to `.out`; dry run has no Syncoid output file requirement;
2. when `send_mqtt_on_success` is true, publish normal retained/JSON real success signals or the safe non-retained dry-run JSON report; when false, skip every success MQTT publish without changing the configured failure path;
3. write the real transfer/total-completed-failed dataset/runtime summary or dry-run mode/planned-count/zero-completed/zero-failed/runtime summary to terminal/`.log`;
4. when both `Mail` and `send_mail_on_success` are enabled, attempt best-effort real-success mail or the clearly marked dry-run report mail; when false, skip only that success email;
5. call the optional `before_system_action()` hook; an exception from it is logged and never blocks the action;
6. execute the configured best-effort system action only for a real run. Dry run always logs/skips it.

Writing the summary before mail guarantees the email's `.log` attachment/copy already contains the stable final summary. `runtime_seconds=None` remains supported for compatibility with direct internal/manual calls. MQTT failure during an attempted success publish remains fatal with code `10`. Success-mail exceptions are logged instead of masking completed replication; a real run still proceeds to its system action. `SendMailOnSuccess` and `SendMQTTOnSuccess` gate success only; the top-level failure helpers intentionally do not consult them.

### `main(argv=None)`

Owns all startup and the final exception boundary. An outer `finally` releases only the successfully obtained owner lock and runs after **all** success/failure notifications and post-run actions. Failed lock attempts never receive a lock object and cannot release the first process's lock. On a denied run, the failure email still puts the final summary before the lock error/rejection `.err` text and uses separate uniquely named log attachments; the original run's log files are never opened for truncation.

Execution order:

1. capture a monotonic start time immediately before argument parsing;
2. parse arguments (`--help`/`--version` still exit through argparse without a runtime summary);
3. remember whether `--dry-run` was requested as a one-way override;
4. load and strictly validate `AppConfig`, including the `DryRun` settings-file Boolean, then activate dry-run when either the config setting or CLI override is true;
5. acquire the exclusive, non-blocking canonical `.toml.lock` through `BackupLock.acquire()` **before creating log files**; conflicts return code 13 and lock-setup errors 14 through the normal failure notification boundary;
6. create `RunContext` and configure the logger only after acquisition succeeds; a rejected launch builds an isolated, unique-suffix RunContext for its separate rejection error mail and logs;
7. log safe startup settings;
8. load and validate `DatasetPair` objects, then log each `shared_source_warnings()` and `broken_pipe_policy_warnings()` entry at WARNING level (non-fatal);
9. **dry-run branch:** build/log `format_dry_run_report()`, capture runtime, call `successfull_run(..., dry_run=True, ...)`, and return without credentials, agent, Syncoid, ZFS transfer, or system action;
10. **real-run branch:** resolve the optional password/passphrase;
11. enter `private_ssh_agent()` (a no-op when disabled);
12. pass a caller-retained `ReplicationSummary` into replication so all per-pair outcomes survive even when a child raises before return;
13. leave the agent context so identities/socket/process are cleaned before notifications;
14. if `ReplicationSummary.has_missing_dataset_failure` is true, build one code-`8` `dataset_missing` error containing all recorded pairs/reasons instead of entering the success stage; depending on `ContinueOnMissingDataset`, the summary may represent the first failed pair only or failures accumulated while later pairs continued. Pairs also skipped after Broken Pipe are appended to its message and details, so they are never hidden;
Refused "no matching snapshots" pairs are appended to that error's message and details as well (0.4.61);
14a. otherwise, if Syncoid refused pairs for lack of a common snapshot (`ContinueOnNoMatchingSnapshots = true` let the list finish), raise a code-`2` `no_matching_snapshots` error that lists them (and any Broken Pipe skips). Success notifications and `SystemAction` do not run; failure mail/MQTT/live status report it. Its final summary keeps the measured transfer total unless a Broken Pipe skip in the same run may have cut a stream short (0.4.61);
14b. otherwise, if pairs were skipped after Broken Pipe (`ContinueOnBrokenPipe`), raise a code-`2` `broken_pipe` error that lists them. The run is a failure, so success notifications and `SystemAction` do not run, and failure mail/MQTT/live status report it;
15. otherwise capture the monotonic elapsed runtime and pass it into real successful completion handling, with a nested `publish_live_success()` hook as `before_system_action`; it calls `live_monitor.finish("success", ...)` and `live_monitor.stop()` when live MQTT is enabled. A `SystemAction` such as `shutdown -P now` can end the process; previously the live result was only published after the action returned, so it was never sent and Home Assistant saw the running heartbeat disappear (triggering the "heartbeat lost" alert) instead of a success. `finish()`/`stop()` are idempotent, so the existing post-run calls remain safe;
16. return `0` only when no fatal/completed-list failure exists.

For any failure after dataset validation, the exception boundary passes the retained `ReplicationSummary` into final-summary logging, MQTT JSON failure reporting, and the dedicated failure email. If an in-progress failed attempt aborted before returning its transfer counter, the reported byte count is marked unavailable rather than overstated. Those reports remain failures whether continuation was disabled or enabled. For any failure while dry-run mode is active, it passes `dry_run=True` through final summary, MQTT failure reporting, and error mail, so the event remains distinguishable from real replication while still ignoring the success-notification switches. Expected file/config/parser errors during `load_app_config()` are first converted into a clear script/configuration `SyncerateError` with code `2`. Known and unexpected errors log diagnostics, capture/log the monotonic runtime before failure notifications, best-effort publish JSON failure status where applicable, and pass the same runtime into error mail. This ordering deliberately excludes the time needed to send the email itself and any later real-run `SystemAction`; that is the only way email can contain the same stable runtime already present in the `.log`.

## Configuration and command data flow

```text
--conf path
    -> cli.parse_arguments()
    -> config.load_app_config()
    -> models.AppConfig

AppConfig
    -> logging_setup.create_run_context()
    -> models.RunContext

AppConfig dataset paths
    -> datasets.load_dataset_pairs()
    -> list[DatasetPair]

AppConfig + password
    -> syncoid_runner.private_ssh_agent()
    -> optional SSHAgentSession

AppConfig + RunContext + DatasetPair + password + optional SSHAgentSession
    -> syncoid_runner.run_replications()
    -> SyncoidAttemptResult per attempt
    -> ReplicationSummary for the full list

Successful completion
    -> notifications
    -> system_actions
```

This explicit flow is why modules do not need shared mutable runtime globals.
## Standalone PyInstaller packaging

### `Syncerate.spec`

- Defines the checked-in PyInstaller build recipe instead of relying on generated command-line state.
- `collect_submodules("pexpect")`: explicitly includes the Pexpect package family used by Syncoid/SSH interaction.
- `collect_submodules("paho.mqtt")`: explicitly includes all MQTT submodules even though Paho is imported dynamically inside notification code only when MQTT is enabled. This prevents a standalone build from working without MQTT but failing later when MQTT is turned on.
- `Analysis(...)`: starts dependency analysis at the compatibility entry point `Syncerate.py` and adds the explicit third-party hidden imports.
- `PYZ(...)`: creates the compressed Python module archive used by the executable.
- `EXE(...)`: creates one console executable named `Syncerate`; one-file mode is achieved by passing analyzed binaries/data directly into `EXE` without a `COLLECT` stage. UPX is deliberately disabled for predictable builds.

### `build-pyinstaller.sh`

- Uses `set -euo pipefail` so missing variables and failed build/check commands stop the build instead of leaving a misleading partial release.
- Resolves the project root from the script location and builds from that directory so the command works regardless of the caller's current working directory.
- Imports `PyInstaller`, `pexpect`, and `paho.mqtt` before building and reports a clear dependency error before deleting/creating release output if a required build module is unavailable.
- Removes previous generated `.build/` and final `dist/`, then recreates `.build/pyinstaller-work`, `.build/pyinstaller-dist`, and a clean final `dist/`.
- Invokes PyInstaller with explicit `--workpath` and `--distpath` under `.build/`, so all generated work/staging material stays outside the delivery directory.
- Requires the staged `Syncerate` artifact to be a regular non-symlink executable, then installs only that verified executable into the deliberately clean final `dist/`.
- Creates `dist/README.md` with the standalone-delivery explanation, expected `dist/Syncerate` path, `./build-pyinstaller.sh` command, and source-vs-generated-binary warning.
- Counts final top-level `dist/` entries and fails unless there are exactly two: `dist/Syncerate` and `dist/README.md`; it rejects any unexpected third entry and rechecks both expected files.
- Uses an exit trap to remove the generated `.build/` directory on success or failure.
- Runs the final executable with `--version` (always quoted as `"$EXECUTABLE"`: the project folder may contain spaces, and an unquoted path was split into words before 0.4.58), derives the expected program name from `basename dist/Syncerate`, and checks for exactly `Syncerate 0.4.58`, then runs `--help`; a broken/incomplete frozen application therefore fails the build script without falsely expecting the source filename `Syncerate.py`.

### `requirements-build.txt`

- Pins `PyInstaller`, `pyinstaller-hooks-contrib`, `pexpect`, and `paho-mqtt` for the documented standalone build environment. Transitive dependencies are resolved by pip.
- These packages are build inputs; a user running `dist/Syncerate` does not install them separately.

## Regression test suite

The packaged `tests/` directory uses only Python `unittest` plus Syncerate's existing runtime dependency `pexpect`; it does not require pytest. Real tiny child processes are used where Pexpect behavior matters.

### `tests/helpers.py`

- `make_logger(name)`: isolated non-propagating logger for tests.
- `make_config(**overrides)`: constructs a valid in-memory `AppConfig` while allowing one field to be varied.
- `no_logging_context()`: creates a `RunContext` with file logging disabled.
- `write_executable(path, body)`: writes an executable temporary Python program used as a fake Syncoid child.

### `tests/test_cli_contract.py` — `CLIContractTests`

- `run_source_cli(*args)`: executes the actual source program from a clean temporary working directory and ensures parsing-only actions produce no side-effect files.
- `test_version_works_without_configuration_or_side_effects()`: launches the source entry point with `--version`, asserts the current metadata and exit status, and checks no configuration or output files are created in the temporary working directory.
- `test_help_works_without_configuration_or_side_effects()`: launches the source entry point with `--help`, asserts all supported flags and behavior descriptions appear, and verifies a zero exit code with no runtime output files.
- `test_missing_config_and_unknown_options_are_rejected()`: checks argparse's error status when the required `--conf` is omitted or an unknown switch is provided; these paths never reach the runtime.
- `test_short_and_long_config_and_one_way_dry_run_parsing()`: checks `-c` and `--conf` resolve to the same path and `--dry-run` is a positive override only, without loading a configuration.

### `tests/test_config.py`

- `ConfigTests`: groups TOML loader/schema validation tests.
- `load_text()`: writes temporary TOML text and returns the validated `AppConfig`.
- `test_shipped_example_config_loads()`: verifies the shipped TOML example parses and validates.
- `test_shipped_example_contains_every_supported_config_option()`: compares the example's tables/keys exactly with `CONFIG_OPTION_LOCATIONS`, currently locking all 40 supported settings into the example.
- `test_loader_option_accesses_match_documented_schema()`: AST-audits `load_app_config()` helper calls and requires every actually accessed option to match the same 40-key schema, closing the gap between code and example.
- `test_valid_minimal_config_loads()`: verifies required minimal TOML plus documented defaults.
- `test_continue_on_missing_dataset_defaults_false_and_requires_toml_boolean()`: locks safe default false and native-Boolean validation for `[runtime].ContinueOnMissingDataset`.
- `test_runtime_policy_options_reject_old_syncoid_table_location()`: verifies the four moved runtime-policy options fail clearly if an older config leaves them under `[syncoid]`.
- `test_continue_without_resume_defaults_true_and_requires_toml_boolean()`: locks default true and native-Boolean validation for `[runtime].ContinueWithoutResume`.
- `test_dry_run_defaults_false_and_requires_toml_boolean()`: locks safe default false and native-Boolean validation for `[runtime].DryRun`.
- `test_success_notification_switches_default_to_enabled_when_omitted()`: verifies mail/MQTT success switches remain enabled by default.
- `test_success_notification_switches_can_be_disabled()`: verifies each category's native Boolean success switch can be disabled.
- `test_success_notification_switch_rejects_non_boolean()`: rejects quoted/non-Boolean success-switch values.
- `test_multiline_backup_comment_uses_toml_multiline_string()`: verifies TOML multiline comments survive as embedded newlines.
- `test_option_is_enabled_remains_legacy_compatibility_helper()`: locks the intentionally retained legacy helper independently of TOML parsing.
- `test_boolean_string_is_rejected_by_loader()`: verifies quoted Boolean-like strings do not silently configure runtime behavior.
- `test_native_toml_booleans_are_accepted_across_categories()`: verifies real TOML Booleans across category boundaries.
- `test_empty_password_option_is_rejected()` / `test_empty_required_value_is_rejected()`: lock required-string validation.
- `test_syncoid_command_requires_both_placeholders()`, `test_syncoid_command_rejects_duplicate_placeholder()`, `test_syncoid_command_reports_shlex_error()`: lock safe command-template validation.
- `test_enabled_mqtt_requires_broker_address()`, `test_enabled_mqtt_requires_valid_port_range()`, `test_enabled_legacy_mqtt_requires_topic()`, `test_enabled_legacy_mqtt_requires_message_key()`, `test_enabled_home_assistant_requires_availability_topic()`, `test_enabled_json_mqtt_requires_dedicated_topic()`, `test_json_topic_conflict_with_legacy_topic_is_rejected()`: lock conditional MQTT/HA startup validation.
- `test_invalid_toml_reports_configuration_error()`: verifies malformed TOML is surfaced as a configuration error.

### `tests/test_datasets.py` — `DatasetTests`

Covers blank/comment filtering, quoted `: ` inside extra arguments, malformed quoting, empty active lists, count mismatch, final-name mismatch, trailing-slash rejection, and preservation of per-destination argv.

### `tests/test_syncoid_runner.py` — `SyncoidRunnerTests`

`run_fake()` executes temporary fake Syncoid processes under the real Pexpect monitor. Tests cover command construction, private-agent-disabled behavior, secret no-echo refusal, missing-destroy status preservation, ignored warning lines, configurable resume-unavailable handling, streamed/unterminated warnings, preserved non-warning errors and signals, benign `password`/`WARNINGS` text, real passphrase and OpenSSH password prompts, repeated normal send progress, Broken Pipe retry and fatal exhaustion behavior, and repeated host-key prompts.

- `test_broken_pipe_exhaustion_stops_list_after_configured_retries()`: unchanged default behavior when `ContinueOnBrokenPipe` is off.
- `test_failed_resume_retains_partial_dataset_statistics()`: runs real fake Syncoid processes for a successful pair followed by out-of-space, proving the aborted pair is failed and a later untouched pair is not counted failed.

### `tests/test_notifications.py` — `NotificationTests`

Covers the runtime-aware email summary header, compatibility JSON warning-summary/skipped-pair payloads, failure payload contents, bounded MQTT stderr extraction, actual publish arguments for each MQTT mode, independent success switches, safe non-retained dry-run MQTT reporting, clearly marked dry-run success mail, dry-run failure tagging, disabled channels, and verifies that `SendMailOnSuccess`/`SendMQTTOnSuccess` never suppress their corresponding configured error-notification paths.

- `test_failure_mail_has_counts_then_error_and_inline_attached_logs()`: checks fatal error email order: transfer, all dataset counters, runtime, explicit failure reason, embedded `.err`/`.out` text and unchanged log attachment file list.
- `test_missing_dataset_failure_inlines_logs_and_attaches_files()`: verifies missing-dataset failed emails include the pair/reason after the final summary and embed `.err`/`.out` content in the message while attaching all available logs.
- `test_syncoid_failed_mail_preserves_counts_with_logging_disabled()`: ensures a Syncoid error retains partial pair statistics and a reason even without log files.
- `test_success_mail_shows_completed_counts_without_logging()`: verifies completed dataset counts appear on a successful no-log email.

### `tests/test_locking.py` — `BackupLockTests`

- `test_same_toml_aliases_are_exclusive_and_file_is_safely_reused()`: locks one TOML, verifies aliases conflict and the persistent inode can be reused after release.
- `test_different_configs_same_basename_can_run_together()`: proves two directories with the same basename can each hold a lock simultaneously.
- `test_cross_process_conflict_then_lock_recovers_after_crash()`: real subprocess holds a kernel `flock`; a competing process gets code 13; simulated `SIGKILL` releases the lock automatically.
- `test_unwritable_or_unsafe_lock_path_fails_closed()`: a malicious/unexpected symlink `.lock` cannot be followed or overwrite the original TOML.
- `test_duplicate_main_emits_failure_mail_and_nonretained_mqtt_without_touching_original_logs()`: even with disabled success reporting, rejected main sends both configured failures with the final summary and distinct `.log`/`.err` attachments, skips dataset processing and leaves the owner lock and file untouched.
- `test_main_lock_setup_error_fails_and_notifies()`: a refused lock triggers code 14, configured mail/MQTT and no attempted dataset processing.
- `test_rejected_run_still_sends_mail_when_failure_logging_is_unavailable()`: checks that an unwritable/invalid rejection-log directory triggers the no-logs mail fallback instead of silently losing configured failure mail.
- `test_real_cli_dry_run_creates_and_reuses_lock_and_rejects_duplicates()`: exercises the actual entry-point and TOML loader with real subprocesses, checking exit 13 for a competing config, successful dry-run after lock release, and persistent lock-file reuse.
- `test_owner_keeps_lock_until_success_reporting_finishes()` / `test_owner_keeps_lock_until_failure_reporting_finishes()`: proves the owner retains the lock through notification completion and normal or error returns release it for the next run.

### `tests/test_packaging.py` — `PackagingTests`

Static tests verify the checked-in spec is one-file, explicitly collects Pexpect/Paho MQTT, pins build inputs, and keeps the build wrapper's clean-build, exactly-two-file `dist/`, Git-ignore, and frozen-CLI verification safeguards.

- `test_build_script_works_when_the_project_path_contains_spaces()`: runs the same fake build from `3 - example folder/Syncerate copy`; it failed with the unquoted `$EXECUTABLE --version` before 0.4.58.
- `test_shell_scripts_never_run_an_unquoted_variable_as_a_command()`: scans every `*.sh` for `$VAR ...` and `$($VAR ...)` command words, which ShellCheck does not report.
- `_run_fake_build(root)`: shared body of the fake-PyInstaller build tests (fake interpreter, build, and checks that `dist/` holds exactly `Syncerate` and `README.md`).

### `tests/test_privacy_hygiene.py` — `PrivacyHygieneTests`

Local-only privacy regressions for the distributed tree. They read project files and never open a network connection, and on failure they name only the affected file, never the offending value.

- `virtual_environment_dirs()`: finds virtual environments inside the project by their `pyvenv.cfg` marker, whatever they are named (e.g. `venv with spaces`), because they contain third-party code.
- `project_files()`: yields every project file except generated or never-distributed directories (`.git`, `.build`, `build`, caches, `dist/`) and any virtual environment from `virtual_environment_dirs()`, so the scan covers what is shipped as source.
- `test_virtual_environments_with_any_name_are_not_scanned()`: a temporary venv with spaces in its name and a private address inside is not scanned.
- `text_files()`: yields readable UTF-8 text files by known suffix (including extension-less files such as the dataset-list examples and the Home Assistant automation example); undecodable files are skipped rather than crashing the scan.
- `png_chunk_types()`: walks the PNG chunk structure directly, without an imaging dependency, so the metadata check works anywhere the suite runs.
- `test_only_documentation_or_loopback_ipv4_addresses_are_used()`: fails when any text file contains an IPv4 address outside loopback and the documentation-reserved ranges `192.0.2.0/24`, `198.51.100.0/24` and `203.0.113.0/24`. This prevents real LAN/WAN addresses copied from logs or terminal output from re-entering tests, examples or documentation.
- `test_site_layout_has_no_hardcoded_verification_token()`: requires every site-verification `<meta>` tag in the GitHub Pages layout to take its value from a Liquid variable instead of a literal account token.
- `test_png_images_carry_no_metadata_chunks()`: rejects `tEXt`, `zTXt`, `iTXt`, `eXIf`, `iCCP` and `tIME` chunks, which can carry device/display model, operating system, software, author or capture-time information.
- `test_internal_verification_reports_are_not_distributed()`: ensures internal release-verification records are not part of the project tree.
- `test_gitignore_covers_secrets_environment_files_and_reports()`: checks that `.gitignore` still contains the core secret, environment, real-config, runtime, archive, virtual-environment and report rules while keeping the example TOML explicitly allowed.

### `tests/test_broken_pipe_continuation.py` (0.4.59)

Regression tests for `ContinueOnBrokenPipe` and `BrokenPipeMaxDatasets`. All runs use real child processes. `FAKE_SYNCOID` is a fake Syncoid that prints `Broken pipe`, after invalid UTF-8 bytes, for sources containing `bad`, only on the first attempt for `flaky`, and a Syncoid 2.2.0 missing-dataset error for `missing`; it records each attempt in `calls.txt`. `FAKE_MAIL` records mail argv and body, and is started through a `/bin/sh` `mail` launcher placed first on `PATH`. `calls(directory)` reads the attempt log.

- `RunnerContinuationTests.run_pairs()` runs `run_replications()` with progress-stage capture. `test_continue_skips_exhausted_pair_and_runs_later_pairs()`, `test_limit_stops_run_after_xth_skipped_pair()` and `test_pair_recovered_by_retry_does_not_count_toward_limit()` fail on 0.4.58. `test_guard_continue_disabled_still_stops_at_first_exhausted_pair()` is a guard test for the unchanged default.
- `ConfigAndPolicyTests.load()` writes a minimal TOML. Its tests are `test_defaults_and_parsing()`, `test_invalid_values_are_configuration_errors()` (negative, string, float, quoted and integer Booleans), `test_unused_options_warn_instead_of_failing()` and `test_dry_run_report_shows_policy_and_warnings()`.
- `PayloadTests.test_failure_payload_lists_skipped_pairs_as_failed()`: failure JSON keeps `warning` false and lists skipped pairs in both arrays.
- `MainContinuationTests.run_main()` reuses `AppAndLoggingTests.write_config` and runs `main()` with the fake mail on `PATH`. `test_main_continues_then_fails_with_exit_2_without_system_action()` checks that the later pair ran, exit 2, no `SystemAction`, and the mail subject and body. `test_main_missing_dataset_and_broken_pipe_skip_are_both_reported()` checks exit 8 with both lists in the mail.
- `ScheduledRunTests.test_cli_child_continues_and_log_matches_terminal()` starts `Syncerate.py` as a child the way a scheduler or listener would. It uses a short `PATH`, no TTY, closed stdin and the C locale, with project, config and log folders whose names contain spaces. It checks that the terminal output and `.log` contain the same lines and that neither has a traceback; its nested `strip()` removes timestamps.

### `tests/test_no_matching_snapshots.py` (0.4.61)

Regression tests for `ContinueOnNoMatchingSnapshots`. All runs use real child processes. `FAKE_SYNCOID` prints, after invalid UTF-8 bytes, Syncoid's exact 2.3.0 refusal for `diverged`, the 2.2.0 wording for `old`, a refused recursive child followed by another child for `recursive`, an unterminated final refusal line for `nonewline`, a missing dataset plus refusal for `both`, a missing dataset for `missing`, the sentence with exit `0` for `exitzero` and an unrelated failure for `crash`; it records each attempt in `calls.txt`. `FAKE_MAIL` records mail argv and body. `calls(directory)` reads the attempt log; `refusal(source, destination)` builds the expected sentence.

- `RunnerTests.run_pairs()` runs `run_replications()` with progress-stage capture. `test_continue_records_refused_pair_and_runs_later_pairs()` (both wordings, a name with spaces) and `test_recursive_child_refusal_and_unterminated_line_are_detected()` fail on 0.4.60. `test_disabled_keeps_stopping_like_before_but_names_the_pair()` checks the unchanged stop (guard) plus the new record. `test_guard_unrelated_failures_and_exit_zero_are_not_classified()` and `test_missing_dataset_policy_decides_when_both_happen_in_one_attempt()` are guard tests.
- `RealSyncoidTests.test_installed_syncoid_refusal_is_recognised()`: runs the installed Syncoid (skipped when absent) with `--no-privilege-elevation --no-sync-snap` and a read-only stand-in `zfs` (`STUB_ZFS`) that is proven to be the only `zfs` on its `PATH`, so Syncoid's own code prints its real refusal without touching real ZFS.
- `ConfigAndPayloadTests.load()` writes a minimal TOML. `test_default_is_off_and_value_must_be_boolean()`, `test_example_config_documents_the_option_off()` and `test_failure_payload_lists_refused_pair_with_syncoid_reason()`.
- `MainTests.setUp()` starts the loopback `PacketBroker`; `run_main()` runs `main()` with the fake mail first on `PATH`, legacy and JSON MQTT pointed at that broker, and a marker-file `SystemAction`. `test_main_continues_then_reports_failure_by_mail_and_mqtt()`, `test_main_disabled_keeps_old_subject_and_exit_but_explains()` and `test_main_missing_dataset_and_refusal_are_both_reported()` fail on 0.4.60.
- `ScheduledRunTests.test_cli_child_continues_and_log_matches_terminal()` starts `Syncerate.py` the way cron does (short `PATH`, no TTY, closed stdin, C locale, folders with spaces) and compares terminal output with the `.log`; its nested `strip()` removes timestamps.

### `tests/test_suite_hygiene.py` — `SuiteHygieneTests` (0.4.60)

`MAIN_CALLING_MODULES` lists every normal test module that runs `app.main()` or the Syncerate CLI. `test_main_calling_tests_leave_working_directory_untouched()` runs those modules in a child Python process whose working directory is a new, empty temporary folder, with the project on `PYTHONPATH`. It requires them to pass and the folder to stay empty. It failed on 0.4.59 with `['test.toml.lock'] != []`. The module does not list itself, so the child never starts this test again.

### `tests/test_sandbox_findings.py`

Regressions for the 0.4.57 sandbox-audit findings that run without ZFS in the normal suite.

- `MissingSourcePrefixTests.test_plain_error_prefix_is_a_missing_dataset()`: `ERROR:`, `CRITICAL ERROR:` and unprefixed missing-dataset lines all match `_ZFS_MISSING_DATASET_OR_POOL_RE`.
- `MissingSourcePrefixTests.test_other_error_lines_are_not_missing_dataset()`: unrelated `ERROR:` lines, permission errors and missing snapshots do not.
- `SyncoidExecutableTests.test_missing_executable_is_a_clear_configuration_error()`: `ssh_command()` with an empty PATH raises exit 2 (`kind="script"`) naming the PATH and the absolute-path fix.
- `SyncoidExecutableTests.test_find_uses_the_childs_path_and_absolute_paths()`: `find_syncoid_executable()` honours the child PATH, absolute paths and the executable bit.
- `SyncoidExecutableTests.test_dry_run_report_states_whether_syncoid_was_found()`: the dry-run report shows the resolved path or `NOT FOUND`.
- `SharedSourceWarningTests.pairs()`: builds pairs for one source from destination lines (with per-destination arguments).
- `SharedSourceWarningTests.test_warns_without_distinct_identifiers()` / `test_no_warning_when_safe()` / `test_dry_run_report_includes_the_warning()`: the shared-source warning appears exactly when sync snapshots could collide.

`tests/test_syncoid_runner.py`'s `test_upstream_missing_data_messages_continue_to_next_pair()` additionally contains the exact Syncoid 2.2.0 lines (`ERROR: cannot open ...` and `WARN Skipping dataset ...` without a colon).

## `tests/sandbox/` — real ZFS, Sanoid/Syncoid and OpenSSH

An optional end-to-end suite (see `tests/sandbox/README.md`). The folder has no `__init__.py`, so `python3 -m unittest discover -s tests` does not discover it; every test also skips unless `SYNCERATE_SANDBOX=1`, root and a ready sandbox are present, so other runners that collect it simply skip.

### `tests/sandbox/sandbox_env.sh`

Creates and removes the sandbox. `setup` and `teardown` refuse to run unless root and `SYNCERATE_SANDBOX_CONFIRM=yes`, and reject unsafe sandbox directories.

- `die()` / `log()`: error exit and progress output.
- `require_root_and_confirmation()`: the opt-in and safety checks above; also rejects a sandbox directory containing whitespace, since it is written into `sshd_config` (the project folder itself may contain spaces).
- `pool_vdevs()`: absolute vdev paths of a pool (`zpool status -P`, falling back to plain `status` for zfs-fuse).
- `pool_is_ours()`: true only if every vdev is an image file inside the sandbox directory; `create_pool` and `teardown` never touch any other pool.
- `start_zfs()`: uses kernel ZFS when `/dev/zfs` exists, otherwise starts `zfs-fuse` and waits until `zpool` responds. A zfs-fuse process that is still shutting down (visible but not answering) is waited out first, so it is never mistaken for a usable daemon.
- `create_pool()`: recreates one file-backed sandbox pool with its mountpoint below the sandbox directory.
- `setup_ssh()`: host key, an unencrypted and a passphrase-protected client key (random passphrase, 0600), per-user authorized keys, a private `sshd_config` on `127.0.0.1:$PORT`, a pinned `known_hosts`, then starts that sshd.
- `setup_user()`: the `syncerate-sbx` account with a random password and a sudoers rule limited to `zfs`/`zpool`, validated with `visudo -c`.
- `cmd_install()`: installs the required packages with apt.
- `destroy_pool()`: `zpool destroy -f` with retries, because a zfs-fuse pool can stay busy briefly after its datasets are released.
- `cmd_setup()` / `cmd_teardown()` / `cmd_status()`: the sub-commands. `cmd_teardown()` runs every cleanup step even if one fails, stops zfs-fuse only if `setup` started it (and waits until it has exited), and exits non-zero (keeping the pool images) if a pool could not be destroyed.

### `tests/sandbox/run_sandbox_tests.sh`

Optional `--install`, then `setup`, runs `tests.sandbox.test_sandbox_e2e` (source, or `dist/Syncerate` with `--binary`), and tears down unless `--keep`. Exits with the test result.

### `tests/sandbox/sandbox_support.py`

- `sandbox_ready()`: returns whether tests can run and why not (including a sandbox directory containing whitespace, which is not supported).
- `zfs()`, `datasets_below()`, `snapshots_of()`, `mountpoint()`: small `zfs` wrappers.
- `destroy_tree()`: destroys one dataset tree below a sandbox pool only; unmounts deepest-first and retries, because zfs-fuse reports "dataset is busy" for mounted trees and releases mounts asynchronously; raises if the tree survives so leftovers can never go unnoticed.
- `tree_digest()`: SHA-256 of every file below a dataset, used to prove source and destination contents match.
- `resume_supported()`: whether both pools support resumable receive.
- `ssh_options()` / `secret()`: Syncoid SSH options for the sandbox sshd and reading the generated credentials.
- `RunResult` (`combined`, `summary_value()`): exit code, output, the run's new log files and recorded mails.
- `Case`: one test's private datasets and files. `config_dir` is where the TOML, lists and logs go (the case directory, or a sub-folder given to `write_config(config_subdir=...)`, e.g. one with spaces). `__init__()` creates them, `dataset()` / `add_data()` write random data, `cleanup()` destroys them, `_write_fake_mail()` installs a fake `mail` (a `/bin/sh` launcher that quotes the interpreter path, because a `#!` line cannot contain spaces, plus `mail_recorder.py`) that records argv and body, `write_lists()` / `write_config()` write the dataset lists and TOML, `command()` / `environment()` build the CLI invocation (source or `SYNCERATE_SANDBOX_BIN`), `run()` / `start()` / `finish()` run it synchronously or in the background, `_log_files()` / `_result()` collect results (every result is kept in `results` for the hidden-error check).
- `wait_for()`: bounded polling.
- `pkill()`, `ssh_transport_pids()`, `drop_ssh_transport()`: terminate only processes whose executable is exactly `ssh` and that carry the dataset's `zfs receive`, which simulates a dropped connection without killing the `sh -c` pipeline wrapper.
- `quoted()`: shell quoting for paths.

### `tests/sandbox/test_sandbox_e2e.py`

`SandboxTestCase` creates one `Case` per test; `tearDown()` fails the test if any run printed a Python traceback or logging error, then cleans up; `assertExit()` shows the output tail on a wrong exit code; `assertNoSecret()` proves a credential appears nowhere in output or logs.

- `ReplicationTests`: `test_config_lists_and_logs_in_a_folder_with_spaces()` (TOML, lists, logs, lock file and mail attachments in a space-containing folder; dry run and real run), `test_full_then_incremental_with_spaces_and_destination_args()` (byte-identical copies, mail attachments, measured transfer totals for full and incremental sends), `test_one_source_to_two_destinations()` (warning without identifiers; three healthy runs with distinct identifiers), `test_recursive_replication_of_child_datasets()`, `test_sanoid_snapshots_replicated_without_sync_snapshot()`, `test_quiet_syncoid_reports_transfer_as_unavailable()`, `test_dry_run_changes_nothing()`, `test_list_mismatch_transfers_nothing()`, `test_diverged_target_is_reported_as_failure()` (default stop with exit 2; since 0.4.61 the mail names the refused pair), `test_diverged_target_continues_with_option_and_still_fails()` (0.4.61: `ContinueOnNoMatchingSnapshots = true` leaves the diverged target untouched, replicates the next pair byte-identically, exits 2 without `SystemAction`).
- `SshTests`: `test_remote_source_with_plain_key()`, `test_remote_destination_with_encrypted_key_and_configured_passphrase()`, `test_encrypted_key_without_configured_passphrase_fails_with_code_5()`, `test_private_ssh_agent_with_encrypted_key()`, `test_password_authentication_with_sudo_elevation()`, `test_wrong_password_fails_with_code_5()`, `test_unknown_host_key_prompt_is_answered()`, `test_connection_timeout_fails_with_code_6()` (listener that never sends a banner), `test_typed_passphrase_with_password_ask()` (drives `PassWord = "Ask"` through a pseudo-terminal), `test_agent_identity_is_reloaded_after_lifetime_expiry()`, `test_connection_refused_fails_with_code_7()`.
- `ZfsFailureTests`: `missing_source_case()` helper; `test_missing_source_dataset_stops_list_with_code_8()`, `test_missing_source_dataset_continue_runs_later_pairs()`, `test_missing_destination_parent_is_a_missing_dataset_failure()`, `test_destination_out_of_space_is_fatal_code_12()`, `test_recursive_child_that_disappears_mid_run_fails_with_code_8()` (nested `remove_child_during_parent_transfer()`), `test_remote_destination_out_of_space_is_fatal_code_12()`, `test_resume_unsupported_stops_when_continue_without_resume_is_false()`; `broken_pipe_run()` (nested `drop_connection_once()`) for `test_dropped_ssh_connection_is_retried()` and `test_dropped_ssh_connection_without_retry_fails()`; `broken_pipe_continue_run()` (nested `keep_dropping()`, which terminates the SSH transport of every attempt for the first pair) for `test_exhausted_broken_pipe_skips_pair_and_continues()` (exit 2, second pair byte-identical, no `SystemAction`, failure mail lists the skipped pair) and `test_broken_pipe_max_datasets_stops_the_run()` (limit 1: exit 2, second pair never created).
- `SafetyTests`: `test_second_run_of_same_config_is_rejected_while_first_runs()`, `test_cron_path_without_sbin_gives_clear_error_and_dry_run_warns()`, `test_system_action_runs_only_after_real_success()`.
- `NotificationTests` (loopback `PacketBroker` per test; `setUp()`/`tearDown()`/`mqtt_block()`): `test_legacy_and_json_mqtt_success_and_failure()` (retained state and Home Assistant availability, JSON success and exit-8 failure), `test_unreachable_live_broker_never_affects_the_backup()`, `test_live_mqtt_during_real_transfer()` (no in-progress pair counted as failed, retained success, valid `default_entity_id`s, start/completed events, with a `SystemAction`).

### `tests/test_review_regressions.py`

Regressions for the defects confirmed by the 0.4.56 review. Each fails on 0.4.55 (except the safety checks noted below) and passes on 0.4.56 and later.

- `connected_monitor()`: builds a `LiveBackupMonitor` with a fake connected client so published payloads can be inspected without a broker.
- `LiveMonitorCounterTests.status_reports()`: extracts the status payloads published by a monitor.
- `LiveMonitorCounterTests.test_in_progress_pair_is_not_counted_as_failed()` / `test_failed_and_completed_stages_keep_exact_counts()`: the live failed count ignores the running pair but keeps real failures.
- `LiveMonitorCounterTests.test_stop_is_idempotent()`: a second `stop()` is a no-op.
- `LiveResultBeforeSystemActionTests.test_hook_runs_after_notifications_and_before_system_action()` / `test_hook_failure_never_blocks_system_action()`: hook ordering and isolation in `successfull_run()`; nested `broken_hook()` raises on purpose.
- `LiveResultBeforeSystemActionTests.test_main_publishes_live_success_before_system_action()`: real `main()` with a temporary TOML; nested `fake_runs()` simulates one completed pair, `fake_system_action()` records the monitor state when the action starts, and `RecordingMonitor` (`__init__()`, `start()`) captures the monitor with a fake client.
- `HomeAssistantDiscoveryTests.test_default_entity_ids_are_valid_for_hyphenated_config_names()` / `test_slug_rules()`: every `default_entity_id` matches Home Assistant's entity-ID rule and is unique.
- `ChildOutputRobustnessTests.run_child()`: runs `ssh_command()` against a short real child script.
- `ChildOutputRobustnessTests.test_non_utf8_output_does_not_abort_the_run()`: invalid UTF-8 output no longer raises.
- Safety checks for the progress-refresh pattern (pass on both versions by design): `test_out_of_space_after_progress_refreshes_is_still_fatal()`, `test_split_crlf_after_progress_does_not_hide_missing_dataset()`, `test_password_prompt_after_progress_is_answered()`, `test_warning_after_progress_is_still_consumed_as_warning()`.
- `ChildOutputRobustnessTests.test_progress_refreshes_do_not_accumulate_in_the_search_buffer()`: nested `recording_expect()` records `child.before` after every `expect()`; 3000 refreshes stay below 20 KB and byte accounting is unchanged.
- `EncodingTests.test_log_files_are_written_as_utf8_regardless_of_locale()`: nested `recording_handler()` proves both file handlers request UTF-8.
- `EncodingTests.test_failure_mail_is_sent_even_if_out_file_has_invalid_bytes()` / `test_byte_order_mark_is_removed_from_dataset_lists()`: tolerant mail reads and BOM/CRLF list parsing.
- `SystemActionMailDelayTests.test_no_mail_delay_when_success_mail_is_disabled()` / `test_mail_delay_kept_when_success_mail_is_sent()`: the 120-second wait only follows a real success email.

### `tests/test_system_actions.py`

- `ListHandler.__init__()` / `emit()`: tiny capture handler used to inspect action logs.
- `SystemActionTests.setUp()`: builds an isolated logger for each case.
- test methods verify disabled actions do not invoke a shell, nonzero actions are logged without becoming fatal, and the 120-second mail delay remains intact.

### `tests/test_app_and_logging.py` — `AppAndLoggingTests`

- `write_config()`: creates a temporary end-to-end config plus dataset lists.
- test methods verify success-mail exceptions remain best-effort while the system action continues, success mail and MQTT can each be disabled without affecting unrelated post-run behavior, dry-run reports the exact plan without resolving credentials/spawning Syncoid/starting the private agent/executing `SystemAction`, dry-run success obeys both success switches, dry-run preflight failure still reaches both failure-notification helpers, startup log redaction excludes unrelated sections/secrets, multiline comments remain separate prefixed log records, runtime/transfer-size formatting and final-summary ordering are stable, unavailable transfer measurement is represented honestly, a real `main()` success emits the summary block, a fake Syncoid success reaches exit `0`, empty lists return code `1`, and invalid Boolean configuration returns code `2` before the child can run.

`tests/__init__.py` only marks the test package and intentionally contains no runtime logic.

## Bundled non-Python files

- `README.md`: current user-facing installation/configuration/operation guide only. Release history belongs in `VERSIONING.md`.
- `VERSIONING.md`: every created release and its code/behavior/documentation changes.
- `Syncerate.spec`, `build-pyinstaller.sh`, and `requirements-build.txt`: reproducible one-file standalone build definition, wrapper, and pinned build inputs.
- `dist/Syncerate`: Linux x86-64 PyInstaller executable rebuilt from the 0.4.60 source with pinned requirements; checked independently with `--version`, `--help`, a dry-run, a failing dataset preflight and a simulated transfer through a fake Syncoid child. It bundles Python, Pexpect and Paho; external Syncoid/ZFS/SSH/mail programs remain separate.
- `dist/README.md`: tracked delivery-folder note explaining the expected standalone output and build command; it is the only non-executable file allowed in `dist/`.
- `config/example-Syncerate.toml`: complete 40-option categorized TOML example kept synchronized exactly with `CONFIG_OPTION_LOCATIONS`.
- `config/example-source-file` / `config/example-dest-file`: list syntax examples using fictional pool and dataset names (`tank`, `backuppool`, `other-pool`).
- Home Assistant YAML examples: legacy availability and JSON-status consumption examples.
- `_layouts/default.html` / `_config.yaml`: GitHub Pages presentation files. Version 0.4.23 removed the unused jQuery 1.12.4 include because no project code uses it. The Google site-verification `<meta>` tag is emitted only when `google_site_verification` is set in the site configuration; no verification token is shipped.
- The two Home Assistant PNG screenshots are preserved reference/example assets even though the Python runtime does not import them. They contain pixel data only; embedded colour-profile, XMP and other metadata chunks are stripped.
- `.gitignore`: keeps real configurations, environment files, credentials and keys, runtime/state/lock/log files, databases and dumps, crash dumps, caches, virtual environments, generated binaries, distribution archives and internal audit/verification reports out of Git while explicitly allowing `config/example-Syncerate.toml` and `dist/README.md`.

## Exact test symbol index

Every test/helper function is listed here explicitly so the code map remains exhaustive as the regression suite grows. Each `test_*` method exists to lock the behavior described by its name and prevent that specific regression from returning.

### `tests/helpers.py`

- `make_logger()`: creates an isolated non-propagating logger.
- `make_config()`: creates a safe AppConfig with overridable fields.
- `no_logging_context()`: creates a terminal-only RunContext.
- `write_executable()`: writes an executable temporary Python child for process tests.

### `tests/test_app_and_logging.py`

- `AppAndLoggingTests`: groups the tests and their shared setup for this module.
- `test_cli_help_describes_every_application_flag()`: verifies `--help` exits successfully and documents `--conf`/`-c`, `--dry-run`, `--version`, required-config semantics, dry-run safety behavior, and the examples footer.
- `test_runtime_duration_formats_hours_minutes_seconds_and_milliseconds()`: verifies the monotonic duration formatter, including hour rollover and negative-value clamping.
- `test_transfer_size_chooses_kb_mb_gb_or_tb_automatically()`: verifies 1024-based automatic unit selection and fractional-KB output.
- `test_final_summary_marks_transfer_size_unavailable_when_pv_measurement_is_incomplete()`: verifies incomplete `pv` measurement is shown as `Unavailable` rather than guessed.
- `test_final_summary_logs_title_multiline_comment_then_runtime()`: verifies heading/title/comment/transfer/counts/runtime ordering and one blank line between every displayed field.
- `test_final_summary_separates_every_content_line_in_all_run_modes()`: verifies no consecutive non-empty summary lines across success, interrupted failure, preflight failure, and dry run, including multiline comments; existing explicit comment paragraph spacing is preserved.
- `test_startup_multiline_comment_prefixes_every_physical_log_line()`: verifies multiline configuration/comment values cannot create unprefixed physical log lines and that startup metadata includes a blank line after `Backup information` plus the requested blank line between title and comment.
- `test_success_mail_exception_is_best_effort_and_system_action_still_runs()`: regression check that success mail exception is best effort and system action still runs.
- `test_success_mail_can_be_disabled_without_disabling_system_action()`: verifies `SendMailOnSuccess = No` suppresses only successful-run mail while the independent system action still executes.
- `test_success_mqtt_can_be_disabled()`: verifies `SendMQTTOnSuccess = No` prevents the success stage from calling the MQTT publisher even when legacy and JSON MQTT are configured.
- `test_success_mail_and_attached_log_include_runtime_before_mail_is_sent()`: end-to-end regression for the 0.4.24 ordering bug; verifies email and copied `.log` already contain transfer size, all dataset statistics, and runtime when `send_mail()` is called.
- `test_logging_omits_unrelated_sections_and_secret_like_options()`: regression check that logging omits unrelated sections and secret like options.
- `test_config_dry_run_reports_plan_without_cli_flag()`: end-to-end check that `DryRun = True` in the settings file alone activates dry-run and does not resolve a password, start the private SSH agent, call the replication runner, execute the fake child, or run `SystemAction`.
- `test_dry_run_reports_plan_without_executing_replication_or_post_action()`: end-to-end CLI-override check that `--dry-run` still forces dry-run when the config setting is false/omitted and preserves the same no-execution guarantees.
- `test_dry_run_success_notifications_use_normal_success_switches()`: verifies dry-run success email and MQTT each obey their existing success switch and that `SystemAction` remains skipped.
- `test_dry_run_preflight_failure_still_uses_failure_notifications()`: verifies list/preflight failure during `--dry-run` still calls both independent failure-notification helpers, carries `dry_run=True`, and never resolves credentials or starts replication.
- `write_config()`: builds temporary source/destination files plus a runnable end-to-end config.
- `test_main_success_path_with_fake_syncoid()`: regression check that main success path with fake syncoid.
- `test_main_emits_final_runtime_summary()`: end-to-end check that a real successful `main()` run prints backup metadata, `Data transferred`, and `Total runtime`.
- `test_main_rejects_empty_active_lists_with_code_1()`: regression check that main rejects empty active lists with code 1.
- `test_main_rejects_invalid_boolean_before_replication_with_code_2()`: regression check that main rejects invalid boolean before replication with code 2.

### `tests/test_config.py`

- `ConfigTests`: groups TOML configuration/schema regression tests.
- `load_text()`: writes temporary TOML text and returns validated `AppConfig`.
- `test_shipped_example_config_loads()`: regression check for the behavior named by this test.
- `test_shipped_example_contains_every_supported_config_option()`: regression check for the behavior named by this test.
- `test_valid_minimal_config_loads()`: regression check for the behavior named by this test.
- `test_continue_on_missing_dataset_defaults_false_and_requires_toml_boolean()`: regression check for the behavior named by this test.
- `test_continue_without_resume_defaults_true_and_requires_toml_boolean()`: regression check for the behavior named by this test.
- `test_dry_run_defaults_false_and_requires_toml_boolean()`: regression check for the behavior named by this test.
- `test_success_notification_switches_default_to_enabled_when_omitted()`: regression check for the behavior named by this test.
- `test_success_notification_switches_can_be_disabled()`: regression check for the behavior named by this test.
- `test_success_notification_switch_rejects_non_boolean()`: regression check for the behavior named by this test.
- `test_multiline_backup_comment_uses_toml_multiline_string()`: regression check for the behavior named by this test.
- `test_option_is_enabled_remains_legacy_compatibility_helper()`: regression check for the behavior named by this test.
- `test_boolean_string_is_rejected_by_loader()`: regression check for the behavior named by this test.
- `test_native_toml_booleans_are_accepted_across_categories()`: regression check for the behavior named by this test.
- `test_empty_password_option_is_rejected()`: regression check for the behavior named by this test.
- `test_empty_required_value_is_rejected()`: regression check for the behavior named by this test.
- `test_syncoid_command_requires_both_placeholders()`: regression check for the behavior named by this test.
- `test_syncoid_command_rejects_duplicate_placeholder()`: regression check for the behavior named by this test.
- `test_syncoid_command_reports_shlex_error()`: regression check for the behavior named by this test.
- `test_enabled_mqtt_requires_broker_address()`: regression check for the behavior named by this test.
- `test_enabled_mqtt_requires_valid_port_range()`: regression check for the behavior named by this test.
- `test_enabled_legacy_mqtt_requires_topic()`: regression check for the behavior named by this test.
- `test_enabled_legacy_mqtt_requires_message_key()`: regression check for the behavior named by this test.
- `test_enabled_home_assistant_requires_availability_topic()`: regression check for the behavior named by this test.
- `test_enabled_json_mqtt_requires_dedicated_topic()`: regression check for the behavior named by this test.
- `test_json_topic_conflict_with_legacy_topic_is_rejected()`: regression check for the behavior named by this test.
- `test_invalid_toml_reports_configuration_error()`: regression check for the behavior named by this test.
### `tests/test_datasets.py`

- `DatasetTests`: groups the tests and their shared setup for this module.
- `test_read_dataset_list_ignores_blank_and_comment_lines()`: regression check that read dataset list ignores blank and comment lines.
- `test_destination_extra_args_preserve_quoted_colon_space()`: regression check that destination extra args preserve quoted colon space.
- `test_destination_extra_args_report_unclosed_quote()`: regression check that destination extra args report unclosed quote.
- `test_empty_active_lists_are_rejected()`: regression check that empty active lists are rejected.
- `test_mismatched_lengths_are_rejected()`: regression check that mismatched lengths are rejected.
- `test_mismatched_leaf_names_are_rejected()`: regression check that mismatched leaf names are rejected.
- `test_trailing_slash_does_not_accidentally_match_empty_leaf()`: regression check that trailing slash does not accidentally match empty leaf.
- `test_matching_pairs_preserve_per_destination_arguments()`: regression check that matching pairs preserve per destination arguments.

### `tests/test_notifications.py`

- `NotificationTests`: groups the tests and their shared setup for this module. `setUp()` also creates a private temporary folder and sets `self.config_path` to a `test.toml` path inside it (0.4.60).
- `mqtt_config()`: test helper that builds a valid in-memory MQTT configuration with overridable legacy/JSON/Home Assistant/success-switch settings. Unless a test overrides it, `config_path` is `self.config_path`. The tests that run `main()` therefore take their real per-TOML lock in that temporary folder. Before 0.4.60 they used the relative `test.toml` and left `test.toml.lock` in the folder the suite was run from.
- `test_run_summary_email_header_matches_terminal_layout()`: verifies email uses the shared heading/title/multiline-comment/transfer/counts/runtime layout, with a blank line between each populated physical line, including metadata continuations.
- `test_run_summary_email_header_includes_transferred_size()`: verifies successful mail contains the shared transfer total, all three dataset statistics, and runtime with an empty line after each field, just like terminal/`.log`.
- `test_json_success_payload_includes_warning_and_skipped_pairs()`: regression check that json success payload includes warning and skipped pairs.
- `test_json_failure_payload_contains_error_and_stderr()`: regression check that json failure payload contains error and stderr.
- `test_dry_run_mqtt_uses_nonretained_report_instead_of_real_success_signal()`: verifies dry-run success sends one non-retained JSON planning report and never the retained legacy success or Home Assistant availability payload.
- `test_dry_run_success_mail_is_clearly_marked_and_contains_report()`: verifies dry-run success email subject/body explicitly say no replication occurred and include the planning report.
- `test_error_mail_ignores_success_mail_switch()`: verifies a configured error email is still attempted when `SendMailOnSuccess` is false.
- `test_mqtt_failure_status_ignores_success_mqtt_switch()`: verifies configured JSON MQTT failure publishing still runs when `SendMQTTOnSuccess` is false.
- `test_dry_run_failure_mqtt_is_marked_as_dry_run()`: verifies the failure helper forwards dry-run state into MQTT JSON even when success MQTT is disabled.
- `test_dry_run_failure_mail_is_marked_as_dry_run()`: verifies the failure helper forwards dry-run state/planned-count into error mail even when success mail is disabled.
- `test_mqtt_error_output_is_bounded_from_the_end()`: regression check that mqtt error output is bounded from the end.

### `tests/test_syncoid_runner.py`

- `SyncoidRunnerTests`: groups the tests and their shared setup for this module.
- `test_pv_amount_to_bytes_handles_binary_decimal_and_comma_decimal()`: verifies transfer progress parsing accepts binary/decimal unit spellings and both period/comma decimals.
- `test_transfer_counter_sums_maximum_progress_per_syncoid_stream()`: verifies repeated progress refreshes are not double-counted and multiple send streams are summed.
- `test_transfer_counter_marks_started_stream_without_pv_bytes_incomplete()`: verifies a started stream with no usable `pv` counter marks measurement incomplete.
- `test_build_command_preserves_dataset_spaces_and_extra_args()`: regression check that build command preserves dataset spaces and extra args.
- `test_build_command_rejects_missing_placeholders()`: regression check that build command rejects missing placeholders.
- `test_send_secret_refuses_when_expected_noecho_never_activates()`: regression check that send secret refuses when expected noecho never activates.
- `Child`: local fake Pexpect child used to verify secret/no-echo safety without starting a real SSH process.
- `__init__()`: initializes the small test helper object/handler.
- `waitnoecho()`: simulates whether a fake child disabled terminal echo.
- `sendline()`: records whether the secret helper attempted to send data.
- `test_extract_ssh_key_path_supports_both_forms_and_last_value()`: regression check that extract ssh key path supports both forms and last value.
- `test_private_agent_disabled_yields_none()`: regression check that private agent disabled yields none.
- `run_fake()`: runs a temporary fake Syncoid executable through the real Pexpect replication path.
- `test_openssh_permanently_added_known_host_warning_is_nonfatal()`: verifies the general ignore policy includes OpenSSH known-hosts warnings.
- `test_missing_dataset_exit_two_is_recorded_and_list_continues()`: verifies documented `dataset does not exist` output with Syncoid exit `2` records the failed pair and still executes the next configured pair when `ContinueOnMissingDataset` is explicitly enabled.
- `test_missing_dataset_stops_list_by_default_but_still_records_failure()`: verifies the default disabled policy records the missing-data pair but does not execute the later configured pair.
- `test_missing_pool_exit_two_is_recorded()`: verifies `cannot open 'pool': no such pool` uses the same deferred failure path.
- `test_missing_pool_import_message_is_recorded()`: verifies OpenZFS's `cannot import 'pool': no such pool available` form is recognized by the same missing-pool path.
- `test_skipping_dataset_warnings_are_ignored()`: verifies a generic skip warning is ignored; only the exact disappeared-dataset report is deferred as missing data.
- `test_missing_dataset_text_does_not_mask_unrelated_exit_code()`: verifies a later unrelated Syncoid exit code remains immediately fatal instead of being converted to deferred code `8`.
- `test_out_of_space_on_resumed_receive_stops_hung_attempt_without_retry()`: reproduces a hanging resumed receive with `mbuffer` warning and pv carriage-return progress; verifies prompt fatal code `12`, no Broken Pipe retry, and no later dataset even when continuation is enabled.
- `test_out_of_space_stops_pipeline_subprocess_in_same_session()`: verifies a child pipeline process in Syncoid's own session is stopped before it can perform a delayed action.
- `test_out_of_space_line_variants_fail_and_unrelated_warnings_do_not()`: verifies supported complete receive/create/write ENOSPC formats, rejects warning/debug/explanatory lines.
- `test_out_of_space_split_into_chunks_or_without_final_newline()`: verifies chunked diagnostics and EOF without a newline still produce fatal code `12`.
- `test_missing_destroy_message_does_not_mask_unrelated_nonzero_exit()`: regression check that missing destroy message does not mask unrelated nonzero exit.
- `test_missing_destroy_message_is_nonfatal_when_syncoid_exits_zero()`: regression check that missing destroy message is nonfatal when syncoid exits zero.
- `test_generic_warnings_are_ignored()`: verifies supported warning labels, case, and indentation do not cause failure.
- `test_repeated_normal_sending_progress_is_not_mistaken_for_a_loop()`: regression check that repeated normal sending progress is not mistaken for a loop.
- `test_run_replications_collects_actual_pv_bytes_across_streams()`: verifies the run-level summary accumulates actual byte counters from multiple Syncoid streams.
- `test_exact_resume_unavailable_warning_remains_nonfatal()`: regression check that exact resume unavailable warning remains nonfatal.
- `test_benign_password_word_in_output_does_not_trigger_secret_prompt()`: regression check that benign password word in output does not trigger secret prompt.
- `test_benign_warnings_word_is_not_treated_as_warn_line()`: regression check that benign warnings word is not treated as warn line.
- `test_actual_passphrase_prompt_with_password_disabled_fails_code_5()`: regression check that actual passphrase prompt with password disabled fails code 5.
- `test_typical_openssh_password_prompt_with_password_disabled_fails_code_5()`: regression check that typical openssh password prompt with password disabled fails code 5.
- `test_password_prompt_with_password_disabled_fails_code_5()`: regression check that password prompt with password disabled fails code 5.
- `test_broken_pipe_disabled_preserves_real_nonzero_exit()`: regression check that broken pipe disabled preserves real nonzero exit.
- `test_broken_pipe_exhaustion_stops_list_after_configured_retries()`: verifies the configured retry count is honored and exhaustion raises code 2 before later pairs start.
- `test_repeated_host_key_prompt_fails_code_9()`: regression check that repeated host key prompt fails code 9.

- `test_main_missing_dataset_continues_list_then_reports_failure_code_8()`: end-to-end check that `main()` continues later pairs only when the option is enabled, skips the success stage, forwards the completed missing-data summary to MQTT/mail failure handling, and returns exit code `8`.
- `test_main_missing_dataset_stops_list_by_default_and_reports_failure_code_8()`: end-to-end check that omitted/false continuation stops before the next pair but still forwards the recorded failure to MQTT/mail handling and returns exit code `8`.
- `test_resumed_receive_out_of_space_reports_failure_mail_and_mqtt_even_with_success_off()`: end-to-end fake-process failure verifies exit `12`, no next dataset or system action, correct non-retained JSON, explicit diagnostic in mail body/subject, and reporting despite disabled success notices.
- `test_json_failure_payload_lists_missing_dataset_failures()`: verifies MQTT JSON failure status contains structured source/destination/reason entries for missing-data failures.
- `test_missing_dataset_failure_mail_lists_failed_pair_and_reason()`: verifies the dedicated missing-data failure email names the affected pair, includes the matched ZFS reason, and states exit code `8`.

### `tests/test_packaging.py`

- `PackagingTests`: groups static regression checks for the standalone build recipe.
- `test_spec_builds_onefile_syncerate_and_collects_runtime_packages()`: verifies the spec builds a one-file `Syncerate` executable and explicitly collects Pexpect plus dynamically imported Paho MQTT modules.
- `test_build_requirements_pin_packager_and_runtime_dependencies()`: verifies the documented build inputs stay pinned.
- `test_build_script_cleans_generated_output_and_verifies_executable()`: verifies the build wrapper keeps strict shell failure handling, cleans generated output, invokes the spec, and validates the frozen CLI/version.
- `test_build_script_publishes_only_syncerate_and_readme_into_clean_dist()`: exercises the wrapper with a fake PyInstaller frontend, pre-existing stale `dist/` content, and an extra staging artifact; verifies the final `dist/` contains exactly `README.md` and executable `Syncerate`, validates the required README text, and confirms `.build/` is removed.

### `tests/test_system_actions.py`

- `ListHandler`: groups the tests and their shared setup for this module.
- `__init__()`: initializes the small test helper object/handler.
- `emit()`: collects one logging record for assertions.
- `SystemActionTests`: groups the tests and their shared setup for this module.
- `setUp()`: creates isolated per-test logging state.
- `test_disabled_action_returns_without_running_shell()`: regression check that disabled action returns without running shell.
- `test_nonzero_action_is_logged_but_does_not_raise()`: regression check that nonzero action is logged but does not raise.
- `test_mail_enabled_preserves_two_minute_delay()`: regression check that mail enabled preserves two minute delay.



### Notification test helpers and delivery checks

- `NotificationTests.setUp()`: installs a temporary in-memory Paho module with a mocked `publish.multiple` and registers cleanup. This lets tests inspect the real publisher's payload, routing, and retain settings without network access or the optional MQTT dependency.
- `NotificationTests.mqtt_config(**overrides)`: builds valid broker/topic settings around the shared `make_config()` helper so tests exercise realistic routing without duplicating application configuration logic.
- `test_error_publish_routing_ignores_success_switch()`: checks both switch values across legacy-only, JSON-only, and combined MQTT. Confirms exactly one failure event, the expected topic, error details, QoS 0, and retain disabled.
- `test_success_switches_are_independent_for_success_and_warning()`: checks every mail/MQTT success-switch combination for ordinary success and an externally supplied compatibility Broken Pipe warning summary. Verifies existing retained success/HA payloads and non-retained JSON behavior.
- `test_default_success_switches_send_enabled_channels()`: confirms enabled mail/MQTT send success messages when switch fields retain their default true values.
- `test_disabled_channels_remain_silent_on_success_and_failure()`: confirms true success switches do not activate disabled master channels or error reporting.
- `test_mqtt_errors_and_unavailable_config_do_not_republish()`: verifies the existing no-config and MQTT-recursion guards.
- `test_main_failure_still_sends_mail_when_error_mqtt_fails()`: runs the application error boundary with mocked replication and broker failures. Confirms one attempted MQTT error report, subsequent error email despite both success switches being false, and preservation of the original replication exit code.

The `tests/test_config.py` Boolean checks exercise `DryRun`, `ContinueOnMissingDataset`, and both success switches with true/false, yes/no, on/off, numeric, and mixed-case spellings; invalid values must fail startup validation.


### Warning/resume regression checks

- `test_continue_without_resume_defaults_true_and_requires_toml_boolean()`: verifies default continuation, native TOML Boolean values, and rejection of quoted or other invalid values before runtime.
- `test_resume_unavailable_can_stop_or_continue()`: checks source, target, and combined-machine warnings with both policies; verifies the warning is registered and the stop policy raises code 4.
- `test_continue_without_resume_preserves_real_nonzero_exit()`: proves allowing missing resume support does not hide a later non-zero Syncoid exit.
- `test_warning_error_words_do_not_trigger_error_or_prompt_handlers()`: verifies warning bodies cannot trigger credential input, host-key answers, connection failures, missing-data recording, or Broken Pipe retries; ordinary warnings also produce no separate application warning logs.
- `test_warning_chunks_and_unterminated_warning_are_consumed()`: verifies a warning arriving in several writes remains ignored through EOF without a newline.
- `test_ignored_warnings_remain_in_raw_log_without_affecting_transfer_count()`: verifies raw `.out` retains warnings while a transfer-like warning does not create a false transfer or incomplete measurement.
- `test_resume_warning_chunks_are_checked_at_eof()`: verifies unavailable resume support is still detected when its warning arrives in chunks and ends at EOF.
- `test_nonwarning_errors_after_warning_still_fail()`: checks authentication and connection error codes after an ignored warning line.
- `test_ignored_warning_preserves_exit_and_signal_failures()`: verifies actual non-zero and signal-derived exit codes remain failures after a warning.
- `test_runtime_missing_dataset_warning_records_failure_on_zero_or_two()`: verifies the exact runtime disappeared-dataset warning creates a deferred failure even when Syncoid exits zero.
- `test_nonwarning_missing_dataset_after_warning_is_still_recorded()`: verifies a separate missing-data error retains deferred failure handling after a warning.
- `test_reset_warning_preserves_nonwarning_broken_pipe_recovery()`: verifies silent reset bookkeeping protects Syncoid's recovery-related Broken Pipe from ordinary retry handling.
- `test_fresh_send_restores_nonwarning_broken_pipe_retry_handling()`: verifies a fresh send clears recovery state so a later Broken Pipe follows retry/fatal-exhaustion handling.

`SyncoidRunnerTests.run_fake()` accepts an optional logger so log-capture assertions retain their handlers while fake processes exercise the real Pexpect monitor.

- `test_resume_required_stops_list_and_uses_error_notifications()`: runs a fake two-pair job through `main()` with continuation disabled. Verifies code 4, termination before the child/later pair writes its marker, no successful-run actions, and dispatch through both error-notification handlers despite disabled success switches.


### Runtime missing-data classification and source evidence

- `_SYNCOID_MISSING_DATASET_EXIT_CODES`: permits deferred handling for exits 0, 1, and 2 only when the attempt also contains recognized missing-data evidence. Syncoid's recursive disappeared-source path can leave exit zero; initial/property-query and transfer paths use 1 or 2. Other real exits/signals remain fatal unless Syncerate itself deliberately terminated an already-confirmed missing-data attempt after the cleanup deadline.
- `_MISSING_DATASET_FINISH_TIMEOUT_SECONDS = 5.0`: fixed safety deadline after a definitive non-warning missing dataset/pool diagnostic. It gives Syncoid time to unwind normally but prevents a stuck zfs send/receive, mbuffer, or SSH pipeline from blocking all later pairs. It is deliberately internal rather than a user config option so the continue-on-missing-data safety rule is deterministic.
- `_ZFS_NAME`: matches a quoted dataset/pool name, excluding `@` and `#` so missing snapshots/bookmarks cannot activate the dataset/pool exception.
- `_ZFS_MISSING_DATASET_OR_POOL_TEXT`: defines bounded complete English diagnostic shapes, including optional Syncoid critical/property-query wrappers. It recognizes missing datasets/pools on open/import, missing parents/pools on create, and explicit missing receive destinations. It intentionally excludes generic “no datasets found”, debug output, and arbitrary missing-text fragments.
- `_ZFS_MISSING_DATASET_OR_POOL_RE`: applies the same expression to complete lines remaining at EOF; the live Pexpect matcher requires a physical line ending to avoid accepting an unfinished prefix of a different message.
- `_SYNCOID_MISSING_DATASET_WARNING_RE`: full-matches the exact disappeared-dataset skip report, accepting current `WARNING` and compatible `WARN` labels. It is the narrowly scoped missing-data exception to ignoring ordinary warnings.
- `_SYNCOID_NO_MATCHING_SNAPSHOTS_TEXT` / `_SYNCOID_NO_MATCHING_SNAPSHOTS_RE` / `_SYNCOID_NO_MATCHING_SNAPSHOTS_EXIT_CODE` (0.4.61): the complete `Target <name> exists but has no snapshots matching with <name>!` line, with optional leading whitespace and optional `CRITICAL ERROR:` prefix; names may contain spaces. Checked against Syncoid [2.2.0](https://github.com/jimsalterjrs/sanoid/blob/v2.2.0/syncoid) and [2.3.0](https://github.com/jimsalterjrs/sanoid/blob/v2.3.0/syncoid) source, and reproduced with the Debian/Ubuntu `sanoid 2.3.0-1` package. Both versions set exit status `2` for this refusal.
- `no_matching_snapshots_message(text)`: strips the optional `CRITICAL ERROR:` prefix and surrounding whitespace, so reports show the same sentence for both Syncoid versions.

Verified against [Syncoid revision d39b51a](https://github.com/jimsalterjrs/sanoid/blob/d39b51a013081e86bb26a6859866c34d98c39ea3/syncoid) (`syncdataset`, `getzfsvalue`, `writelog`, and transfer result handling), plus [OpenZFS dataset operations](https://github.com/openzfs/zfs/blob/1f380a4f34da6068d22960807f53cda68a356add/lib/libzfs/libzfs_dataset.c), [pool operations](https://github.com/openzfs/zfs/blob/1f380a4f34da6068d22960807f53cda68a356add/lib/libzfs/libzfs_pool.c), [error descriptions](https://github.com/openzfs/zfs/blob/1f380a4f34da6068d22960807f53cda68a356add/lib/libzfs/libzfs_util.c), and [receive operations](https://github.com/openzfs/zfs/blob/1f380a4f34da6068d22960807f53cda68a356add/lib/libzfs/libzfs_sendrecv.c). Source matching is based on English diagnostics; unrecognized/localized output falls back to normal process-exit handling.

### Preflight/runtime boundary regression checks

- `test_preflight_mismatch_stops_before_any_replication()`: checks mismatching final names after an initially valid pair, unequal list lengths, and trailing slashes. Confirms code 1 before credential resolution or replication and dispatch to the error-notification boundary.
- `test_upstream_missing_data_messages_continue_to_next_pair()`: exercises source/pool, property wrapper, destination parent, incremental/new-filesystem receive, and disappeared-child reports using local fake processes. Verifies the next pair actually executes and the complete reason is recorded.
- `test_real_receive_missing_parent_output_is_copied_to_err_and_list_continues()`: reproduces the real-world receive failure shape with a transfer heading, `mbuffer` warning, CR-updated progress, missing destination parent, and receive failure. Verifies all useful diagnostics are copied into `.err` and the later pair executes.
- `test_stuck_missing_dataset_attempt_is_stopped_then_list_continues()`: reproduces a child that prints a definitive missing-dataset error and then hangs. Patches the internal timeout short for the test, verifies only that child is terminated, and proves the next dataset still runs.
- `test_only_specific_missing_data_messages_allow_continuation()`: rejects generic skips/no-datasets reports, snapshot/bookmark names, unrelated receive failures, debug echoes, arbitrary warning bodies, and extended text that only begins like a matching diagnostic.
- `test_missing_data_message_is_complete_across_chunks_and_eof()`: verifies complete capture and classification of a split, unterminated error line.
- `test_missing_data_does_not_hide_authentication_or_unrelated_exit()`: verifies authentication failures and exit 42 remain fatal after a missing-data report.
- `test_missing_data_precedes_secondary_broken_pipe()`: verifies a Broken Pipe after confirmed missing-data evidence waits for final status instead of activating retries.
- `test_completed_missing_data_run_sends_actual_error_mail_and_mqtt()`: executes three fake pairs through the real app/runner, including two missing-data failures and a later success. Captures actual generated email and MQTT JSON, verifying exit 8, both failed pairs, error delivery with success switches false, and no system action.

## `tests/test_transfer_progress.py`

`TransferProgressTests` verifies the new monitoring behavior with no ZFS data:

- `test_user_output_chunked_with_comma_decimal_and_over_estimate`: feeds the supplied heading and progress one character at a time with CR/LF boundaries; confirms Syncoid's binary estimate, comma decimals, speed, 101.21% and unchanged measured total.
- `test_estimate_units_follow_syncoid_binary_scaling`: checks B/KB/MB/GB/TB/GiB estimates and unknown counters before the first observation.
- `test_missing_or_zero_estimate_and_missing_rate_stay_unknown`: verifies resumed/no-heading measurements, decimal pv units, unavailable rate and safe null percentages.
- `test_new_recursive_stream_resets_values_and_sums_each_counter_once`: resets stale stream data, checks recursive heading identity, repeated counters and EOF without a line ending.
- `test_warning_or_debug_heading_does_not_reset_real_stream`: prevents explanatory warnings/debug lines from creating false streams or estimates.
- `test_instrumentation_exception_cannot_break_transfer_accounting`: confirms callback exceptions are contained once and actual byte accounting still completes.
- `test_progress_is_cached_until_heartbeat_and_reset_for_next_pair`: confirms no per-output network publication, real observation timestamps, retained failure measurements without forcing 100%, and next-pair reset.
- `test_discovery_uses_existing_status_topic_and_unknown_safe_templates`: validates four new sensor definitions, units, expiry, status topic and full-heading attributes.
- `test_real_child_requires_heartbeat_ack_before_it_can_finish`: an actual child writes progress and waits for a heartbeat-triggered acknowledgement file; catches the old wait-until-EOF behavior while verifying exact final accounting and non-retained live status. Its nested `AckClient.publish` extends the existing fake client to acknowledge only an observed >100% heartbeat.
- `test_retry_starts_with_unknown_measurements_instead_of_old_estimate`: exercises a real Broken Pipe retry, requiring two independent resets, an unknown resumed estimate and measured retry bytes summed once.

The existing CLI-help test normalizes whitespace before checking documented
phrases, so argparse terminal-width wrapping does not cause false failures.


## Additional nested functions and command details

- `LiveBackupMonitor.stop.disconnect_background()` (`syncerate/live_status.py`): disconnects and stops the Paho network loop on a daemon worker, allowing a brief QoS1 flush after completion. Keeping this on a bounded background worker prevents broker shutdown from holding up Syncerate.
- `build_mqtt_status_payload.as_dict(comparison)` (`syncerate/notifications.py`): converts a dataset comparison into JSON fields for the matching/mismatching lists, reusing one shape so both lists retain line numbers, endpoints and reasons.
- `LiveStatusTests.test_background_paho_client_start_publishes_discovery_then_live_state.ConnectedClient.username_pw_set()`: captures credentials for assertions without authenticating to a real broker.
- The same `ConnectedClient.reconnect_delay_set()`: records retry bounds to check background-client configuration.
- The same `ConnectedClient.connect_async()`: records host, port and keepalive to verify live-only transport setup.
- The same `ConnectedClient.loop_start()`: invokes a successful connect callback synchronously so Discovery/start-event ordering can be tested without timing-dependent network I/O.
- `LiveStatusTests.test_duplicate_event_never_writes_live_or_last_result.fake_single()`: captures the rejection publisher's topic/payload, proving it only publishes a non-retained event.
- `BackupLockTests.test_duplicate_main_emits_failure_mail_and_nonretained_mqtt_without_touching_original_logs.fake_mail()`: captures mail content/attachments and returns acceptance, proving a rejected launch reports failure while leaving owner logs intact.
- The same test's `fake_mqtt()`: records failure-publish arguments so the test can assert exit 13 and failure routing despite disabled success notifications.
- `BackupLockTests.test_owner_keeps_lock_until_success_reporting_finishes.while_reporting()` and `test_owner_keeps_lock_until_failure_reporting_finishes.while_reporting()`: attempt reacquisition while each reporting callback runs. Both require a conflict, proving the owner retains the lock until its reporting is complete.

`parse_arguments()` also explains dry-run log/live-MQTT side effects and the limits of local planning in help. It still exposes only `--conf/-c`, `--dry-run`, `--help/-h`, and `--version`; argument parsing and runtime policies are unchanged. The README command table explains the build, installation, diagnostics and example ZFS/system commands. `cleanup_generated_build_dirs()` in the build script removes `.build/` through its EXIT trap, preventing staged build files from entering the delivery folder.

`VERSIONING.md` remains the sole canonical version ledger, including the complete inherited history. Internal verification records (formerly `VERIFICATION.md` and `PACKAGE_MANIFEST.json`) are no longer distributed; `.gitignore` excludes them and similar audit/verification reports so they cannot be committed by accident.


## Paho 1.x and 2.x compatibility

`LiveBackupMonitor.start()` checks for `mqtt.CallbackAPIVersion`. It constructs a keyword-only `client_id` options dictionary, adding `callback_api_version=VERSION2` only when the library exposes the enum. This preserves the Paho 1.x constructor and selects the non-deprecated native API on 2.x, including 2.0 where the callback selector is required. Constructor/import failures still use the existing best-effort monitor failure path, without retrying an unrelated failure as a different API.

`LiveBackupMonitor._on_connect(client, userdata, flags, reason_code, properties=None)` accepts the 1.x MQTT 3 four-argument callback and the 2.x API v2 five-argument callback. Comparing the return/reason code to zero is valid for both. Successful connections refresh Discovery, live state and any retained last result; only the first connection emits the optional started event. Refusal still logs a warning and publishes nothing.

`LiveBackupMonitor._on_disconnect(client, userdata, disconnect_flags, reason_code=None, properties=None)` accepts both the old three-argument and new five-argument disconnect callbacks. The legacy rc occupies the third slot; no flags or reason are interpreted, so both paths simply clear connectivity and allow the existing reconnect behavior.

`send_mqtt_messages()` continues to use `paho.mqtt.publish.multiple()` for legacy retained success, HA availability, JSON success/failure and dry-run results. `send_mqtt_failure_status()` delegates to it while preserving the original error and success-switch independence. `publish_duplicate_event.attempt()` continues to use `publish.single()` for the non-retained QoS1 rejection event. Both helper APIs own the callbacks required by their installed library version; no custom compatibility wrapper, duplicate client module or version-specific kwargs are added to those publishers. Authentication, MQTT 3.1.1 defaults, topics, QoS/retain and failure policies are unchanged.

The standalone spec still collects the whole `paho.mqtt` package. `requirements-build.txt` keeps Paho 2.1.0 pinned for reproducible standalone builds; this pin does not restrict Python-source users to that major version.

## `tests/test_mqtt_compatibility.py`

These checks run against each selected real Paho installation. The loopback fixture implements only the MQTT packets needed by the tests, never general broker routing or a production service. All listeners bind 127.0.0.1 with an ephemeral port and are cleaned up by unittest. Network tests skip only when optional Paho is absent; denied localhost access is a test error requiring an environment that permits sockets.

- `wait_until()`: Bound asynchronous assertions so a failed MQTT callback cannot hang tests.
- `CallbackCompatibilityTests.test_legacy_constructor_and_callbacks_publish_without_v2_enum()`: Reject v2-only kwargs and invoke exactly the Paho 1.x callbacks.
- `CallbackCompatibilityTests.test_legacy_constructor_and_callbacks_publish_without_v2_enum.LegacyClient.__init__()`: Initialize the strict legacy fake with only client_id accepted, catching accidental 2.x-only constructor kwargs.
- `CallbackCompatibilityTests.test_legacy_constructor_and_callbacks_publish_without_v2_enum.LegacyClient.reconnect_delay_set()`: Accept the shared reconnect configuration without network I/O so startup can continue.
- `CallbackCompatibilityTests.test_legacy_constructor_and_callbacks_publish_without_v2_enum.LegacyClient.connect_async()`: Accept shared connection arguments without opening a real socket in the constructor regression.
- `CallbackCompatibilityTests.test_legacy_constructor_and_callbacks_publish_without_v2_enum.LegacyClient.loop_start()`: Invoke the exact four-argument legacy connect callback to prove startup publishes Discovery.
- `CallbackCompatibilityTests.test_legacy_constructor_and_callbacks_publish_without_v2_enum.LegacyClient.disconnect()`: Invoke the exact three-argument legacy disconnect callback and record teardown for assertions.
- `CallbackCompatibilityTests.test_connect_refusal_and_disconnect_accept_both_callback_apis()`: Refusal publishes nothing; both disconnect signatures clear connectivity.
- `CallbackCompatibilityTests.test_constructor_failure_is_not_retried_as_legacy()`: Unrelated constructor failure stays best-effort, without a legacy retry.
- `PacketBroker.__init__()`: Create the isolated recorder, lock, handler and loopback listener needed to exercise actual installed Paho code.
- `PacketBroker.__init__.Handler.read_exact()`: Read a complete frame fragment, raising EOFError on peer closure.
- `PacketBroker.__init__.Handler.handle()`: Record publications and send real CONNACK/PUBACK/PINGRESP packets.
- `PacketBroker.__init__.Server`: threading TCP server subclass with daemon threads and address reuse, so the loopback fixture never blocks test shutdown.
- `PacketBroker.drop_clients()`: Force socket loss so the actual Paho client must reconnect.
- `PacketBroker.snapshot()`: Copy received messages under the fixture lock for asynchronous assertions.
- `PacketBroker.close()`: Close listener and clients, and join the owned listener thread.
- `RealPahoCompatibilityTests.setUp()`: Use the installed Paho package against an isolated loopback fixture.
- `RealPahoCompatibilityTests.test_all_completion_failure_and_dry_run_routes()`: Verify real helper payloads, auth, topics, QoS and retain across all modes.
- `RealPahoCompatibilityTests.test_live_discovery_heartbeat_reconnect_and_last_result()`: Check actual callbacks, measurements, reconnect, events and retained result.
- `RealPahoCompatibilityTests.test_duplicate_rejection_uses_single_helper_without_owner_topics()`: Verify publish.single sends a non-retained event without owner updates.

The compatibility-only unittest command runs this module without invoking ZFS, SSH, mail or SystemAction. The full unittest discovery command includes these six new regressions alongside the original 186 checks. Upstream API details were checked against [Paho migration docs](https://eclipse.dev/paho/files/paho.mqtt.python/html/migrations.html), [current helpers](https://eclipse.dev/paho/files/paho.mqtt.python/html/helpers.html), and the [1.6.1 publisher source](https://github.com/eclipse-paho/paho.mqtt.python/blob/v1.6.1/src/paho/mqtt/publish.py).
