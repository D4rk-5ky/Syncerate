"""End-to-end Syncerate tests against real ZFS pools, Sanoid/Syncoid and OpenSSH.

These tests run the real CLI (or the PyInstaller executable when
SYNCERATE_SANDBOX_BIN is set) inside the sandbox created by sandbox_env.sh.
They are skipped unless SYNCERATE_SANDBOX=1 and the sandbox is ready, so the
normal test suite (python -m unittest discover -s tests) is unaffected: this
directory has no __init__.py and is therefore not part of that discovery.

Run:  sudo SYNCERATE_SANDBOX=1 python3 -m unittest -v tests.sandbox.test_sandbox_e2e
"""

import glob
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sandbox_support import (  # noqa: E402
    DST_POOL, SANDBOX_USER, SRC_POOL, SSH_DIR, SSH_HOST, SSH_PORT, TINY_POOL, Case, datasets_below,
    destroy_tree, drop_ssh_transport, pkill, resume_supported, ssh_transport_pids, secret, snapshots_of, ssh_options, tree_digest, wait_for,
)

READY, REASON = __import__("sandbox_support").sandbox_ready()
HA_ENTITY_ID = re.compile(r"^(?!.+__)(?!_)[\da-z_]+(?<!_)\.(?!_)[\da-z_]+(?<!_)$")


@unittest.skipUnless(READY, REASON)
class SandboxTestCase(unittest.TestCase):
    """Base class: one isolated Case per test, always cleaned up."""

    def setUp(self):
        self.case = Case(self.id().rsplit(".", 1)[-1][5:40].replace("_", "-"))

    def tearDown(self):
        try:
            # Hidden internal errors must never pass unnoticed, whatever the exit code.
            for result in self.case.results:
                for marker in ("Traceback (most recent call last)", "--- Logging error ---"):
                    self.assertNotIn(marker, result.combined, f"hidden Python error in a run of {self.case.name}")
        finally:
            self.case.cleanup()

    def assertExit(self, result, expected):
        self.assertEqual(result.returncode, expected,
                         f"expected exit {expected}, got {result.returncode}\n--- stdout tail ---\n"
                         + "\n".join(result.stdout.splitlines()[-40:]) + "\n--- stderr ---\n" + result.stderr[-2000:])

    def assertNoSecret(self, result, value):
        self.assertTrue(value)
        self.assertNotIn(value, result.combined, "a credential leaked into terminal output or log files")


