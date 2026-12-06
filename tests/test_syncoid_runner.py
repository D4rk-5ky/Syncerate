import logging
import shlex
import time
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from syncerate.errors import (
    EXIT_DATASET_MISSING,
    EXIT_OUT_OF_SPACE,
    EXIT_PASSWORD_DENIED,
    EXIT_REPEATED_PATTERN,
    EXIT_WARNING,
    SyncerateError,
)
from syncerate.models import DatasetPair
from syncerate.logging_setup import create_run_context
from syncerate.syncoid_runner import (
    TransferByteCounter,
    build_syncoid_command,
    extract_ssh_key_path,
    pv_amount_to_bytes,
    private_ssh_agent,
    run_replications,
    send_secret,
)
from tests.helpers import make_config, make_logger, no_logging_context, write_executable


class SyncoidRunnerTests(unittest.TestCase):
    def test_pv_amount_to_bytes_handles_binary_decimal_and_comma_decimal(self):
        self.assertEqual(pv_amount_to_bytes("64.0", "KiB"), 64 * 1024)
        self.assertEqual(pv_amount_to_bytes("1,5", "GiB"), round(1.5 * 1024**3))
        self.assertEqual(pv_amount_to_bytes("2.5", "GB"), 2_500_000_000)

    def test_transfer_counter_sums_maximum_progress_per_syncoid_stream(self):
        counter = TransferByteCounter()
        counter.feed(
            "INFO: Sending oldest full snapshot pool/a@snap (~ 1 MB) to new target filesystem:\r\n"
            "64.0KiB 0:00:00 [1.0MiB/s] [==> ] 6%\r"
            "1.00MiB 0:00:01 [1.0MiB/s] [====] 100%\r\n"
            "INFO: Updating new target filesystem with incremental pool/a@old ... new (~ 2 MB):\r\n"
            "512KiB 0:00:00 [2.0MiB/s] [=> ] 25%\r"
            "1,50MiB 0:00:01 [2.0MiB/s] [====] 100%\r\n"
        )
        transferred_bytes, complete = counter.finish()
        self.assertTrue(complete)
        self.assertEqual(transferred_bytes, round(2.5 * 1024**2))

    def test_transfer_counter_marks_started_stream_without_pv_bytes_incomplete(self):
        counter = TransferByteCounter()
        counter.feed(
            "INFO: Sending incremental pool/a@s1 ... s2 (~ 1 MB):\r\n"
            "transfer output without pv byte counter\r\n"
        )
        transferred_bytes, complete = counter.finish()
        self.assertEqual(transferred_bytes, 0)
        self.assertFalse(complete)

    def test_build_command_preserves_dataset_spaces_and_extra_args(self):
        command = build_syncoid_command(
            "syncoid remote:SourceDataSet DestDataSet --compress none",
            "pool/Data Set",
            "backup/Data Set",
            ["--identifier", "nightly backup"],
        )
        self.assertEqual(command[0], "syncoid")
        self.assertIn("remote:pool/Data Set", command)
        self.assertIn("backup/Data Set", command)
        self.assertEqual(command[-2:], ["--identifier", "nightly backup"])

    def test_build_command_rejects_missing_placeholders(self):
        with self.assertRaises(ValueError):
            build_syncoid_command("syncoid pool/a pool/b", "pool/a", "pool/b")

    def test_send_secret_refuses_when_expected_noecho_never_activates(self):
        class Child:
            def __init__(self):
                self.logfile = "attached"
                self.sent = []

            def waitnoecho(self, timeout):
                self.timeout = timeout
                return False

            def sendline(self, value):
                self.sent.append(value)

        child = Child()
        output_handle = object()
        child.logfile = output_handle

        with self.assertRaises(SyncerateError) as caught:
            send_secret(child, "secret", output_handle, True)

        self.assertEqual(caught.exception.exit_code, EXIT_PASSWORD_DENIED)
        self.assertEqual(child.sent, [])
        self.assertIs(child.logfile, output_handle)

    def test_extract_ssh_key_path_supports_both_forms_and_last_value(self):
        self.assertEqual(
            extract_ssh_key_path(
                "syncoid SourceDataSet DestDataSet --sshkey first --sshkey=second"
            ),
            "second",
        )

    def test_private_agent_disabled_yields_none(self):
        cfg = make_config(use_ssh_agent=False)
        with private_ssh_agent(cfg, None, make_logger("agent-disabled")) as session:
            self.assertIsNone(session)

    def run_fake(self, body: str, *, command_prefix: str = "", logger=None, **config_overrides):
        with tempfile.TemporaryDirectory() as td:
            script = write_executable(Path(td) / "fake_syncoid.py", body)
            template = (
                f"{shlex.quote(script)} {command_prefix} SourceDataSet DestDataSet"
            ).strip()
            cfg = make_config(syncoid_command=template, **config_overrides)
            return run_replications(
                cfg,
                no_logging_context(),
                [DatasetPair("pool/data", "backup/data", ())],
                None,
                logger if logger is not None else make_logger("fake-run"),
            )

    def test_out_of_space_on_resumed_receive_stops_hung_attempt_without_retry(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            counter = td_path / "attempts"
            later = td_path / "later-ran"
            script = write_executable(
                td_path / "fake.py",
                "import pathlib, sys, time\n"
                f"counter = pathlib.Path({str(counter)!r})\n"
                f"later = pathlib.Path({str(later)!r})\n"
                "if sys.argv[1] == 'pool/later':\n"
                "    later.write_text('yes')\n"
                "else:\n"
                "    counter.write_text(counter.read_text() + 'x' if counter.exists() else 'x')\n"
                "    print('INFO: Resuming interrupted zfs send/receive from remote:pool/data to backup/data', flush=True)\n"
                "    print('mbuffer: warning: HOME environment variable not set - unable to find defaults file', flush=True)\n"
                "    print('720  B 0:00:01 [ 688  B/s] [> ] 1% ETA 0:01:04', end='\\r', flush=True)\n"
                "    print('cannot receive resume stream: out of space', flush=True)\n"
                "    print('720  B 0:00:02 [0,00 B/s] [> ] 1%', flush=True)\n"
                "    time.sleep(30)\n",
            )
            cfg = make_config(
                syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet",
                retry_broken_pipe=True,
                broken_pipe_retry_count=2,
                broken_pipe_retry_wait_seconds=0,
                continue_on_missing_dataset=True,
            )
            started = time.monotonic()
            with self.assertRaises(SyncerateError) as caught:
                run_replications(
                    cfg,
                    no_logging_context(),
                    [DatasetPair('pool/data', 'backup/data', ()),
                     DatasetPair('pool/later', 'backup/later', ())],
                    None,
                    make_logger('space-no-retry'),
                )
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertEqual(caught.exception.exit_code, EXIT_OUT_OF_SPACE)
            self.assertEqual(caught.exception.kind, 'known_child')
            self.assertIn('out of space', caught.exception.child_warning)
            self.assertEqual(counter.read_text(), 'x')
            self.assertFalse(later.exists())

    def test_failed_resume_retains_partial_dataset_statistics(self):
        from syncerate.models import ReplicationSummary
        with tempfile.TemporaryDirectory() as td:
            script = write_executable(
                Path(td) / "fake.py",
                "import sys, time\n"
                "if sys.argv[1] == 'pool/second':\n"
                "    print('cannot receive resume stream: out of space', flush=True)\n"
                "    time.sleep(30)\n",
            )
            cfg = make_config(syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet")
            pairs = [DatasetPair(f"pool/{name}", f"backup/{name}", ())
                     for name in ("first", "second", "unattempted")]
            summary = ReplicationSummary(total_datasets=len(pairs))
            with self.assertRaises(SyncerateError) as caught:
                run_replications(cfg, no_logging_context(), pairs, None,
                                 make_logger("partial-space-statistics"), summary=summary)
            self.assertEqual(caught.exception.exit_code, EXIT_OUT_OF_SPACE)
            self.assertEqual(summary.total_datasets, 3)
            self.assertEqual(summary.attempted_datasets, 2)
            self.assertEqual(summary.completed_datasets, 1)
            self.assertEqual(summary.failed_datasets, 1)

    def test_out_of_space_stops_pipeline_subprocess_in_same_session(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / 'pipeline-kept-running'
            script = write_executable(
                Path(td) / 'fake.py',
                'import subprocess, sys, time\n'
                'subprocess.Popen([sys.executable, "-c", '
                f'"import time; from pathlib import Path; time.sleep(1.0); Path({str(marker)!r}).touch()"' 
                '])\n'
                "print('cannot receive resume stream: out of space', flush=True)\n"
                'time.sleep(30)\n',
            )
            cfg = make_config(
                syncoid_command=f'{shlex.quote(script)} SourceDataSet DestDataSet',
            )
            with self.assertRaises(SyncerateError) as caught:
                run_replications(
                    cfg, no_logging_context(),
                    [DatasetPair('pool/data', 'backup/data', ())],
                    None, make_logger('space-child-group'),
                )
            self.assertEqual(caught.exception.exit_code, EXIT_OUT_OF_SPACE)
            time.sleep(1.25)
            self.assertFalse(marker.exists(), 'Orphaned pipeline descendant continued after fatal receive failure')

    def test_out_of_space_line_variants_fail_and_unrelated_warnings_do_not(self):
        for message in (
            'cannot receive resume stream: out of space',
            'cannot receive incremental stream: out of space',
            'cannot receive new filesystem stream: out of space',
            'cannot receive: no space left on device',
            "cannot create 'backup/data': out of space",
            "cannot write to 'backup/data': No space left on device",
        ):
            with self.subTest(message=message):
                with self.assertRaises(SyncerateError) as caught:
                    self.run_fake(f"print({message!r}, flush=True)\n")
                self.assertEqual(caught.exception.exit_code, EXIT_OUT_OF_SPACE)
                self.assertIn(message, caught.exception.message)

        for harmless in (
            'WARNING: cannot receive resume stream: out of space',
            'DEBUG: cannot receive resume stream: out of space',
            'cannot receive resume stream: out of space in older logs',
            'out of space',
        ):
            with self.subTest(harmless=harmless):
                summary = self.run_fake(f"print({harmless!r}, flush=True)\n")
                self.assertFalse(summary.has_missing_dataset_failure)

    def test_out_of_space_split_into_chunks_or_without_final_newline(self):
        for final_newline in (True, False):
            with self.subTest(final_newline=final_newline):
                body = (
                    "import sys, time\n"
                    "for part in ('cannot receive resume ', 'stream: out ', 'of space'):\n"
                    "    sys.stdout.write(part); sys.stdout.flush(); time.sleep(0.02)\n"
                    + ("print('', flush=True)\n" if final_newline else "")
                )
                with self.assertRaises(SyncerateError) as caught:
                    self.run_fake(body)
                self.assertEqual(caught.exception.exit_code, EXIT_OUT_OF_SPACE)

    def test_missing_destroy_message_does_not_mask_unrelated_nonzero_exit(self):
        with self.assertRaises(SyncerateError) as cm:
            self.run_fake(
                "import sys\n"
                "print('could not find any snapshots to destroy; check snapshot names.', flush=True)\n"
                "print('unrelated fatal failure', flush=True)\n"
                "sys.exit(42)\n"
            )
        self.assertEqual(cm.exception.exit_code, 42)
        self.assertEqual(cm.exception.kind, "syncoid")

    def test_missing_destroy_message_is_nonfatal_when_syncoid_exits_zero(self):
        summary = self.run_fake(
            "print('could not find any snapshots to destroy; check snapshot names.', flush=True)\n"
        )
        self.assertFalse(summary.has_broken_pipe_warning)


    def test_openssh_permanently_added_known_host_warning_is_nonfatal(self):
        summary = self.run_fake(
            "print(\"Warning: Permanently added '192.0.2.10' (ED25519) to the list of known hosts.\", flush=True)\n"
        )
        self.assertFalse(summary.has_missing_dataset_failure)

    def test_missing_dataset_exit_two_is_recorded_and_list_continues(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "good-ran"
            script = write_executable(
                Path(td) / "fake_syncoid.py",
                "import pathlib, sys\n"
                f"marker = pathlib.Path({str(marker)!r})\n"
                "if sys.argv[1].endswith('/missing'):\n"
                "    print(\"CRITICAL ERROR: cannot open 'pool/missing': dataset does not exist\", flush=True)\n"
                "    sys.exit(2)\n"
                "marker.write_text('yes')\n",
            )
            cfg = make_config(
                syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet",
                continue_on_missing_dataset=True,
            )
            pairs = [
                DatasetPair("pool/missing", "backup/missing", ()),
                DatasetPair("pool/good", "backup/good", ()),
            ]
            summary = run_replications(
                cfg,
                no_logging_context(),
                pairs,
                None,
                make_logger("missing-continue"),
            )

            self.assertTrue(marker.exists())
            self.assertTrue(summary.has_missing_dataset_failure)
            self.assertEqual(len(summary.missing_dataset_failures), 1)
            failure = summary.missing_dataset_failures[0]
            self.assertEqual(failure.dataset_pair, pairs[0])
            self.assertIn("dataset does not exist", "\n".join(failure.messages))

    def test_missing_dataset_stops_list_by_default_but_still_records_failure(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "good-ran"
            script = write_executable(
                Path(td) / "fake_syncoid.py",
                "import pathlib, sys\n"
                f"marker = pathlib.Path({str(marker)!r})\n"
                "if sys.argv[1].endswith('/missing'):\n"
                "    print(\"cannot open 'pool/missing': dataset does not exist\", flush=True)\n"
                "    sys.exit(2)\n"
                "marker.write_text('yes')\n",
            )
            cfg = make_config(
                syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet"
            )
            pairs = [
                DatasetPair("pool/missing", "backup/missing", ()),
                DatasetPair("pool/good", "backup/good", ()),
            ]
            summary = run_replications(
                cfg,
                no_logging_context(),
                pairs,
                None,
                make_logger("missing-stop-default"),
            )

            self.assertFalse(marker.exists())
            self.assertTrue(summary.has_missing_dataset_failure)
            self.assertEqual(len(summary.missing_dataset_failures), 1)
            self.assertEqual(summary.missing_dataset_failures[0].dataset_pair, pairs[0])

    def test_missing_pool_exit_two_is_recorded(self):
        summary = self.run_fake(
            "import sys\n"
            "print(\"cannot open 'missingpool': no such pool\", flush=True)\n"
            "sys.exit(2)\n"
        )
        self.assertTrue(summary.has_missing_dataset_failure)
        self.assertIn(
            "no such pool",
            "\n".join(summary.missing_dataset_failures[0].messages),
        )


    def test_missing_pool_import_message_is_recorded(self):
        summary = self.run_fake(
            "import sys\n"
            "print(\"cannot import 'missingpool': no such pool available\", flush=True)\n"
            "sys.exit(2)\n"
        )
        self.assertTrue(summary.has_missing_dataset_failure)
        self.assertIn(
            "no such pool available",
            "\n".join(summary.missing_dataset_failures[0].messages),
        )

    def test_skipping_dataset_warnings_are_ignored(self):
        for warning in (
            "WARNING: Skipping dataset for another reason",
        ):
            with self.subTest(warning=warning):
                summary = self.run_fake(f"print({warning!r}, flush=True)\n")
                self.assertFalse(summary.has_missing_dataset_failure)

    def test_missing_dataset_text_does_not_mask_unrelated_exit_code(self):
        with self.assertRaises(SyncerateError) as caught:
            self.run_fake(
                "import sys\n"
                "print(\"cannot open 'pool/data': dataset does not exist\", flush=True)\n"
                "print('later unrelated fatal error', flush=True)\n"
                "sys.exit(42)\n"
            )
        self.assertEqual(caught.exception.exit_code, 42)
        self.assertEqual(caught.exception.kind, "syncoid")

    def test_generic_warnings_are_ignored(self):
        for prefix in ("WARN:", "WARNING:", "Warning:", "WARN ", "  warning:"):
            with self.subTest(prefix=prefix):
                summary = self.run_fake(f"print({prefix + ' synthetic warning'!r}, flush=True)\n")
                self.assertFalse(summary.has_missing_dataset_failure)
                self.assertFalse(summary.has_broken_pipe_warning)

    def test_repeated_normal_sending_progress_is_not_mistaken_for_a_loop(self):
        body = "for _ in range(8): print('INFO: Sending incremental', flush=True)\n"
        summary = self.run_fake(body)
        self.assertFalse(summary.has_broken_pipe_warning)

    def test_run_replications_collects_actual_pv_bytes_across_streams(self):
        summary = self.run_fake(
            "print('INFO: Sending oldest full snapshot pool/data@s1 (~ 1 MB) to new target filesystem:', flush=True)\n"
            "print('512KiB 0:00:00 [1.0MiB/s] [=> ] 50%', flush=True)\n"
            "print('1.00MiB 0:00:01 [1.0MiB/s] [====] 100%', flush=True)\n"
            "print('INFO: Updating new target filesystem with incremental pool/data@s1 ... s2 (~ 2 MB):', flush=True)\n"
            "print('1,50MiB 0:00:01 [2.0MiB/s] [====] 100%', flush=True)\n"
        )
        self.assertTrue(summary.transfer_measurement_complete)
        self.assertEqual(summary.transferred_bytes, round(2.5 * 1024**2))

    def test_exact_resume_unavailable_warning_remains_nonfatal(self):
        summary = self.run_fake(
            "print('WARN: ZFS resume feature not available on source and target machines - sync will continue without resume support.', flush=True)\n"
        )
        self.assertFalse(summary.has_broken_pipe_warning)

    def test_resume_unavailable_can_stop_or_continue(self):
        for label in ("WARN", "WARNING", "Warning"):
            for machine in ("source machine", "target machine", "source and target machines"):
                warning = f"{label}: ZFS resume feature not available on {machine} - sync will continue without resume support."
                with self.subTest(warning=warning):
                    body = f"print({warning!r}, flush=True)\n"
                    logger = make_logger("resume-warning-test")
                    with self.assertLogs(logger, level="WARNING") as logs:
                        self.run_fake(body, continue_without_resume=True, logger=logger)
                    self.assertTrue(any(warning in message for message in logs.output))
                    with self.assertRaises(SyncerateError) as caught:
                        self.run_fake(body + "import time; time.sleep(10)\n", continue_without_resume=False)
                    self.assertEqual(caught.exception.exit_code, EXIT_WARNING)
                    self.assertIn("ContinueWithoutResume", caught.exception.message)

    def test_continue_without_resume_preserves_real_nonzero_exit(self):
        with self.assertRaises(SyncerateError) as caught:
            self.run_fake(
                "import sys\n"
                "print('WARN: ZFS resume feature not available on target machine', flush=True)\n"
                "sys.exit(42)\n", continue_without_resume=True,
            )
        self.assertEqual(caught.exception.exit_code, 42)

    def test_warning_error_words_do_not_trigger_error_or_prompt_handlers(self):
        warnings = [
            "WARNING: Permission denied",
            "WARNING: Connection timed out",
            "WARNING: Connection refused",
            "WARN: Broken pipe",
            "WARNING: cannot open 'pool/data': dataset does not exist",
            "WARNING: Are you sure you want to continue connecting",
            "WARNING: Enter passphrase for key '/tmp/test':",
            "WARNING: user@example.test's password:",
            "WARN: zfs destroy failed: 256",
        ]
        body = "\n".join(f"print({line!r}, flush=True)" for line in warnings) + "\n"
        logger = make_logger("ignored-warning-test")
        with self.assertNoLogs(logger, level="WARNING"):
            summary = self.run_fake(body, retry_broken_pipe=True, logger=logger)
        self.assertFalse(summary.has_missing_dataset_failure)
        self.assertFalse(summary.has_broken_pipe_warning)

    def test_warning_chunks_and_unterminated_warning_are_consumed(self):
        summary = self.run_fake(
            "import sys, time\n"
            "for chunk in ('WARN', 'ING:', ' Permission denied; ', 'Broken pipe'):\n"
            "    sys.stdout.write(chunk); sys.stdout.flush(); time.sleep(0.03)\n",
            retry_broken_pipe=True,
        )
        self.assertFalse(summary.has_broken_pipe_warning)
        self.assertFalse(summary.has_missing_dataset_failure)

    def test_ignored_warnings_remain_in_raw_log_without_affecting_transfer_count(self):
        with tempfile.TemporaryDirectory() as td:
            warning = "WARNING: INFO: Sending full is only a diagnostic example"
            script = write_executable(Path(td) / "fake.py", f"print({warning!r}, flush=True)\n")
            cfg = make_config(
                syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet",
                log_destination=td + "/",
                continue_on_missing_dataset=True,
            )
            context = create_run_context(cfg)
            summary = run_replications(
                cfg, context, [DatasetPair("pool/data", "backup/data", ())],
                None, make_logger("raw-warning-log"),
            )
            self.assertIn(warning, Path(context.output_file).read_text())
            self.assertTrue(summary.transfer_measurement_complete)
            self.assertEqual(summary.transferred_bytes, 0)

    def test_resume_warning_chunks_are_checked_at_eof(self):
        with self.assertRaises(SyncerateError) as caught:
            self.run_fake(
                "import sys, time\n"
                "for chunk in ('WARN:', ' ZFS resume feature ', 'not available on source machine'):\n"
                "    sys.stdout.write(chunk); sys.stdout.flush(); time.sleep(0.03)\n",
                continue_without_resume=False,
            )
        self.assertEqual(caught.exception.exit_code, EXIT_WARNING)

    def test_nonwarning_errors_after_warning_still_fail(self):
        for error, code in (("Permission denied", 5), ("Connection timed out", 6), ("Connection refused", 7)):
            with self.subTest(error=error):
                with self.assertRaises(SyncerateError) as caught:
                    self.run_fake(
                        "print('WARN: an ignored warning', flush=True)\n"
                        f"print({error!r}, flush=True)\n"
                    )
                self.assertEqual(caught.exception.exit_code, code)

    def test_ignored_warning_preserves_exit_and_signal_failures(self):
        for ending, expected in (("sys.exit(42)", 42), ("os.kill(os.getpid(), signal.SIGTERM)", 143)):
            with self.subTest(ending=ending):
                with self.assertRaises(SyncerateError) as caught:
                    self.run_fake(
                        "import os, signal, sys\n"
                        "print('WARNING: synthetic warning', flush=True)\n" + ending + "\n"
                    )
                self.assertEqual(caught.exception.exit_code, expected)

    def test_runtime_missing_dataset_warning_records_failure_on_zero_or_two(self):
        for code in (0, 2):
            with self.subTest(code=code):
                summary = self.run_fake(
                    "import sys\n"
                    "print('WARNING: Skipping dataset (dataset no longer exists): pool/data...', flush=True)\n"
                    f"sys.exit({code})\n"
                )
                self.assertTrue(summary.has_missing_dataset_failure)

    def test_upstream_missing_data_messages_continue_to_next_pair(self):
        cases = [
            ("CRITICAL ERROR: cannot open 'pool/missing': dataset does not exist", 2),
            ("cannot open 'missingpool': no such pool", 2),
            ("cannot open 'missingpool': no such pool or dataset", 2),
            ("cannot import 'missingpool': no such pool available", 2),
            ("CRITICAL ERROR: getzfsvalue pool/missing -p used: cannot open 'pool/missing': dataset does not exist", 2),
            ("cannot create 'backup/missing': parent does not exist", 2),
            ("cannot create 'missingpool/data': no such pool 'missingpool'", 2),
            ("cannot receive incremental stream: destination 'backup/missing' does not exist", 1),
            ("cannot receive new filesystem stream: destination 'missingpool' does not exist", 2),
            ("WARNING: Skipping dataset (dataset no longer exists): pool/missing...", 0),
            ("WARN: Skipping dataset (dataset no longer exists): pool/missing...", 2),
            # Exact Syncoid 2.2.0 output (Ubuntu 24.04 / Debian 12 package), found by
            # the sandbox run: a missing source is printed with a plain "ERROR:" prefix,
            # and a disappeared recursive child as "WARN Skipping" without a colon.
            ("ERROR: cannot open 'pool/missing': dataset does not exist", 2),
            ("WARN Skipping dataset (dataset no longer exists): pool/missing...", 0),
        ]
        for message, code in cases:
            with self.subTest(message=message):
                with tempfile.TemporaryDirectory() as td:
                    marker = Path(td) / "later-ran"
                    script = write_executable(
                        Path(td) / "fake.py",
                        "import pathlib, sys\n"
                        "if sys.argv[1] == 'pool/missing':\n"
                        f"    print({message!r}, flush=True)\n"
                        f"    sys.exit({code})\n"
                        f"pathlib.Path({str(marker)!r}).write_text('yes')\n",
                    )
                    pairs = [DatasetPair("pool/missing", "backup/missing", ()),
                             DatasetPair("pool/later", "backup/later", ())]
                    summary = run_replications(
                        make_config(
                            syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet",
                            continue_on_missing_dataset=True,
                        ),
                        no_logging_context(), pairs, None, make_logger(),
                    )
                    self.assertTrue(marker.exists())
                    self.assertEqual(len(summary.missing_dataset_failures), 1)
                    self.assertEqual(summary.missing_dataset_failures[0].messages, (message,))

    def test_real_receive_missing_parent_output_is_copied_to_err_and_list_continues(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            marker_path = td_path / "later-ran"
            script = write_executable(
                td_path / "fake.py",
                "import pathlib, sys\n"
                "if sys.argv[1] == 'pool/missing':\n"
                "    print('INFO: Sending oldest full snapshot pool/missing@snap to new target filesystem backup/missing (~ 13 KB):', flush=True)\n"
                "    print('mbuffer: warning: HOME environment variable not set - unable to find defaults file', flush=True)\n"
                "    sys.stdout.write(\"cannot open 'backup': dataset does not exist\\r% ETA 0:00:43\\n\")\n"
                "    print('cannot receive new filesystem stream: unable to restore to destination', flush=True)\n"
                "    sys.exit(2)\n"
                f"pathlib.Path({str(marker_path)!r}).write_text('yes')\n",
            )
            cfg = make_config(
                syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet",
                log_destination=td + "/",
                continue_on_missing_dataset=True,
            )
            context = create_run_context(cfg)
            logger = make_logger("missing-parent-error-log")
            error_handler = logging.FileHandler(
                context.error_file, mode="w", encoding="utf-8"
            )
            error_handler.setLevel(logging.ERROR)
            logger.addHandler(error_handler)
            try:
                summary = run_replications(
                    cfg,
                    context,
                    [
                        DatasetPair("pool/missing", "backup/missing", ()),
                        DatasetPair("pool/later", "backup/later", ()),
                    ],
                    None,
                    logger,
                )
            finally:
                error_handler.close()
                logger.removeHandler(error_handler)

            self.assertTrue(marker_path.exists())
            self.assertEqual(len(summary.missing_dataset_failures), 1)
            error_text = Path(context.error_file).read_text(encoding="utf-8")
            self.assertIn("mbuffer: warning: HOME environment variable not set", error_text)
            self.assertIn("cannot open 'backup': dataset does not exist", error_text)
            self.assertIn(
                "cannot receive new filesystem stream: unable to restore to destination",
                error_text,
            )
            self.assertIn("Skipping failed dataset pair and continuing", error_text)

    def test_stuck_missing_dataset_attempt_is_stopped_then_list_continues(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            marker_path = td_path / "later-ran"
            script = write_executable(
                td_path / "fake.py",
                "import pathlib, sys, time\n"
                "if sys.argv[1] == 'pool/missing':\n"
                "    print(\"cannot open 'backup': dataset does not exist\", flush=True)\n"
                "    time.sleep(30)\n"
                "    sys.exit(2)\n"
                f"pathlib.Path({str(marker_path)!r}).write_text('yes')\n",
            )
            cfg = make_config(
                syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet",
                continue_on_missing_dataset=True,
            )
            pairs = [
                DatasetPair("pool/missing", "backup/missing", ()),
                DatasetPair("pool/later", "backup/later", ()),
            ]
            with patch(
                "syncerate.syncoid_runner._MISSING_DATASET_FINISH_TIMEOUT_SECONDS",
                0.10,
            ):
                summary = run_replications(
                    cfg, no_logging_context(), pairs, None, make_logger("missing-stuck")
                )

            self.assertTrue(marker_path.exists())
            self.assertEqual(len(summary.missing_dataset_failures), 1)
            self.assertEqual(summary.missing_dataset_failures[0].dataset_pair, pairs[0])

    def test_only_specific_missing_data_messages_allow_continuation(self):
        for message in (
            "CRITICAL ERROR: no datasets found",
            "WARNING: Skipping dataset for another reason",
            "cannot open 'pool/data@snapshot': dataset does not exist",
            "cannot open 'pool/data#bookmark': dataset does not exist",
            "cannot receive incremental stream: most recent snapshot does not match incremental source",
            "cannot open 'pool/data': dataset does not exist in this explanatory text",
            "DEBUG: cannot open 'pool/data': dataset does not exist",
            "WARNING: cannot open 'pool/data': dataset does not exist",
        ):
            with self.subTest(message=message):
                with self.assertRaises(SyncerateError) as caught:
                    self.run_fake(f"import sys\nprint({message!r}, flush=True)\nsys.exit(2)\n")
                self.assertEqual(caught.exception.exit_code, 2)
                self.assertEqual(caught.exception.kind, "syncoid")

    def test_missing_data_message_is_complete_across_chunks_and_eof(self):
        summary = self.run_fake(
            "import sys, time\n"
            "for part in (\"CRITICAL ERROR: cannot open 'pool/data': \", 'dataset does not ', 'exist'):\n"
            "    sys.stdout.write(part); sys.stdout.flush(); time.sleep(0.03)\n"
            "sys.exit(2)\n"
        )
        self.assertEqual(summary.missing_dataset_failures[0].messages, (
            "CRITICAL ERROR: cannot open 'pool/data': dataset does not exist",
        ))

    def test_missing_data_does_not_hide_authentication_or_unrelated_exit(self):
        for tail, code in (("print('Permission denied', flush=True)", 5), ("sys.exit(42)", 42)):
            with self.subTest(tail=tail):
                with self.assertRaises(SyncerateError) as caught:
                    self.run_fake(
                        "import sys\n"
                        "print(\"cannot open 'pool/data': dataset does not exist\", flush=True)\n"
                        + tail + "\n"
                    )
                self.assertEqual(caught.exception.exit_code, code)

    def test_missing_data_precedes_secondary_broken_pipe(self):
        summary = self.run_fake(
            "import sys\n"
            "print(\"cannot open 'pool/data': dataset does not exist\", flush=True)\n"
            "print('Broken pipe', flush=True)\n"
            "sys.exit(2)\n", retry_broken_pipe=True,
        )
        self.assertTrue(summary.has_missing_dataset_failure)

    def test_nonwarning_missing_dataset_after_warning_is_still_recorded(self):
        summary = self.run_fake(
            "import sys\n"
            "print('WARNING: Skipping dataset for another reason', flush=True)\n"
            "print(\"cannot open 'pool/data': dataset does not exist\", flush=True)\n"
            "sys.exit(2)\n"
        )
        self.assertTrue(summary.has_missing_dataset_failure)

    def test_reset_warning_preserves_nonwarning_broken_pipe_recovery(self):
        summary = self.run_fake(
            "print('WARNING: resetting partially receive state because the snapshot source no longer exists', flush=True)\n"
            "print('Broken pipe', flush=True)\n"
            "print('INFO: Sending full', flush=True)\n",
            retry_broken_pipe=True,
        )
        self.assertFalse(summary.has_broken_pipe_warning)

    def test_fresh_send_restores_nonwarning_broken_pipe_retry_handling(self):
        with self.assertRaises(SyncerateError) as caught:
            self.run_fake(
                "import time\n"
                "print('WARN: resetting partially receive state because the snapshot source no longer exists', flush=True)\n"
                "print('INFO: Sending full', flush=True)\n"
                "print('Broken pipe', flush=True)\n"
                "time.sleep(10)\n",
                retry_broken_pipe=True, broken_pipe_retry_count=0,
            )
        self.assertEqual(caught.exception.exit_code, 2)


    def test_benign_password_word_in_output_does_not_trigger_secret_prompt(self):
        summary = self.run_fake(
            "print('processing pool/password-archive', flush=True)\n"
        )
        self.assertFalse(summary.has_broken_pipe_warning)

    def test_benign_warnings_word_is_not_treated_as_warn_line(self):
        summary = self.run_fake(
            "print('WARNINGS dataset summary', flush=True)\n"
        )
        self.assertFalse(summary.has_broken_pipe_warning)

    def test_actual_passphrase_prompt_with_password_disabled_fails_code_5(self):
        with self.assertRaises(SyncerateError) as cm:
            self.run_fake(
                "print(\"Enter passphrase for key '/tmp/id_test':\", end='', flush=True)\n"
                "input()\n"
            )
        self.assertEqual(cm.exception.exit_code, EXIT_PASSWORD_DENIED)

    def test_typical_openssh_password_prompt_with_password_disabled_fails_code_5(self):
        with self.assertRaises(SyncerateError) as caught:
            self.run_fake('print("user@example.test\'s password:", end="", flush=True); input()\n')
        self.assertEqual(caught.exception.exit_code, 5)

    def test_password_prompt_with_password_disabled_fails_code_5(self):
        with self.assertRaises(SyncerateError) as cm:
            self.run_fake(
                "print('user@example password:', end='', flush=True)\n"
                "input()\n"
            )
        self.assertEqual(cm.exception.exit_code, EXIT_PASSWORD_DENIED)

    def test_broken_pipe_disabled_preserves_real_nonzero_exit(self):
        with self.assertRaises(SyncerateError) as cm:
            self.run_fake(
                "import sys\n"
                "print('Broken pipe', flush=True)\n"
                "sys.exit(23)\n",
                retry_broken_pipe=False,
            )
        self.assertEqual(cm.exception.exit_code, 23)

    def test_broken_pipe_exhaustion_stops_list_after_configured_retries(self):
        with tempfile.TemporaryDirectory() as td:
            counter = Path(td) / "counter"
            script = write_executable(
                Path(td) / "broken_pipe.py",
                "import pathlib, sys, time\n"
                "p = pathlib.Path(sys.argv[1])\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                "print('Broken pipe', flush=True)\n"
                "time.sleep(30)\n",
            )
            template = (
                f"{shlex.quote(script)} {shlex.quote(str(counter))} "
                "SourceDataSet DestDataSet"
            )
            cfg = make_config(
                syncoid_command=template,
                retry_broken_pipe=True,
                broken_pipe_retry_count=1,
                broken_pipe_retry_wait_seconds=0,
            )
            pair = DatasetPair("pool/data", "backup/data", ())
            with self.assertRaises(SyncerateError) as caught:
                run_replications(
                    cfg,
                    no_logging_context(),
                    [pair, DatasetPair("pool/later", "backup/later", ())],
                    None,
                    make_logger("broken-pipe-retry"),
                )
            self.assertEqual(caught.exception.exit_code, 2)
            self.assertIn("Broken Pipe retries exhausted", caught.exception.message)
            self.assertEqual(counter.read_text(), "2")

    def test_repeated_host_key_prompt_fails_code_9(self):
        with self.assertRaises(SyncerateError) as cm:
            self.run_fake(
                "for _ in range(6):\n"
                "    print('Are you sure you want to continue connecting', flush=True)\n"
                "    input()\n"
            )
        self.assertEqual(cm.exception.exit_code, EXIT_REPEATED_PATTERN)


if __name__ == "__main__":
    unittest.main()
