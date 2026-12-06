"""Regressions for defects found by the 0.4.57 sandbox audit (real ZFS, Syncoid, SSH).

These reproduce the sandbox findings without ZFS, so they run in the normal
suite on any machine. The matching end-to-end checks live in tests/sandbox/.
"""

import os
from pathlib import Path
import re
import tempfile
import unittest

from syncerate.errors import EXIT_SCRIPT_ERROR, SyncerateError
from syncerate.models import DatasetPair
from syncerate.syncoid_runner import (
    _ZFS_MISSING_DATASET_OR_POOL_RE,
    find_syncoid_executable,
    format_dry_run_report,
    shared_source_warnings,
    ssh_command,
)
from tests.helpers import make_config, make_logger, no_logging_context, write_executable


class MissingSourcePrefixTests(unittest.TestCase):
    """Syncoid 2.2.0 reports a missing source as "ERROR: cannot open ...".

    Before 0.4.57 only "CRITICAL ERROR:" was accepted, so a missing source
    ended as an unknown Syncoid crash (exit 2) and ContinueOnMissingDataset
    was ignored.
    """

    def test_plain_error_prefix_is_a_missing_dataset(self):
        for line in (
            "ERROR: cannot open 'pool/missing': dataset does not exist",
            "CRITICAL ERROR: cannot open 'pool/missing': dataset does not exist",
            "cannot open 'pool/missing': dataset does not exist",
        ):
            with self.subTest(line=line):
                self.assertIsNotNone(_ZFS_MISSING_DATASET_OR_POOL_RE.fullmatch(line))

    def test_other_error_lines_are_not_missing_dataset(self):
        for line in (
            "ERROR: list command failed!",
            "ERROR: cannot open 'pool/data': permission denied",
            "ERROR: cannot open 'pool/data@snap': dataset does not exist",
        ):
            with self.subTest(line=line):
                self.assertIsNone(_ZFS_MISSING_DATASET_OR_POOL_RE.fullmatch(line))


class SyncoidExecutableTests(unittest.TestCase):
    """A missing Syncoid (e.g. cron PATH without /usr/sbin) must be explained."""

    def test_missing_executable_is_a_clear_configuration_error(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, PATH=td)
            with self.assertRaises(SyncerateError) as raised:
                ssh_command(["syncoid", "pool/a", "backup/a"], None, no_logging_context(),
                            make_logger(), process_env=env)
        self.assertEqual(raised.exception.exit_code, EXIT_SCRIPT_ERROR)
        self.assertEqual(raised.exception.kind, "script")
        self.assertIn("/usr/sbin/syncoid", raised.exception.message)
        self.assertIn(f"PATH={td}", raised.exception.message)

    def test_find_uses_the_childs_path_and_absolute_paths(self):
        with tempfile.TemporaryDirectory() as td:
            tool = write_executable(Path(td) / "syncoid", "print('fake')\n")
            self.assertEqual(find_syncoid_executable(["syncoid"], {"PATH": td}), tool)
            self.assertIsNone(find_syncoid_executable(["syncoid"], {"PATH": "/nonexistent"}))
            self.assertEqual(find_syncoid_executable([tool]), tool)
            Path(tool).chmod(0o644)
            self.assertIsNone(find_syncoid_executable([tool]))

    def test_dry_run_report_states_whether_syncoid_was_found(self):
        pairs = [DatasetPair("pool/a", "backup/a", ())]
        with tempfile.TemporaryDirectory() as td:
            tool = write_executable(Path(td) / "syncoid", "print('fake')\n")
            found = format_dry_run_report(make_config(syncoid_command=f"{tool} SourceDataSet DestDataSet"), pairs)
            self.assertRegex(found, rf"Syncoid executable\s+:\s+{re.escape(tool)}")
            missing = format_dry_run_report(
                make_config(syncoid_command=f"{td}/absent SourceDataSet DestDataSet"), pairs)
            self.assertIn("NOT FOUND - a real run would fail", missing)


class SharedSourceWarningTests(unittest.TestCase):
    """One source to several destinations needs a distinct --identifier each.

    The sandbox showed both failure modes on real ZFS: sync snapshot names
    collide within one second, and later runs lose the incremental base.
    """

    def pairs(self, *destinations, source="tank/data"):
        from syncerate.datasets import parse_destination_line
        result = []
        for line in destinations:
            destination, extra = parse_destination_line(line)
            result.append(DatasetPair(source, destination, tuple(extra)))
        return result

    def test_warns_without_distinct_identifiers(self):
        config = make_config()
        for lines in (("backup/data", "offsite/data"),
                      ("backup/data: --identifier=a", "offsite/data"),
                      ("backup/data: --identifier=a", "offsite/data: --identifier a")):
            with self.subTest(lines=lines):
                warnings = shared_source_warnings(config, self.pairs(*lines))
                self.assertEqual(len(warnings), 1)
                self.assertIn("tank/data", warnings[0])
                self.assertIn("--identifier", warnings[0])

    def test_no_warning_when_safe(self):
        cases = [
            (make_config(), ("backup/data: --identifier=a", "offsite/data: --identifier b")),
            (make_config(syncoid_command="syncoid --no-sync-snap SourceDataSet DestDataSet"),
             ("backup/data", "offsite/data")),
            (make_config(), ("backup/data: --no-sync-snap", "offsite/data: --no-sync-snap")),
            (make_config(), ("backup/data",)),
        ]
        for config, lines in cases:
            with self.subTest(lines=lines):
                self.assertEqual(shared_source_warnings(config, self.pairs(*lines)), [])
        distinct_sources = [DatasetPair("tank/a", "backup/a", ()), DatasetPair("tank/b", "backup/b", ())]
        self.assertEqual(shared_source_warnings(make_config(), distinct_sources), [])

    def test_dry_run_report_includes_the_warning(self):
        report = format_dry_run_report(make_config(), self.pairs("backup/data", "offsite/data"))
        self.assertIn("WARNING", report)
        self.assertIn("without a distinct --identifier", report)


if __name__ == "__main__":
    unittest.main()