class ReplicationTests(SandboxTestCase):
    """Normal local replication paths."""

    def test_full_then_incremental_with_spaces_and_destination_args(self):
        c = self.case
        a = c.dataset("alpha", 6, files=3)
        b = c.dataset("data set", 2)  # dataset name containing a space
        c.write_config([(a, f"{c.dst}/alpha"), (b, f"{c.dst}/data set: --compress=none")],
                       mail="ops@example.test")
        first = c.run()
        self.assertExit(first, 0)
        self.assertEqual(tree_digest(a), tree_digest(f"{c.dst}/alpha"))
        self.assertEqual(tree_digest(b), tree_digest(f"{c.dst}/data set"))
        self.assertIn("Completed datasets :   2", first.stdout)
        self.assertIn("Failed datasets  :   0", first.stdout)
        self.assertEqual(len(first.mails), 1)
        self.assertIn("Successful Syncerate.py run", first.mails[0]["argv"][1])
        argv = first.mails[0]["argv"]
        attachments = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--attach"]
        self.assertEqual(sorted(Path(a).suffix for a in attachments), [".log", ".out"])
        self.assertTrue(all(Path(a).is_file() for a in attachments))
        # Byte accounting: about 8 MiB of random data was really sent.
        transferred = re.search(r"Data transferred :\s+([\d.]+) MB", first.stdout)
        self.assertIsNotNone(transferred, "transfer total missing or unavailable")
        self.assertTrue(7.5 <= float(transferred.group(1)) <= 12, transferred.group(0))
        # Incremental run sends only the new data. Syncoid names sync snapshots to
        # the second, so a second run of the same dataset must start a second later.
        c.add_data(a, 3)
        time.sleep(1.1)
        second = c.run()
        self.assertExit(second, 0)
        self.assertEqual(tree_digest(a), tree_digest(f"{c.dst}/alpha"))
        incremental = re.search(r"Data transferred :\s+([\d.]+) MB", second.stdout)
        self.assertIsNotNone(incremental)
        self.assertTrue(2.5 <= float(incremental.group(1)) <= 5, incremental.group(0))
        self.assertIn("Sending incremental", second.logs[[k for k in second.logs if k.endswith(".out")][0]])

    def test_recursive_replication_of_child_datasets(self):
        c = self.case
        parent = c.dataset("tree", 1)
        c.dataset("tree/child-a", 1)
        c.dataset("tree/child-b/grandchild", 1)
        c.write_config([(parent, f"{c.dst}/tree")], syncoid="syncoid -r SourceDataSet DestDataSet")
        self.assertExit(c.run(), 0)
        self.assertEqual(
            sorted(d.split("/", 2)[2] for d in datasets_below(f"{c.dst}/tree")),
            sorted(d.split("/", 2)[2] for d in datasets_below(parent)))

    def test_sanoid_snapshots_replicated_without_sync_snapshot(self):
        c = self.case
        ds = c.dataset("sanoid", 1)
        conf_dir = c.dir / "sanoid"
        conf_dir.mkdir()
        (conf_dir / "sanoid.conf").write_text(
            f"[{ds}]\n\tuse_template = sandbox\n\n[template_sandbox]\n"
            "\thourly = 2\n\tdaily = 1\n\tmonthly = 0\n\tyearly = 0\n\tautosnap = yes\n\tautoprune = yes\n",
            encoding="utf-8")
        (conf_dir / "sanoid.defaults.conf").write_text(
            Path("/usr/share/sanoid/sanoid.defaults.conf").read_text(encoding="utf-8"), encoding="utf-8")
        subprocess.run(["sanoid", f"--configdir={conf_dir}", "--take-snapshots"], check=True,
                       capture_output=True)
        taken = [s for s in snapshots_of(ds) if s.startswith("autosnap_")]
        self.assertTrue(taken, "sanoid did not create snapshots")
        c.write_config([(ds, f"{c.dst}/sanoid")], syncoid="syncoid --no-sync-snap SourceDataSet DestDataSet")
        self.assertExit(c.run(), 0)
        self.assertEqual(sorted(snapshots_of(f"{c.dst}/sanoid")), sorted(taken))
        self.assertFalse([s for s in snapshots_of(ds) if s.startswith("syncoid_")])

    def test_one_source_to_two_destinations(self):
        """Without distinct identifiers Syncerate warns; with them, repeated runs stay healthy."""
        c = self.case
        src = c.dataset("fanout", 1)
        subprocess.run(["zfs", "create", c.tiny], check=True)
        c.write_config([(src, f"{c.dst}/fanout"), (src, f"{c.tiny}/fanout")])
        dry = c.run("--dry-run")
        self.assertExit(dry, 0)
        self.assertIn("without a distinct --identifier", dry.stdout)
        c.write_config([(src, f"{c.dst}/fanout: --identifier=main"), (src, f"{c.tiny}/fanout: --identifier=offsite")])
        for run in range(3):
            if run:
                c.add_data(src, 0.2, f"run{run}.bin")
                time.sleep(1.1)
            result = c.run()
            self.assertExit(result, 0)
            self.assertNotIn("without a distinct --identifier", result.stdout)
        self.assertEqual(tree_digest(src), tree_digest(f"{c.dst}/fanout"))
        self.assertEqual(tree_digest(src), tree_digest(f"{c.tiny}/fanout"))

    def test_config_lists_and_logs_in_a_folder_with_spaces(self):
        """TOML, dataset lists and LogDestination inside a space-containing folder."""
        c = self.case
        ds = c.dataset("spaced", 1)
        c.write_config([(ds, f"{c.dst}/spaced")], mail="ops@example.test",
                       config_subdir="3 - example folder/Syncerate config")
        self.assertIn(" ", str(c.config_dir))
        dry = c.run("--dry-run")
        self.assertExit(dry, 0)
        result = c.run()
        self.assertExit(result, 0)
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/spaced"))
        self.assertTrue(any(name.endswith(".log") for name in result.logs))
        argv = result.mails[0]["argv"]
        attachments = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--attach"]
        self.assertTrue(attachments and all(" " in a and Path(a).is_file() for a in attachments))
        self.assertTrue((c.config_dir / "job.toml.lock").exists())

    def test_quiet_syncoid_reports_transfer_as_unavailable(self):
        c = self.case
        ds = c.dataset("quiet", 1)
        c.write_config([(ds, f"{c.dst}/quiet")], syncoid="syncoid --quiet SourceDataSet DestDataSet")
        result = c.run()
        self.assertExit(result, 0)
        self.assertIn("Data transferred :   Unavailable", result.stdout)

    def test_dry_run_changes_nothing(self):
        c = self.case
        ds = c.dataset("dry", 1)
        before = snapshots_of(ds)
        c.write_config([(ds, f"{c.dst}/dry")], system_action=f"touch {c.dir / 'marker'}")
        result = c.run("--dry-run")
        self.assertExit(result, 0)
        self.assertEqual(snapshots_of(ds), before)
        self.assertEqual(datasets_below(f"{c.dst}/dry"), [])
        self.assertFalse((c.dir / "marker").exists())
        self.assertIn("DRY RUN", result.stdout)

    def test_list_mismatch_transfers_nothing(self):
        c = self.case
        one = c.dataset("one", 1)
        two = c.dataset("two", 1)
        c.write_config([(one, f"{c.dst}/one"), (two, f"{c.dst}/other")])
        result = c.run()
        self.assertExit(result, 1)
        self.assertEqual(datasets_below(c.dst)[1:], [])
        self.assertFalse(snapshots_of(one))
        self.assertIn("DATASET VALIDATION FAILURE", result.stdout)

    def test_diverged_target_is_reported_as_failure(self):
        c = self.case
        ds = c.dataset("div", 1)
        subprocess.run(["zfs", "create", f"{c.dst}/div"], check=True)
        subprocess.run(["zfs", "snapshot", f"{c.dst}/div@unrelated"], check=True)
        c.write_config([(ds, f"{c.dst}/div")], mail="ops@example.test")
        result = c.run()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(snapshots_of(f"{c.dst}/div"), ["unrelated"])
        self.assertTrue(result.mails and "Error" in result.mails[0]["argv"][1])
        # Default (option omitted): unchanged stop with Syncoid's exit 2, but
        # the mail now names the refused pair (0.4.61).
        self.assertExit(result, 2)
        self.assertIn(f"Target {c.dst}/div exists but has no snapshots matching with {ds}!",
                      result.mails[0]["body"])

    def test_diverged_target_continues_with_option_and_still_fails(self):
        # ContinueOnNoMatchingSnapshots (0.4.61): the refused pair is left
        # untouched, the next pair replicates byte-identically, the run fails.
        c = self.case
        div = c.dataset("div2", 1)
        good = c.dataset("after-div", 2)
        subprocess.run(["zfs", "create", f"{c.dst}/div2"], check=True)
        subprocess.run(["zfs", "snapshot", f"{c.dst}/div2@unrelated"], check=True)
        marker = c.dir / "marker"
        c.write_config([(div, f"{c.dst}/div2"), (good, f"{c.dst}/after-div")],
                       mail="ops@example.test", system_action=f"touch {marker}",
                       runtime="ContinueOnNoMatchingSnapshots = true")
        result = c.run()
        self.assertExit(result, 2)
        self.assertEqual(snapshots_of(f"{c.dst}/div2"), ["unrelated"])
        self.assertEqual(tree_digest(good), tree_digest(f"{c.dst}/after-div"))
        self.assertFalse(marker.exists())
        self.assertIn("Target has no matching snapshots", result.mails[0]["argv"][1])
        self.assertIn(f"- {div} -> {c.dst}/div2", result.mails[0]["body"])


