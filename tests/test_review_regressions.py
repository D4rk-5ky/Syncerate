"""Regressions for defects found by the 0.4.56 full code review.

Each test reproduces one confirmed defect with a real child process, a real
log file or the real monitor object. No network, ZFS or SSH access is used.
"""

import json
import logging
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

import pexpect

from syncerate import app
from syncerate.datasets import read_dataset_list
from syncerate.errors import EXIT_OUT_OF_SPACE, SyncerateError
from syncerate.live_status import LiveBackupMonitor, discovery_messages, ha_entity_slug
from syncerate.logging_setup import create_run_context, get_logger
from syncerate.models import DatasetPair, ReplicationSummary, RunContext
from syncerate.notifications import MailTo
from syncerate.syncoid_runner import ssh_command
from syncerate.system_actions import SystemAction
from tests.helpers import make_config, make_logger, no_logging_context, write_executable
from tests.test_live_status import FakeClient

# Home Assistant's entity-ID rule (homeassistant.core.valid_entity_id).
HA_ENTITY_ID = re.compile(r"^(?!.+__)(?!_)[\da-z_]+(?<!_)\.(?!_)[\da-z_]+(?<!_)$")


def connected_monitor(**overrides):
    config = make_config(live_mqtt_enabled=True, **overrides)
    monitor = LiveBackupMonitor(config, make_logger())
    client = FakeClient()
    monitor._client = client
    monitor._connected.set()
    return monitor, client


class LiveMonitorCounterTests(unittest.TestCase):
    """A pair that is still transferring must not be reported as failed."""

    def status_reports(self, monitor, client):
        return [p for t, p, q, r in client.messages if t == monitor.status_topic]

    def test_in_progress_pair_is_not_counted_as_failed(self):
        monitor, client = connected_monitor()
        pair = DatasetPair("tank/a", "backup/a", ())
        summary = ReplicationSummary(total_datasets=2, attempted_datasets=1, completed_datasets=0)
        monitor.progress("started", pair, summary)
        monitor.progress("updated", pair, summary)  # e.g. before a Broken Pipe retry
        self.assertEqual([r["failed_datasets"] for r in self.status_reports(monitor, client)], [0, 0])
        summary.completed_datasets = 1
        monitor.progress("completed", pair, summary)
        self.assertEqual(self.status_reports(monitor, client)[-1]["failed_datasets"], 0)
        monitor.stop()

    def test_failed_and_completed_stages_keep_exact_counts(self):
        monitor, client = connected_monitor()
        pair = DatasetPair("tank/b", "backup/b", ())
        summary = ReplicationSummary(total_datasets=3, attempted_datasets=2, completed_datasets=1)
        monitor.progress("failed", pair, summary)  # missing dataset recorded
        self.assertEqual(self.status_reports(monitor, client)[-1]["failed_datasets"], 1)
        summary.attempted_datasets = 3
        monitor.progress("started", DatasetPair("tank/c", "backup/c", ()), summary)
        self.assertEqual(self.status_reports(monitor, client)[-1]["failed_datasets"], 1)
        monitor.stop()

    def test_stop_is_idempotent(self):
        monitor, client = connected_monitor()
        monitor.stop()
        monitor.stop()
        self.assertIsNone(monitor._client)


