"""ContinueOnNoMatchingSnapshots (added in 0.4.61).

Syncoid refuses to replicate into an existing target that shares no snapshot
with its source ("Target X exists but has no snapshots matching with Y!") and
exits 2. Up to 0.4.60 Syncerate treated that as an unknown Syncoid crash and
stopped the whole dataset list.

Every runner and main() test here uses real child processes: a fake Syncoid
script that prints Syncoid's exact 2.2.0 or 2.3.0 wording, a fake ``mail``
command first on PATH, and the loopback MQTT broker fixture. One test drives
the real installed Syncoid against a stand-in ``zfs`` command (skipped when
Syncoid is not installed); it never reaches real ZFS.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import tests.test_app_and_logging as app_tests
from syncerate.app import main
from syncerate.config import load_app_config
from syncerate.errors import EXIT_DATASET_MISSING, EXIT_SCRIPT_ERROR, SyncerateError
from syncerate.models import DatasetPair, NoMatchingSnapshotsFailure, ReplicationSummary
from syncerate.notifications import build_mqtt_status_payload
from syncerate.syncoid_runner import run_replications
from tests.helpers import make_config, make_logger, no_logging_context, write_executable
from tests.test_mqtt_compatibility import PacketBroker

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Fake Syncoid: argv[-2] is the source, argv[-1] the target. Each attempt
# appends "<source>" to calls.txt next to the script.
#   "diverged"    Syncoid 2.3.0 wording on stderr (CRITICAL ERROR: line, then a
#                 tab-indented Target line), exit 2
#   "old"         Syncoid 2.2.0 wording on stdout (one CRITICAL ERROR line), exit 2
#   "recursive"   one refused child, then another child keeps sending, exit 2
#   "nonewline"   refusal as the very last output without a line ending, exit 2
#   "both"        missing-dataset error and refusal in one attempt, exit 2
#   "missing"     missing dataset like Syncoid 2.2.0, exit 2
#   "exitzero"    prints the sentence but exits 0 (must not be classified)
#   "crash"       unrelated Syncoid failure, exit 2
#   anything else succeeds
FAKE_SYNCOID = r"""
import pathlib, sys
src, dst = sys.argv[-2], sys.argv[-1]
here = pathlib.Path(__file__).resolve().parent
with (here / "calls.txt").open("a") as handle:
    handle.write(src + "\n")
# Invalid UTF-8 first, as real SSH banners and remote output can contain.
sys.stdout.buffer.write(b"\xff\xfe banner \x80 bytes\n")
sys.stdout.flush()
v23 = ("CRITICAL ERROR: \n"
       f"\tTarget {dst} exists but has no snapshots matching with {src}!\n"
       "\tReplication to target would require destroying existing\n"
       "\ttarget. Cowardly refusing to destroy your existing target.\n\n")
v22 = ("\nCRITICAL ERROR: Target " + dst + " exists but has no snapshots matching with " + src + "!\n"
       "                Replication to target would require destroying existing\n"
       "                target. Cowardly refusing to destroy your existing target.\n\n")
if "old" in src:
    sys.stdout.write(v22); sys.stdout.flush(); sys.exit(2)
if "nonewline" in src:
    sys.stdout.write(f"CRITICAL ERROR: Target {dst} exists but has no snapshots matching with {src}!")
    sys.stdout.flush(); sys.exit(2)
if "recursive" in src:
    sys.stderr.write(v23.replace(dst, dst + "/child-a").replace(src + "!", src + "/child-a!"))
    sys.stderr.flush()
    print("INFO: Sending incremental " + src + "/child-b@a ... b (~ 4 KB):", flush=True)
    sys.exit(2)
if "both" in src:
    print(f"CRITICAL ERROR: cannot open '{src}/gone': dataset does not exist", flush=True)
    sys.stderr.write(v23); sys.stderr.flush(); sys.exit(2)
if "diverged" in src:
    sys.stderr.write(v23); sys.stderr.flush(); sys.exit(2)
if "exitzero" in src:
    print(f"INFO: Target {dst} exists but has no snapshots matching with {src}!", flush=True)
    sys.exit(0)
if "missing" in src:
    print(f"ERROR: cannot open '{src}': dataset does not exist", flush=True)
    sys.exit(2)
if "crash" in src:
    print("CRITICAL ERROR: something unrelated went wrong", flush=True)
    sys.exit(2)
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


def refusal(source: str, destination: str) -> str:
    return f"Target {destination} exists but has no snapshots matching with {source}!"