class SshTests(SandboxTestCase):
    """Remote endpoints over the sandbox OpenSSH server."""

    def test_remote_source_with_plain_key(self):
        c = self.case
        ds = c.dataset("remote-src", 2)
        c.write_config([(ds, f"{c.dst}/remote-src")],
                       syncoid=f"syncoid {ssh_options()} root@{SSH_HOST}:SourceDataSet DestDataSet")
        self.assertExit(c.run(), 0)
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/remote-src"))

    def test_remote_destination_with_encrypted_key_and_configured_passphrase(self):
        c = self.case
        ds = c.dataset("enc", 2)
        passphrase = secret("encrypted_key_passphrase")
        c.write_config([(ds, f"{c.dst}/enc")], password=passphrase,
                       syncoid=f"syncoid {ssh_options(key='id_encrypted')} SourceDataSet root@{SSH_HOST}:DestDataSet")
        result = c.run()
        self.assertExit(result, 0)
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/enc"))
        self.assertNoSecret(result, passphrase)

    def test_encrypted_key_without_configured_passphrase_fails_with_code_5(self):
        c = self.case
        ds = c.dataset("enc-no", 1)
        c.write_config([(ds, f"{c.dst}/enc-no")],
                       syncoid=f"syncoid {ssh_options(key='id_encrypted')} SourceDataSet root@{SSH_HOST}:DestDataSet")
        self.assertExit(c.run(), 5)
        self.assertEqual(datasets_below(f"{c.dst}/enc-no"), [])

    def test_private_ssh_agent_with_encrypted_key(self):
        c = self.case
        ds = c.dataset("agent", 2)
        passphrase = secret("encrypted_key_passphrase")
        agents_before = set(glob.glob("/tmp/syncerate-ssh-agent-*"))
        c.write_config([(ds, f"{c.dst}/agent")], password=passphrase, ssh="UseSSHAgent = true",
                       syncoid=f"syncoid {ssh_options(key='id_encrypted')} SourceDataSet root@{SSH_HOST}:DestDataSet")
        result = c.run()
        self.assertExit(result, 0)
        self.assertIn("SSH identity loaded into the isolated agent", result.stdout)
        self.assertEqual(set(glob.glob("/tmp/syncerate-ssh-agent-*")), agents_before)
        self.assertNoSecret(result, passphrase)

    def test_password_authentication_with_sudo_elevation(self):
        c = self.case
        ds = c.dataset("pw", 2)
        password = secret("sandbox_user_password")
        c.write_config([(ds, f"{c.dst}/pw")], password=password,
                       syncoid=f"syncoid {ssh_options(key=None)} --sshoption=PubkeyAuthentication=no "
                               f"SourceDataSet {SANDBOX_USER}@{SSH_HOST}:DestDataSet")
        result = c.run()
        self.assertExit(result, 0)
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/pw"))
        self.assertNoSecret(result, password)

    def test_wrong_password_fails_with_code_5(self):
        c = self.case
        ds = c.dataset("pw-bad", 1)
        c.write_config([(ds, f"{c.dst}/pw-bad")], password="definitely-not-the-password",
                       syncoid=f"syncoid {ssh_options(key=None)} --sshoption=PubkeyAuthentication=no "
                               f"SourceDataSet {SANDBOX_USER}@{SSH_HOST}:DestDataSet")
        self.assertExit(c.run(), 5)

    def test_unknown_host_key_prompt_is_answered(self):
        c = self.case
        ds = c.dataset("hostkey", 1)
        known_hosts = c.dir / "fresh_known_hosts"
        known_hosts.write_text("", encoding="utf-8")
        c.write_config([(ds, f"{c.dst}/hostkey")],
                       syncoid=f"syncoid {ssh_options(known_hosts=known_hosts)} --sshoption=StrictHostKeyChecking=ask "
                               f"root@{SSH_HOST}:SourceDataSet DestDataSet")
        self.assertExit(c.run(), 0)
        self.assertIn("ssh-ed25519", known_hosts.read_text(encoding="utf-8"))

    def test_connection_timeout_fails_with_code_6(self):
        c = self.case
        ds = c.dataset("timeout", 1)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)  # accepts TCP but never sends an SSH banner
        port = listener.getsockname()[1]
        try:
            c.write_config([(ds, f"{c.dst}/timeout")],
                           syncoid=f"syncoid --sshkey {SSH_DIR / 'id_plain'} --sshport {port} "
                                   f"--sshoption=ConnectTimeout=3 root@{SSH_HOST}:SourceDataSet DestDataSet")
            self.assertExit(c.run(timeout=120), 6)
        finally:
            listener.close()

    def test_typed_passphrase_with_password_ask(self):
        """PassWord = "Ask": Syncerate prompts on its terminal, then answers SSH."""
        import pexpect
        c = self.case
        ds = c.dataset("ask", 1)
        passphrase = secret("encrypted_key_passphrase")
        c.write_config([(ds, f"{c.dst}/ask")], password="Ask",
                       syncoid=f"syncoid {ssh_options(key='id_encrypted')} SourceDataSet root@{SSH_HOST}:DestDataSet")
        command = c.command()
        child = pexpect.spawn(command[0], command[1:], env=c.environment(), cwd=str(c.dir),
                              encoding="utf-8", codec_errors="replace", timeout=180)
        child.expect("password if needed")
        child.sendline(passphrase)
        child.expect(pexpect.EOF)
        child.close()
        self.assertEqual(child.exitstatus, 0, child.before[-3000:])
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/ask"))
        logs = "".join(p.read_text(encoding="utf-8", errors="replace") for p in (c.dir / "logs").iterdir())
        self.assertNotIn(passphrase, logs)

    def test_agent_identity_is_reloaded_after_lifetime_expiry(self):
        c = self.case
        first = c.dataset("expire-a", 8)
        second = c.dataset("expire-b", 1)
        passphrase = secret("encrypted_key_passphrase")
        c.write_config([(first, f"{c.dst}/expire-a"), (second, f"{c.dst}/expire-b")], password=passphrase,
                       ssh="UseSSHAgent = true\nSSHAgentKeyLifetimeSeconds = 2",
                       syncoid=f"syncoid --source-bwlimit=2m --sshkey={SSH_DIR / 'id_encrypted'} --sshport {SSH_PORT} "
                               f"--sshoption=UserKnownHostsFile={SSH_DIR / 'known_hosts'} "
                               f"SourceDataSet root@{SSH_HOST}:DestDataSet")
        result = c.run()
        self.assertExit(result, 0)
        self.assertIn("identity lifetime expired; reloading", result.stdout)
        self.assertEqual(tree_digest(second), tree_digest(f"{c.dst}/expire-b"))
        self.assertNoSecret(result, passphrase)

    def test_connection_refused_fails_with_code_7(self):
        c = self.case
        ds = c.dataset("refused", 1)
        c.write_config([(ds, f"{c.dst}/refused")],
                       syncoid=f"syncoid --sshkey {SSH_DIR / 'id_plain'} --sshport 2299 "
                               f"root@{SSH_HOST}:SourceDataSet DestDataSet")
        self.assertExit(c.run(), 7)


