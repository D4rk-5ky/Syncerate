"""ContinueOnBrokenPipe and BrokenPipeMaxDatasets (added in 0.4.59).

Every runner and main() test here uses real child processes: a small fake
Syncoid script that prints ``Broken pipe`` for chosen datasets and keeps a
per-dataset attempt counter in real files. Mail is a fake ``mail`` command
placed first on PATH, so the real ``send_mail`` subprocess path is exercised.
"""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests.test_app_and_logging as app_tests
from syncerate.app import main
from syncerate.config import load_app_config
from syncerate.errors import EXIT_DATASET_MISSING, EXIT_SCRIPT_ERROR, SyncerateError
from syncerate.models import DatasetPair, ReplicationSummary
from syncerate.notifications import build_mqtt_status_payload
from syncerate.syncoid_runner import (
    broken_pipe_policy_text,
    broken_pipe_policy_warnings,
    format_dry_run_report,
    run_replications,
)
from tests.helpers import make_config, make_logger, no_logging_context, write_executable

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Fake Syncoid: argv[-2] is the source. A source containing "bad" always hits
# Broken Pipe; "flaky" hits it on the first attempt only; "missing" reports a
# missing dataset like Syncoid 2.2.0; everything else succeeds. Each attempt
# appends "<source>" to calls.txt next to the script.
FAKE_SYNCOID = r"""
import pathlib, sys, time
src = sys.argv[-2]
here = pathlib.Path(__file__).resolve().parent
calls = here / "calls.txt"
previous = calls.read_text().splitlines() if calls.exists() else []
with calls.open("a") as handle:
    handle.write(src + "\n")
attempt = previous.count(src) + 1
if "missing" in src:
    print(f"ERROR: cannot open '{src}': dataset does not exist", flush=True)
    sys.exit(2)
if "bad" in src or ("flaky" in src and attempt == 1):
    # Invalid UTF-8 first, as real mbuffer/ssh output can contain.
    sys.stdout.buffer.write(b"\xff\xfe partial \x80 bytes\n")
    sys.stdout.flush()
    print("mbuffer: error: outputThread: error writing to <stdout> at offset 0x10000: Broken pipe", flush=True)
    time.sleep(30)
print("INFO: Sending incremental " + src + "@a ... b (~ 4 KB):", flush=True)
"""

FAKE_MAIL = r"""
import json, pathlib, sys
out = pathlib.Path(__file__).resolve().parent / "mail-calls.jsonl"
with out.open("a") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:], "body": sys.stdin.read()}) + "\n")
"""


def calls(directory: Path) -> list[str]:
    path = directory / "calls.txt"
    return path.read_text().splitlines() if path.exists() else []