class RunnerTests(unittest.TestCase):
    def run_pairs(self, directory: Path, sources: list[str], **overrides):
        script = write_executable(directory / "fake_syncoid.py", FAKE_SYNCOID)
        cfg = make_config(
            syncoid_command=f"{shlex.quote(script)} SourceDataSet DestDataSet", **overrides
        )
        stages: list[tuple[str, str]] = []
        summary = ReplicationSummary()
        pairs = [DatasetPair(f"pool/{s}", f"backup/{s}", ()) for s in sources]
        try:
            run_replications(
                cfg, no_logging_context(), pairs, None, make_logger("no-matching"),
                summary=summary,
                progress_callback=lambda stage, pair, _s: stages.append((stage, pair.source)),
            )
            error = None
        except SyncerateError as exc:
            error = exc
        return summary, error, stages

    def test_continue_records_refused_pair_and_runs_later_pairs(self):
        # Regression: 0.4.60 raised an "unknown Syncoid crash" and never
        # started good1. Covers the 2.3.0 and 2.2.0 wordings and a name with spaces.
        for name in ("diverged", "old diverged with spaces"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                summary, error, stages = self.run_pairs(
                    Path(td), [name, "good1"], continue_on_no_matching_snapshots=True,
                )
                self.assertIsNone(error)
                self.assertEqual(calls(Path(td)), [f"pool/{name}", "pool/good1"])
                self.assertEqual(
                    summary.no_matching_snapshot_failures,
                    [NoMatchingSnapshotsFailure(
                        DatasetPair(f"pool/{name}", f"backup/{name}", ()),
                        (refusal(f"pool/{name}", f"backup/{name}"),),
                    )],
                )
                self.assertEqual((summary.attempted_datasets, summary.completed_datasets), (2, 1))
                self.assertEqual(summary.missing_dataset_failures, [])
                self.assertIn(("failed", f"pool/{name}"), stages)
                self.assertIn(("completed", "pool/good1"), stages)

    def test_recursive_child_refusal_and_unterminated_line_are_detected(self):
        with tempfile.TemporaryDirectory() as td:
            summary, error, _ = self.run_pairs(
                Path(td), ["recursive", "nonewline", "good1"],
                continue_on_no_matching_snapshots=True,
            )
            self.assertIsNone(error)
            self.assertIn("pool/good1", calls(Path(td)))
            messages = [f.messages for f in summary.no_matching_snapshot_failures]
            self.assertEqual(messages, [
                (refusal("pool/recursive/child-a", "backup/recursive/child-a"),),
                (refusal("pool/nonewline", "backup/nonewline"),),
            ])

    def test_disabled_keeps_stopping_like_before_but_names_the_pair(self):
        # Exit code, error kind and the stop are unchanged from 0.4.60 (guard);
        # recording the refused pair for mail/MQTT is new (fails on 0.4.60).
        with tempfile.TemporaryDirectory() as td:
            summary, error, _ = self.run_pairs(Path(td), ["diverged", "good1"])
            self.assertIsNotNone(error)
            self.assertEqual((error.exit_code, error.kind), (EXIT_SCRIPT_ERROR, "syncoid"))
            self.assertNotIn("pool/good1", calls(Path(td)))
            self.assertEqual(len(summary.no_matching_snapshot_failures), 1)

    def test_guard_unrelated_failures_and_exit_zero_are_not_classified(self):
        # Safety/guard test: only the refusal with Syncoid's exit 2 continues.
        with tempfile.TemporaryDirectory() as td:
            summary, error, _ = self.run_pairs(
                Path(td), ["exitzero", "crash", "good1"],
                continue_on_no_matching_snapshots=True,
            )
            self.assertEqual((error.exit_code, error.kind), (EXIT_SCRIPT_ERROR, "syncoid"))
            self.assertEqual(calls(Path(td)), ["pool/exitzero", "pool/crash"])
            self.assertEqual(summary.no_matching_snapshot_failures, [])
            self.assertEqual(summary.completed_datasets, 1)

    def test_missing_dataset_policy_decides_when_both_happen_in_one_attempt(self):
        # Guard for the policy precedence (0.4.60 also continued here, under
        # ContinueOnMissingDataset); recording the second reason is new.
        with tempfile.TemporaryDirectory() as td:
            summary, error, _ = self.run_pairs(
                Path(td), ["both", "good1"],
                continue_on_missing_dataset=True, continue_on_no_matching_snapshots=False,
            )
            self.assertIsNone(error)
            self.assertIn("pool/good1", calls(Path(td)))
            self.assertEqual(len(summary.missing_dataset_failures), 1)
            self.assertEqual(len(summary.no_matching_snapshot_failures), 1)


class RealSyncoidTests(unittest.TestCase):
    """The installed Syncoid's own code path, with a read-only stand-in ``zfs``."""

    STUB_ZFS = r"""
import sys
args = sys.argv[1:]
if not args or args[0] != "get":
    sys.exit(1)
ds = args[-1]
props = [a for a in args[1:-1] if not a.startswith("-") and not a.isdigit()]
props = props[-1].split(",") if props else ["name"]
target = ds.startswith("backup")
if "-t" in args and "snapshot" in args:
    snap, guid = ("dst-only", "222") if target else ("src-only", "111")
    for p in props:
        print(f"{ds}@{snap}\t{p}\t" + {"guid": guid, "creation": "1700000000"}.get(p, "-") + "\t-")
    sys.exit(0)
if "-t" in args:
    sys.exit(0)
for p in props:
    print(f"{ds}\t{p}\t" + {"name": ds, "used": "1048576000"}.get(p, "-") + "\t-")
"""

    def test_installed_syncoid_refusal_is_recognised(self):
        syncoid = shutil.which("syncoid", path="/usr/sbin:/usr/bin:/sbin:/bin")
        if syncoid is None:
            self.skipTest("Syncoid is not installed")
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "stub bin"
            bin_dir.mkdir()
            write_executable(bin_dir / "zfs", self.STUB_ZFS)
            search_path = f"{bin_dir}:/usr/bin:/bin"
            # The stand-in must be the only zfs Syncoid can find.
            self.assertEqual(shutil.which("zfs", path=search_path), str(bin_dir / "zfs"))
            cfg = make_config(
                syncoid_command=f"{syncoid} --no-privilege-elevation --no-sync-snap SourceDataSet DestDataSet",
                continue_on_no_matching_snapshots=True,
            )
            summary = ReplicationSummary()
            with mock.patch.dict(os.environ, {"PATH": search_path, "LANG": "C", "LC_ALL": "C"}):
                run_replications(
                    cfg, no_logging_context(),
                    [DatasetPair("pool/example data", "backup/example data", ())],
                    None, make_logger("real-syncoid"), summary=summary,
                )
            self.assertEqual(
                [f.messages for f in summary.no_matching_snapshot_failures],
                [(refusal("pool/example data", "backup/example data"),)],
            )


class ConfigAndPayloadTests(unittest.TestCase):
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

    def test_default_is_off_and_value_must_be_boolean(self):
        self.assertFalse(self.load("").continue_on_no_matching_snapshots)
        self.assertTrue(self.load("ContinueOnNoMatchingSnapshots = true\n").continue_on_no_matching_snapshots)
        for text in ('ContinueOnNoMatchingSnapshots = "yes"\n', "ContinueOnNoMatchingSnapshots = 1\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.load(text)

    def test_example_config_documents_the_option_off(self):
        example = (PROJECT_ROOT / "config" / "example-Syncerate.toml").read_text(encoding="utf-8")
        self.assertIn("\nContinueOnNoMatchingSnapshots = false\n", example)

    def test_failure_payload_lists_refused_pair_with_syncoid_reason(self):
        pair = DatasetPair("pool/a", "backup/a", ())
        summary = ReplicationSummary(
            no_matching_snapshot_failures=[
                NoMatchingSnapshotsFailure(pair, (refusal("pool/a", "backup/a"),))
            ]
        )
        payload = json.loads(build_mqtt_status_payload(
            make_config(), success=False, exit_code=2, replication_summary=summary,
        ))
        self.assertEqual((payload["status"], payload["warning"]), ("failure", False))
        self.assertEqual(payload["failed_datasets"], [{
            "source": "pool/a", "destination": "backup/a",
            "reason": refusal("pool/a", "backup/a"),
        }])


class MainTests(unittest.TestCase):
    write_config = app_tests.AppAndLoggingTests.write_config

    def setUp(self):
        try:
            import paho.mqtt  # noqa: F401
        except ImportError:
            self.skipTest("Optional paho-mqtt is not installed")
        self.broker = PacketBroker()
        self.addCleanup(self.broker.close)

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
                "runtime.SystemAction": f"touch {shlex.quote(str(marker))}",
                "mail.Mail": "user@example.com",
                "mqtt.Use_MQTT": True,
                "mqtt.MQTT_JSON_Status": True,
                "mqtt.broker_address": "127.0.0.1",
                "mqtt.broker_port": self.broker.port,
                "mqtt.mqtt_topic": "example/backup/result",
                "mqtt.mqtt_message": "ON",
                "mqtt.mqtt_json_topic": "example/backup/status",
                **overrides,
            },
        )
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        with mock.patch.dict(os.environ, env):
            exit_code = main(["--conf", str(config)])
        mail_log = directory / "mail-calls.jsonl"
        mails = [json.loads(line) for line in mail_log.read_text().splitlines()] if mail_log.exists() else []
        return exit_code, mails, marker, self.broker.snapshot()

    def test_main_continues_then_reports_failure_by_mail_and_mqtt(self):
        # Regression: 0.4.60 stopped at diverged1 and never replicated good1.
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            exit_code, mails, marker, packets = self.run_main(
                directory, ["diverged1", "good1"],
                {"runtime.ContinueOnNoMatchingSnapshots": True},
            )
            self.assertEqual(exit_code, EXIT_SCRIPT_ERROR)
            self.assertEqual(calls(directory), ["pool/diverged1", "pool/good1"])
            self.assertFalse(marker.exists(), "SystemAction must not run after a refused pair")
            self.assertEqual(len(mails), 1)
            self.assertIn("Target has no matching snapshots", mails[0]["argv"][1])
            body = mails[0]["body"]
            self.assertIn("- pool/diverged1 -> backup/diverged1", body)
            self.assertIn(refusal("pool/diverged1", "backup/diverged1"), body)
            self.assertIn("continued with the remaining", body)
            # MQTT: failure JSON names the pair; the retained success message is not sent.
            topics = [t for t, _p, _q, _r in packets]
            self.assertNotIn("example/backup/result", topics)
            status = [json.loads(p) for t, p, _q, _r in packets if t == "example/backup/status"]
            self.assertEqual(len(status), 1)
            self.assertEqual((status[0]["status"], status[0]["exit_code"]), ("failure", 2))
            self.assertEqual(
                [(f["source"], f["reason"]) for f in status[0]["failed_datasets"]],
                [("pool/diverged1", refusal("pool/diverged1", "backup/diverged1"))],
            )

    def test_main_disabled_keeps_old_subject_and_exit_but_explains(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            exit_code, mails, marker, packets = self.run_main(directory, ["diverged1", "good1"], {})
            self.assertEqual(exit_code, EXIT_SCRIPT_ERROR)
            self.assertNotIn("pool/good1", calls(directory))
            self.assertFalse(marker.exists())
            self.assertIn("Syncoid error occurred", mails[0]["argv"][1])
            self.assertIn(refusal("pool/diverged1", "backup/diverged1"), mails[0]["body"])
            status = [json.loads(p) for t, p, _q, _r in packets if t == "example/backup/status"]
            self.assertEqual(status[0]["failed_datasets"][0]["source"], "pool/diverged1")

    def test_main_missing_dataset_and_refusal_are_both_reported(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            exit_code, mails, marker, _ = self.run_main(
                directory, ["diverged1", "missing1", "good1"],
                {"runtime.ContinueOnNoMatchingSnapshots": True,
                 "runtime.ContinueOnMissingDataset": True},
            )
            self.assertEqual(exit_code, EXIT_DATASET_MISSING)
            self.assertIn("pool/good1", calls(directory))
            self.assertFalse(marker.exists())
            body = mails[0]["body"]
            self.assertIn("pool/missing1 -> backup/missing1", body)
            self.assertIn(refusal("pool/diverged1", "backup/diverged1"), body)


class ScheduledRunTests(unittest.TestCase):
    """Syncerate.py as a real child the way cron runs it.

    Short PATH, no TTY, stdin closed, C locale, a project/config/log folder
    whose path contains spaces, and invalid UTF-8 in the child's output.
    """

    def test_cli_child_continues_and_log_matches_terminal(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "3 - example folder"
            logs = base / "log folder"
            logs.mkdir(parents=True)
            script = write_executable(base / "fake syncoid.py", FAKE_SYNCOID)
            (base / "src").write_text("pool/diverged1\npool/good1\n", encoding="utf-8")
            (base / "dst").write_text("backup/diverged1\nbackup/good1\n", encoding="utf-8")
            config = base / "my config.toml"
            config.write_text(
                "[syncoid]\n"
                f"SourceListPath = {json.dumps(str(base / 'src'))}\n"
                f"DestListPath = {json.dumps(str(base / 'dst'))}\n"
                f"SyncoidCommand = {json.dumps(shlex.quote(script) + ' SourceDataSet DestDataSet')}\n"
                "[ssh]\nPassWord = \"No\"\n[mail]\nMail = \"No\"\n"
                "[logging]\nDateTime = \"%Y-%m-%d_%H_%M_%S\"\n"
                f"LogDestination = {json.dumps(str(logs))}\n"
                "[runtime]\nSystemAction = \"No\"\nContinueOnNoMatchingSnapshots = true\n",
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
                self.assertIn("continuing because ContinueOnNoMatchingSnapshots is enabled", text)
                self.assertIn("- pool/diverged1 -> backup/diverged1", text)
                self.assertIn("Completed datasets :   1", text)
                self.assertNotIn("unknown Syncoid crash", text)
                self.assertNotIn("Traceback", text)
                self.assertNotIn("Logging error", text)

            def strip(text: str) -> list[str]:
                return [line.split(" ", 2)[-1] for line in text.splitlines()]

            self.assertEqual(strip(terminal), strip(log_text))


if __name__ == "__main__":
    unittest.main()