class LiveResultBeforeSystemActionTests(unittest.TestCase):
    """SystemAction may shut the host down, so the live result must go out first."""

    def test_hook_runs_after_notifications_and_before_system_action(self):
        order = []
        config = make_config(system_option="shutdown -P now")
        with mock.patch.object(app, "SystemAction", side_effect=lambda *a: order.append("system_action")):
            app.successfull_run(config, no_logging_context(), make_logger(), ReplicationSummary(),
                                runtime_seconds=1.0, before_system_action=lambda: order.append("live"))
        self.assertEqual(order, ["live", "system_action"])

    def test_hook_failure_never_blocks_system_action(self):
        config = make_config(system_option="true")
        def broken_hook():
            raise RuntimeError("broker gone")
        with mock.patch.object(app, "SystemAction") as system_action:
            app.successfull_run(config, no_logging_context(), make_logger(), ReplicationSummary(),
                                runtime_seconds=1.0, before_system_action=broken_hook)
        system_action.assert_called_once()

    def test_main_publishes_live_success_before_system_action(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").write_text("tank/a\n", encoding="utf-8")
            (root / "dst").write_text("backup/a\n", encoding="utf-8")
            conf = root / "job.toml"
            conf.write_text(
                '[syncoid]\nSourceListPath = "%s"\nDestListPath = "%s"\n'
                'SyncoidCommand = "syncoid SourceDataSet DestDataSet"\n'
                '[ssh]\nPassWord = "No"\n[mail]\nMail = "No"\n'
                '[mqtt]\nbroker_address = "127.0.0.1"\nLiveMQTTEnabled = true\n'
                '[logging]\nDateTime = "%%Y"\nLogDestination = "No"\n'
                '[runtime]\nSystemAction = "shutdown -P now"\n' % (root / "src", root / "dst"),
                encoding="utf-8")
            seen = {}

            def fake_runs(app_config, run_context, pairs, password, logger, **kwargs):
                summary = kwargs["summary"]
                summary.attempted_datasets = summary.completed_datasets = 1
                return summary

            def fake_system_action(*args):
                monitor = app.LiveBackupMonitor.instances[-1]
                seen["completed_before_action"] = monitor._completed
                seen["client_released_before_action"] = monitor._client is None

            class RecordingMonitor(LiveBackupMonitor):
                instances = []
                def __init__(self, *a, **k):
                    super().__init__(*a, **k)
                    RecordingMonitor.instances.append(self)
                def start(self):
                    self._client = FakeClient(); self._connected.set()

            with mock.patch.object(app, "LiveBackupMonitor", RecordingMonitor), \
                 mock.patch.object(app, "run_replications", side_effect=fake_runs), \
                 mock.patch.object(app, "SystemAction", side_effect=fake_system_action):
                self.assertEqual(app.main(["--conf", str(conf)]), 0)
            self.assertEqual(seen, {"completed_before_action": True, "client_released_before_action": True})


class HomeAssistantDiscoveryTests(unittest.TestCase):
    """HA 2026.4+ ignores object_id; default_entity_id must be a valid entity ID."""

    def test_default_entity_ids_are_valid_for_hyphenated_config_names(self):
        monitor = LiveBackupMonitor(
            make_config(config_path="/srv/nightly-backup.v2.toml", live_mqtt_enabled=True), make_logger())
        payloads = [json.loads(m["payload"]) for m in discovery_messages(monitor)]
        self.assertEqual(len(payloads), 13)
        ids = [p["default_entity_id"] for p in payloads]
        self.assertTrue(all(HA_ENTITY_ID.match(i) for i in ids), ids)
        self.assertEqual(len(set(ids)), 13)
        self.assertTrue(all(i.startswith("sensor.") for i in ids))
        # unique_id is unchanged so existing HA registry entries keep working.
        self.assertTrue(all(p["unique_id"].startswith("syncerate_") for p in payloads))

    def test_slug_rules(self):
        self.assertEqual(ha_entity_slug("A--b__c-"), "a_b_c")
        self.assertEqual(ha_entity_slug("---"), "syncerate")


class ChildOutputRobustnessTests(unittest.TestCase):
    """Real pexpect children exercising ssh_command()."""

    def run_child(self, body, **kwargs):
        with tempfile.TemporaryDirectory() as td:
            script = write_executable(Path(td) / "fake.py", "import sys, time, os\n" + body)
            result = ssh_command([script, "tank/a", "backup/a"], kwargs.pop("password", None),
                                 no_logging_context(), make_logger(), **kwargs)
            result.child.close()
            return result

    def test_non_utf8_output_does_not_abort_the_run(self):
        result = self.run_child(
            "sys.stdout.buffer.write(b'banner caf\\xe9 \\xff\\r\\n'); sys.stdout.flush()\n")
        self.assertEqual(result.child.exitstatus, 0)

    def test_out_of_space_after_progress_refreshes_is_still_fatal(self):
        body = (
            "sys.stderr.write('1.00MiB 0:00:01 [1.00MiB/s] [=] 5%\\r2.00MiB 0:00:02 [1.00MiB/s] [=] 9%\\r')\n"
            "sys.stderr.write('cannot receive new filesystem stream: out of space\\n'); sys.stderr.flush()\n"
            "time.sleep(30)\n")
        with self.assertRaises(SyncerateError) as raised:
            self.run_child(body)
        self.assertEqual(raised.exception.exit_code, EXIT_OUT_OF_SPACE)

    def test_split_crlf_after_progress_does_not_hide_missing_dataset(self):
        body = (
            "w = sys.stderr.write\n"
            "w('1.00MiB 0:00:01 [1.00MiB/s] [=] 5%\\r'); sys.stderr.flush(); time.sleep(0.2)\n"
            "w(\"cannot open 'tank/a': dataset does not exist\\r\"); sys.stderr.flush(); time.sleep(0.2)\n"
            "w('\\n'); sys.stderr.flush(); sys.exit(2)\n")
        result = self.run_child(body)
        self.assertTrue(result.missing_dataset_or_pool_detected)

    def test_password_prompt_after_progress_is_answered(self):
        body = (
            "sys.stderr.write('1.00MiB 0:00:01 [1.00MiB/s] [=] 5%\\r'); sys.stderr.flush()\n"
            "import getpass\n"
            "sys.exit(0 if getpass.getpass(\"backup@host's password: \") == 'example-pw' else 7)\n")
        result = self.run_child(body, password="example-pw")
        self.assertEqual(result.child.exitstatus, 0)

    def test_warning_after_progress_is_still_consumed_as_warning(self):
        body = (
            "sys.stderr.write('1.00MiB 0:00:01 [1.00MiB/s] [=] 5%\\r')\n"
            "sys.stderr.write('WARNING: Connection refused by optional cache; continuing\\n')\n"
            "sys.stderr.flush()\n")
        result = self.run_child(body)
        self.assertEqual(result.child.exitstatus, 0)

    def test_progress_refreshes_do_not_accumulate_in_the_search_buffer(self):
        sizes = []
        original = pexpect.spawn.expect

        def recording_expect(self, *args, **kwargs):
            # child.before holds every byte pexpect searched without a match.
            index = original(self, *args, **kwargs)
            sizes.append(len(self.before or ""))
            return index

        body = (
            "for i in range(3000):\n"
            "    sys.stderr.write('%d.00MiB 0:00:01 [17.1MiB/s] [=====>      ] 41%% ETA 0:01:00\\r' % i)\n"
            "    sys.stderr.flush()\n"
            "    if i % 50 == 0: time.sleep(0.001)\n"
            "sys.stderr.write('\\n')\n")
        with mock.patch.object(pexpect.spawn, "expect", recording_expect):
            result = self.run_child(body)
        self.assertEqual(result.child.exitstatus, 0)
        # 3000 refreshes are about 190 KB; unbounded growth would exceed this.
        self.assertLess(max(sizes), 20000)
        self.assertGreater(len(sizes), 100)  # refreshes were consumed incrementally
        self.assertEqual(result.transferred_bytes, 2999 * 1024 * 1024)


class EncodingTests(unittest.TestCase):

    def test_log_files_are_written_as_utf8_regardless_of_locale(self):
        # The default would follow the process locale (Latin-1/ASCII on some
        # hosts) while MailTo reads these files back as UTF-8.
        requested = []
        real_handler = logging.FileHandler

        def recording_handler(*args, **kwargs):
            requested.append(kwargs.get("encoding"))
            return real_handler(*args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            ctx = create_run_context(make_config(log_destination=td + "/"))
            with mock.patch("syncerate.logging_setup.logging.FileHandler", side_effect=recording_handler):
                logger = get_logger(ctx)
            try:
                self.assertEqual(requested, ["utf-8", "utf-8"])
                file_handlers = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
                self.assertEqual(len(file_handlers), 2)
                logger.error("Ugentlig backup æøå")
                for handler in file_handlers:
                    handler.flush()
                self.assertIn("æøå".encode("utf-8"), Path(ctx.log_file).read_bytes())
            finally:
                for handler in list(logger.handlers):
                    handler.close(); logger.removeHandler(handler)

    def test_failure_mail_is_sent_even_if_out_file_has_invalid_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = RunContext("t", td + "/", td + "/r.log", td + "/r.err", td + "/r.out")
            for name, data in (("r.log", b"log\n"), ("r.err", b"err\n"), ("r.out", b"bad \xff\xfe\n")):
                Path(td, name).write_bytes(data)
            sent = []
            with mock.patch("syncerate.notifications.send_mail",
                            side_effect=lambda *a, **k: sent.append(a) or (0, "")):
                MailTo(make_config(mail_option="ops@example.test"), ctx, make_logger(),
                       SynCoidFail=3, RuntimeSeconds=1.0, ErrorMessage="Unknown Syncoid crash")
            self.assertEqual(len(sent), 1)
            self.assertIn("bad", sent[0][1])

    def test_byte_order_mark_is_removed_from_dataset_lists(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "list"
            path.write_bytes(b"\xef\xbb\xbftank/one\r\ntank/two\r\n")
            self.assertEqual(read_dataset_list(str(path)), ["tank/one", "tank/two"])


class SystemActionMailDelayTests(unittest.TestCase):

    @mock.patch("syncerate.system_actions.subprocess.run")
    @mock.patch("syncerate.system_actions.time.sleep")
    def test_no_mail_delay_when_success_mail_is_disabled(self, sleep, run):
        run.return_value = mock.Mock(returncode=0)
        SystemAction(make_config(system_option="true", mail_option="ops@example.test",
                                 send_mail_on_success=False), make_logger())
        sleep.assert_not_called()
        run.assert_called_once()

    @mock.patch("syncerate.system_actions.subprocess.run")
    @mock.patch("syncerate.system_actions.time.sleep")
    def test_mail_delay_kept_when_success_mail_is_sent(self, sleep, run):
        run.return_value = mock.Mock(returncode=0)
        SystemAction(make_config(system_option="true", mail_option="ops@example.test"), make_logger())
        sleep.assert_called_once_with(120)


if __name__ == "__main__":
    unittest.main()