class RunnerContinuationTests(unittest.TestCase):
    def run_pairs(self, directory: Path, sources: list[str], **overrides):
        script = write_executable(directory / "fake_syncoid.py", FAKE_SYNCOID)
        cfg = make_config(
            syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet",
            retry_broken_pipe=True,
            broken_pipe_retry_count=1,
            broken_pipe_retry_wait_seconds=0,
            **overrides,
        )
        stages: list[tuple[str, str]] = []
        summary = ReplicationSummary()
        pairs = [DatasetPair(f"pool/{s}", f"backup/{s}", ()) for s in sources]
        try:
            run_replications(
                cfg, no_logging_context(), pairs, None, make_logger("bp-continue"),
                summary=summary,
                progress_callback=lambda stage, pair, _s: stages.append((stage, pair.source)),
            )
            error = None
        except SyncerateError as exc:
            error = exc
        return summary, error, stages

    def test_continue_skips_exhausted_pair_and_runs_later_pairs(self):
        # Regression: 0.4.58 stopped the whole run at the first exhausted pair.
        with tempfile.TemporaryDirectory() as td:
            summary, error, stages = self.run_pairs(
                Path(td), ["bad1", "good1", "bad2", "good2"], continue_on_broken_pipe=True,
            )
            self.assertIsNone(error)
            self.assertEqual(
                calls(Path(td)),
                ["pool/bad1", "pool/bad1", "pool/good1", "pool/bad2", "pool/bad2", "pool/good2"],
            )
            self.assertEqual(
                [p.source for p in summary.broken_pipe_failed_datasets], ["pool/bad1", "pool/bad2"]
            )
            self.assertEqual((summary.attempted_datasets, summary.completed_datasets), (4, 2))
            self.assertIn(("failed", "pool/bad1"), stages)
            self.assertIn(("failed", "pool/bad2"), stages)

    def test_limit_stops_run_after_xth_skipped_pair(self):
        with tempfile.TemporaryDirectory() as td:
            summary, error, _ = self.run_pairs(
                Path(td), ["bad1", "good1", "bad2", "bad3", "good2"],
                continue_on_broken_pipe=True, broken_pipe_max_datasets=2,
            )
            self.assertIsNotNone(error)
            self.assertEqual(error.exit_code, EXIT_SCRIPT_ERROR)
            self.assertEqual(error.kind, "broken_pipe")
            self.assertIn("BrokenPipeMaxDatasets = 2", error.message)
            self.assertIn("pool/bad2 -> backup/bad2", error.child_before)
            # bad3 and good2 were never started.
            self.assertNotIn("pool/bad3", calls(Path(td)))
            self.assertNotIn("pool/good2", calls(Path(td)))
            self.assertEqual(len(summary.broken_pipe_failed_datasets), 2)

    def test_pair_recovered_by_retry_does_not_count_toward_limit(self):
        # With limit 2, flaky (recovered) + bad1 (skipped) must not stop the run.
        with tempfile.TemporaryDirectory() as td:
            summary, error, _ = self.run_pairs(
                Path(td), ["flaky", "bad1", "good1"],
                continue_on_broken_pipe=True, broken_pipe_max_datasets=2,
            )
            self.assertIsNone(error)
            self.assertIn("pool/good1", calls(Path(td)))
            self.assertEqual([p.source for p in summary.broken_pipe_failed_datasets], ["pool/bad1"])
            self.assertEqual(summary.completed_datasets, 2)

    def test_guard_continue_disabled_still_stops_at_first_exhausted_pair(self):
        # Safety/guard test (passes on 0.4.58 too): the default is unchanged,
        # and BrokenPipeMaxDatasets alone does not enable continuation.
        with tempfile.TemporaryDirectory() as td:
            summary, error, _ = self.run_pairs(
                Path(td), ["bad1", "good1"], broken_pipe_max_datasets=5,
            )
            self.assertEqual(error.exit_code, EXIT_SCRIPT_ERROR)
            self.assertIn("Broken Pipe retries exhausted", error.message)
            self.assertNotIn("pool/good1", calls(Path(td)))
            self.assertEqual(summary.broken_pipe_failed_datasets, [])