class ZfsFailureTests(SandboxTestCase):
    """Real ZFS failure modes and the configured continuation policies."""

    def missing_source_case(self, continue_on_missing):
        c = self.case
        good_after = c.dataset("after", 1)
        missing = f"{c.src}/does-not-exist"
        c.write_config([(missing, f"{c.dst}/does-not-exist"), (good_after, f"{c.dst}/after")],
                       mail="ops@example.test",
                       runtime=f"ContinueOnMissingDataset = {'true' if continue_on_missing else 'false'}")
        return c, c.run(), good_after

    def test_missing_source_dataset_stops_list_with_code_8(self):
        c, result, good_after = self.missing_source_case(False)
        self.assertExit(result, 8)
        self.assertEqual(datasets_below(f"{c.dst}/after"), [])
        self.assertIn("Missing ZFS dataset or pool", result.mails[0]["argv"][1])

    def test_missing_source_dataset_continue_runs_later_pairs(self):
        c, result, good_after = self.missing_source_case(True)
        self.assertExit(result, 8)
        self.assertEqual(tree_digest(good_after), tree_digest(f"{c.dst}/after"))
        self.assertIn("Completed datasets :   1", result.stdout)
        self.assertIn("Failed datasets  :   1", result.stdout)

    def test_missing_destination_parent_is_a_missing_dataset_failure(self):
        c = self.case
        ds = c.dataset("orphan", 1)
        c.write_config([(ds, f"{c.dst}/no-parent/orphan")])
        self.assertExit(c.run(), 8)

    def test_destination_out_of_space_is_fatal_code_12(self):
        c = self.case
        big = c.dataset("big", 120, files=4)
        later = c.dataset("later", 1)
        subprocess.run(["zfs", "create", c.tiny], check=True)
        c.write_config([(big, f"{c.tiny}/big"), (later, f"{c.dst}/later")], mail="ops@example.test",
                       runtime="ContinueOnMissingDataset = true\nRetryBrokenPipe = true")
        result = c.run()
        self.assertExit(result, 12)
        self.assertEqual(datasets_below(f"{c.dst}/later"), [])
        self.assertIn("out of space", result.mails[0]["argv"][1])

    def test_recursive_child_that_disappears_mid_run_fails_with_code_8(self):
        c = self.case
        parent = c.dataset("vanish", 10)
        doomed = c.dataset("vanish/doomed", 1)
        c.write_config([(parent, f"{c.dst}/vanish")],
                       syncoid="syncoid -r --source-bwlimit=2m SourceDataSet DestDataSet")
        removed = []

        def remove_child_during_parent_transfer():
            if wait_for(lambda: subprocess.run(["pgrep", "-f", f"zfs receive.*{c.dst}/vanish'?$"],
                                               capture_output=True).returncode == 0, 60):
                destroy_tree(doomed)
                removed.append(True)

        remover = threading.Thread(target=remove_child_during_parent_transfer)
        remover.start()
        result = c.run()
        remover.join()
        self.assertEqual(removed, [True])
        self.assertExit(result, 8)
        self.assertIn("dataset no longer exists", result.stdout)
        self.assertEqual(tree_digest(parent), tree_digest(f"{c.dst}/vanish"))

    def test_remote_destination_out_of_space_is_fatal_code_12(self):
        c = self.case
        big = c.dataset("rbig", 120, files=4)
        subprocess.run(["zfs", "create", c.tiny], check=True)
        c.write_config([(big, f"{c.tiny}/rbig")],
                       syncoid=f"syncoid {ssh_options()} SourceDataSet root@{SSH_HOST}:DestDataSet")
        self.assertExit(c.run(), 12)

    def test_resume_unsupported_stops_when_continue_without_resume_is_false(self):
        if resume_supported(SRC_POOL) and resume_supported(DST_POOL):
            self.skipTest("this ZFS supports resumable receive; warning path not reachable")
        c = self.case
        ds = c.dataset("noresume", 1)
        c.write_config([(ds, f"{c.dst}/noresume")], runtime="ContinueWithoutResume = false")
        self.assertExit(c.run(), 4)
        c.write_config([(ds, f"{c.dst}/noresume")], runtime="ContinueWithoutResume = true")
        self.assertExit(c.run(), 0)

    def broken_pipe_run(self, retry):
        c = self.case
        ds = c.dataset("pipe", 24, files=2)
        c.write_config([(ds, f"{c.dst}/pipe")],
                       runtime=f"RetryBrokenPipe = {'true' if retry else 'false'}\nBrokenPipeRetryCount = 1",
                       syncoid=f"syncoid --source-bwlimit=2m {ssh_options()} SourceDataSet root@{SSH_HOST}:DestDataSet")
        killed = []

        def drop_connection_once():
            target = f"{c.dst}/pipe"
            if wait_for(lambda: bool(ssh_transport_pids(target)), 60):
                time.sleep(2)
                killed.append(0 if drop_ssh_transport(target) else 1)

        killer = threading.Thread(target=drop_connection_once)
        killer.start()
        result = c.run()
        killer.join()
        self.assertEqual(killed, [0], "the SSH transport was not interrupted")
        return c, ds, result

    def test_dropped_ssh_connection_is_retried(self):
        c, ds, result = self.broken_pipe_run(retry=True)
        self.assertExit(result, 0)
        self.assertIn("Broken Pipe detected", result.stdout)
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/pipe"))

    def test_dropped_ssh_connection_without_retry_fails(self):
        c, ds, result = self.broken_pipe_run(retry=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RetryBrokenPipe is disabled", result.stdout)

    def broken_pipe_continue_run(self, max_datasets):
        """Drop every SSH attempt of the first pair; the second pair is never touched."""
        c = self.case
        ds = c.dataset("cpipe", 24, files=2)
        later = c.dataset("clater", 1)
        marker = c.dir / "action-ran"
        runtime = "RetryBrokenPipe = true\nBrokenPipeRetryCount = 1\nContinueOnBrokenPipe = true"
        if max_datasets:
            runtime += f"\nBrokenPipeMaxDatasets = {max_datasets}"
        c.write_config([(ds, f"{c.dst}/cpipe"), (later, f"{c.dst}/clater")],
                       mail="ops@example.test", system_action=f"touch {marker}", runtime=runtime,
                       syncoid=f"syncoid --source-bwlimit=2m {ssh_options()} SourceDataSet root@{SSH_HOST}:DestDataSet")
        drops = []
        done = threading.Event()
        target = f"{c.dst}/cpipe"

        def keep_dropping():
            while not done.is_set():
                if not wait_for(lambda: done.is_set() or bool(ssh_transport_pids(target)), 60):
                    continue
                if done.is_set():
                    return
                time.sleep(1)
                if drop_ssh_transport(target):
                    drops.append(1)
                wait_for(lambda: done.is_set() or not ssh_transport_pids(target), 30)

        killer = threading.Thread(target=keep_dropping)
        killer.start()
        try:
            result = c.run()
        finally:
            done.set()
            killer.join()
        self.assertGreaterEqual(len(drops), 2, "both attempts of the first pair must be interrupted")
        return c, later, marker, result

    def test_exhausted_broken_pipe_skips_pair_and_continues(self):
        c, later, marker, result = self.broken_pipe_continue_run(max_datasets=0)
        self.assertExit(result, 2)
        self.assertIn("Skipping this dataset pair and continuing", result.stdout)
        self.assertEqual(tree_digest(later), tree_digest(f"{c.dst}/clater"))
        self.assertIn("Completed datasets :   1", result.stdout)
        self.assertIn("Failed datasets  :   1", result.stdout)
        self.assertFalse(marker.exists(), "SystemAction must not run after a skipped pair")
        self.assertIn("Broken Pipe retries exhausted", result.mails[0]["argv"][1])
        self.assertIn(f"- {c.src}/cpipe -> {c.dst}/cpipe", result.mails[0]["body"])

    def test_broken_pipe_max_datasets_stops_the_run(self):
        c, later, marker, result = self.broken_pipe_continue_run(max_datasets=1)
        self.assertExit(result, 2)
        self.assertIn("BrokenPipeMaxDatasets = 1", result.stdout)
        self.assertEqual(datasets_below(f"{c.dst}/clater"), [])
        self.assertFalse(marker.exists())


class SafetyTests(SandboxTestCase):

    def test_second_run_of_same_config_is_rejected_while_first_runs(self):
        c = self.case
        ds = c.dataset("slow", 10)
        c.write_config([(ds, f"{c.dst}/slow")], mail="ops@example.test",
                       syncoid="syncoid --source-bwlimit=2m SourceDataSet DestDataSet")
        first = c.start()
        if not wait_for(lambda: subprocess.run(
                ["pgrep", "-f", f"zfs receive.*{c.dst}/slow"], capture_output=True).returncode == 0, 60):
            early = c.finish(first, timeout=120)
            self.fail(f"first run never reached its transfer (exit {early.returncode}):\n"
                      + "\n".join(early.stdout.splitlines()[-30:]))
        second = c.run()
        self.assertExit(second, 13)
        self.assertTrue(any("already running" in m["argv"][1] for m in second.mails))
        self.assertExit(c.finish(first), 0)
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/slow"))

    def test_cron_path_without_sbin_gives_clear_error_and_dry_run_warns(self):
        c = self.case
        ds = c.dataset("cron", 1)
        c.write_config([(ds, f"{c.dst}/cron")], mail="ops@example.test")
        cron_env = {"PATH": f"{c.dir / 'bin'}:/usr/bin:/bin"}
        dry = c.run("--dry-run", env=cron_env)
        self.assertExit(dry, 0)
        self.assertIn("NOT FOUND - a real run would fail", dry.stdout)
        real = c.run(env=cron_env)
        self.assertExit(real, 2)
        self.assertNotIn("Traceback", real.stdout)
        self.assertIn("use the absolute path in SyncoidCommand", real.stdout)
        # The documented fix works under the same PATH.
        c.write_config([(ds, f"{c.dst}/cron")], syncoid="/usr/sbin/syncoid SourceDataSet DestDataSet")
        self.assertExit(c.run(env=cron_env), 0)
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/cron"))

    def test_system_action_runs_only_after_real_success(self):
        c = self.case
        ds = c.dataset("action", 1)
        marker = c.dir / "marker"
        c.write_config([(ds, f"{c.dst}/action")], system_action=f"touch {marker}")
        self.assertExit(c.run(), 0)
        self.assertTrue(marker.exists())
        marker.unlink()
        c.write_config([(f"{c.src}/missing", f"{c.dst}/missing")], system_action=f"touch {marker}")
        self.assertExit(c.run(), 8)
        self.assertFalse(marker.exists())


class NotificationTests(SandboxTestCase):
    """Mail, legacy/JSON MQTT and live MQTT against a loopback broker."""

    def setUp(self):
        super().setUp()
        from tests.test_mqtt_compatibility import PacketBroker
        self.broker = PacketBroker()

    def tearDown(self):
        self.broker.close()
        super().tearDown()

    def mqtt_block(self, **extra):
        lines = [f'broker_address = "127.0.0.1"', f"broker_port = {self.broker.port}"]
        lines += [f"{k} = {json.dumps(v)}" for k, v in extra.items()]
        return "\n".join(lines)

    def test_legacy_and_json_mqtt_success_and_failure(self):
        c = self.case
        ds = c.dataset("mqtt", 1)
        block = self.mqtt_block(Use_MQTT=True, mqtt_topic=f"sandbox/{c.name}/state", mqtt_message="ON",
                                MQTT_JSON_Status=True, mqtt_json_topic=f"sandbox/{c.name}/json")
        block += f'\n[home_assistant]\nUse_HomeAssistant = true\nHomeAssistant_Available = "sandbox/{c.name}/available"'
        c.write_config([(ds, f"{c.dst}/mqtt")], mqtt=block)
        self.assertExit(c.run(), 0)
        messages = self.broker.snapshot()
        self.assertIn((f"sandbox/{c.name}/state", "ON", 0, True), messages)
        self.assertIn((f"sandbox/{c.name}/available", "online", 0, True), messages)
        status = [json.loads(p) for t, p, q, r in messages if t == f"sandbox/{c.name}/json"]
        self.assertEqual(status[-1]["status"], "success")
        c.write_config([(f"{c.src}/gone", f"{c.dst}/gone")], mqtt=block)
        self.assertExit(c.run(), 8)
        status = [json.loads(p) for t, p, q, r in self.broker.snapshot() if t == f"sandbox/{c.name}/json"]
        self.assertEqual((status[-1]["status"], status[-1]["exit_code"]), ("failure", 8))
        self.assertEqual(status[-1]["failed_datasets"][0]["source"], f"{c.src}/gone")

    def test_unreachable_live_broker_never_affects_the_backup(self):
        c = self.case
        ds = c.dataset("nobroker", 1)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        c.write_config([(ds, f"{c.dst}/nobroker")],
                       mqtt=f'broker_address = "127.0.0.1"\nbroker_port = {port}\nLiveMQTTEnabled = true')
        result = c.run()
        self.assertExit(result, 0)
        self.assertEqual(tree_digest(ds), tree_digest(f"{c.dst}/nobroker"))

    def test_live_mqtt_during_real_transfer(self):
        c = self.case
        one = c.dataset("live-one", 6)
        two = c.dataset("live-two", 1)
        block = self.mqtt_block(LiveMQTTEnabled=True, LiveHeartbeatSeconds=10, LiveNotifyStart=True)
        c.write_config([(one, f"{c.dst}/live-one"), (two, f"{c.dst}/live-two")], mqtt=block,
                       syncoid="syncoid --source-bwlimit=2m SourceDataSet DestDataSet",
                       system_action=f"touch {c.dir / 'marker'}")
        self.assertExit(c.run(), 0)
        messages = self.broker.snapshot()
        statuses = [json.loads(p) for t, p, q, r in messages if t.endswith("/status")]
        self.assertTrue(statuses)
        self.assertTrue(all(s["failed_datasets"] == 0 for s in statuses), [s["failed_datasets"] for s in statuses])
        last = [json.loads(p) for t, p, q, r in messages if t.endswith("/last_result")][-1]
        self.assertEqual((last["status"], last["completed_datasets"], last["failed_datasets"]), ("success", 2, 0))
        self.assertGreater(last["data_transferred_bytes"], 6 * 1024 * 1024)
        discovery = [json.loads(p) for t, p, q, r in messages if t.endswith("/config")]
        self.assertEqual(len(discovery), 13)
        self.assertTrue(all(HA_ENTITY_ID.match(d["default_entity_id"]) for d in discovery))
        events = [json.loads(p)["event"] for t, p, q, r in messages if t.endswith("/events")]
        self.assertEqual(events, ["started", "completed"])


if __name__ == "__main__":
    unittest.main()