class ConfigAndPolicyTests(unittest.TestCase):
    def load(self, runtime_lines: str):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "c.toml"
            path.write_text(
                "[syncoid]\nSourceListPath = \"s\"\nDestListPath = \"d\"\n"
                "SyncoidCommand = \"syncoid SourceDataSet DestDataSet\"\n"
                "[ssh]\nPassWord = \"No\"\n[mail]\nMail = \"No\"\n"
                "[logging]\nDateTime = \"%Y\"\nLogDestination = \"No\"\n"
                "[runtime]\nSystemAction = \"No\"\n" + runtime_lines,
                encoding="utf-8",
            )
            return load_app_config(str(path))

    def test_defaults_and_parsing(self):
        cfg = self.load("")
        self.assertFalse(cfg.continue_on_broken_pipe)
        self.assertEqual(cfg.broken_pipe_max_datasets, 0)
        cfg = self.load("ContinueOnBrokenPipe = true\nBrokenPipeMaxDatasets = 3\n")
        self.assertTrue(cfg.continue_on_broken_pipe)
        self.assertEqual(cfg.broken_pipe_max_datasets, 3)

    def test_invalid_values_are_configuration_errors(self):
        for text in (
            "BrokenPipeMaxDatasets = -1\n",
            "BrokenPipeMaxDatasets = \"3\"\n",
            "BrokenPipeMaxDatasets = 1.5\n",
            "ContinueOnBrokenPipe = \"yes\"\n",
            "ContinueOnBrokenPipe = 1\n",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.load(text)

    def test_unused_options_warn_instead_of_failing(self):
        self.assertEqual(broken_pipe_policy_warnings(make_config()), [])
        warnings = broken_pipe_policy_warnings(
            make_config(continue_on_broken_pipe=True, broken_pipe_max_datasets=2)
        )
        self.assertEqual(len(warnings), 2)
        self.assertIn("RetryBrokenPipe = false", warnings[0])
        warnings = broken_pipe_policy_warnings(
            make_config(retry_broken_pipe=True, broken_pipe_max_datasets=2)
        )
        self.assertEqual(len(warnings), 1)
        self.assertIn("BrokenPipeMaxDatasets = 2 has no effect", warnings[0])
        self.assertEqual(
            broken_pipe_policy_warnings(
                make_config(retry_broken_pipe=True, continue_on_broken_pipe=True,
                            broken_pipe_max_datasets=2)
            ),
            [],
        )

    def test_dry_run_report_shows_policy_and_warnings(self):
        cfg = make_config(continue_on_broken_pipe=True)
        report = format_dry_run_report(cfg, [DatasetPair("pool/a", "backup/a", ())])
        self.assertIn("Broken Pipe policy   :   disabled (RetryBrokenPipe = false)", report)
        self.assertIn("ContinueOnBrokenPipe = true has no effect", report)
        text = broken_pipe_policy_text(
            make_config(retry_broken_pipe=True, continue_on_broken_pipe=True,
                        broken_pipe_max_datasets=3)
        )
        self.assertIn("skip that dataset and continue", text)
        self.assertIn("once 3 dataset(s) have been skipped", text)


class PayloadTests(unittest.TestCase):
    def test_failure_payload_lists_skipped_pairs_as_failed(self):
        summary = ReplicationSummary(
            broken_pipe_failed_datasets=[DatasetPair("pool/a", "backup/a", ())]
        )
        payload = json.loads(build_mqtt_status_payload(
            make_config(), success=False, exit_code=2, replication_summary=summary,
        ))
        self.assertEqual(payload["status"], "failure")
        self.assertFalse(payload["warning"])
        self.assertEqual(payload["skipped_datasets"], [{"source": "pool/a", "destination": "backup/a"}])
        self.assertEqual(payload["failed_datasets"][0]["source"], "pool/a")
        self.assertIn("Broken Pipe", payload["failed_datasets"][0]["reason"])


class MainContinuationTests(unittest.TestCase):
    write_config = app_tests.AppAndLoggingTests.write_config

    def run_main(self, directory: Path, sources: list[str], overrides: dict):
        script = write_executable(directory / "fake_syncoid.py", FAKE_SYNCOID)
        bin_dir = directory / "bin"
        bin_dir.mkdir()
        mail = bin_dir / "mail"
        mail.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(directory / 'fake_mail.py'))} \"$@\"\n")
        mail.chmod(0o755)
        (directory / "fake_mail.py").write_text(FAKE_MAIL, encoding="utf-8")
        marker = directory / "system-action-ran"
        config = self.write_config(
            directory, script,
            "".join(f"pool/{s}\n" for s in sources),
            "".join(f"backup/{s}\n" for s in sources),
            {
                "runtime.RetryBrokenPipe": True,
                "runtime.BrokenPipeRetryCount": 1,
                "runtime.BrokenPipeRetryWaitSeconds": 0,
                "runtime.SystemAction": f"touch {shlex.quote(str(marker))}",
                "mail.Mail": "user@example.com",
                **overrides,
            },
        )
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        with mock.patch.dict(os.environ, env):
            exit_code = main(["--conf", str(config)])
        mail_log = directory / "mail-calls.jsonl"
        mails = [json.loads(line) for line in mail_log.read_text().splitlines()] if mail_log.exists() else []
        return exit_code, mails, marker

    def test_main_continues_then_fails_with_exit_2_without_system_action(self):
        # Regression: 0.4.58 never started good1 after bad1 was exhausted.
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            exit_code, mails, marker = self.run_main(
                directory, ["bad1", "good1"], {"runtime.ContinueOnBrokenPipe": True},
            )
            self.assertEqual(exit_code, EXIT_SCRIPT_ERROR)
            self.assertIn("pool/good1", calls(directory))
            self.assertFalse(marker.exists(), "SystemAction must not run after skipped pairs")
            self.assertEqual(len(mails), 1)
            subject = mails[0]["argv"][1]
            self.assertIn("Broken Pipe retries exhausted", subject)
            self.assertIn("- pool/bad1 -> backup/bad1", mails[0]["body"])
            self.assertIn("continued with the remaining dataset pairs", mails[0]["body"])

    def test_main_missing_dataset_and_broken_pipe_skip_are_both_reported(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            exit_code, mails, marker = self.run_main(
                directory, ["bad1", "missing1", "good1"],
                {"runtime.ContinueOnBrokenPipe": True, "runtime.ContinueOnMissingDataset": True},
            )
            self.assertEqual(exit_code, EXIT_DATASET_MISSING)
            self.assertIn("pool/good1", calls(directory))
            self.assertFalse(marker.exists())
            body = mails[0]["body"]
            self.assertIn("pool/missing1 -> backup/missing1", body)
            self.assertIn("exhausting their Broken Pipe retries", body)
            self.assertIn("- pool/bad1 -> backup/bad1", body)


class ScheduledRunTests(unittest.TestCase):
    """Run Syncerate.py as a real child the way a scheduler or listener would.

    Short PATH, no TTY, stdin closed, C locale, a project/config/log folder
    whose path contains spaces, and invalid UTF-8 in the child's output.
    """

    def test_cli_child_continues_and_log_matches_terminal(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "3 - example folder"
            logs = base / "log folder"
            logs.mkdir(parents=True)
            script = write_executable(base / "fake syncoid.py", FAKE_SYNCOID)
            (base / "src").write_text("pool/bad1\npool/good1\n", encoding="utf-8")
            (base / "dst").write_text("backup/bad1\nbackup/good1\n", encoding="utf-8")
            config = base / "my config.toml"
            config.write_text(
                "[syncoid]\n"
                f"SourceListPath = {json.dumps(str(base / 'src'))}\n"
                f"DestListPath = {json.dumps(str(base / 'dst'))}\n"
                f"SyncoidCommand = {json.dumps(shlex.quote(script) + ' SourceDataSet DestDataSet')}\n"
                "[ssh]\nPassWord = \"No\"\n[mail]\nMail = \"No\"\n"
                "[logging]\nDateTime = \"%Y-%m-%d_%H_%M_%S\"\n"
                f"LogDestination = {json.dumps(str(logs))}\n"
                "[runtime]\nSystemAction = \"No\"\nRetryBrokenPipe = true\n"
                "BrokenPipeRetryCount = 1\nBrokenPipeRetryWaitSeconds = 0\n"
                "ContinueOnBrokenPipe = true\n",
                encoding="utf-8",
            )
            env = {
                "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                "HOME": td,
                "LANG": "C",
                "LC_ALL": "C",
            }
            result = subprocess.run(
                [sys.executable, "-B", str(PROJECT_ROOT / "Syncerate.py"), "-c", str(config)],
                cwd=str(base), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120,
            )
            terminal = result.stdout.decode("utf-8", "replace")
            self.assertEqual(result.returncode, EXIT_SCRIPT_ERROR, terminal)
            self.assertIn("pool/good1", calls(base))
            log_files = list(logs.glob("*.log"))
            self.assertEqual(len(log_files), 1)
            log_text = log_files[0].read_text(encoding="utf-8", errors="replace")
            for text in (terminal, log_text):
                self.assertIn("Skipping this dataset pair and continuing", text)
                self.assertIn("- pool/bad1 -> backup/bad1", text)
                self.assertIn("Completed datasets :   1", text)
                self.assertNotIn("Traceback", text)
                self.assertNotIn("Logging error", text)

            def strip(text: str) -> list[str]:
                return [line.split(" ", 2)[-1] for line in text.splitlines()]

            self.assertEqual(strip(terminal), strip(log_text))


if __name__ == "__main__":
    unittest.main()
