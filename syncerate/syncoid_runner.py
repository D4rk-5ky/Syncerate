"""Syncoid command construction, process monitoring, and safety handling."""

import logging
from collections import deque
import os
import pwd
import re
import shlex
import signal
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from getpass import getpass
from typing import Any, Callable, Optional, Sequence

import pexpect

from .config import validate_syncoid_command_template
from .logging_setup import format_broken_pipe_failures
from .errors import (
    EXIT_CONNECTION_REFUSED,
    EXIT_CONNECTION_TIMEOUT,
    EXIT_LIST_ERROR,
    EXIT_OK,
    EXIT_OUT_OF_SPACE,
    EXIT_PASSWORD_DENIED,
    EXIT_REPEATED_PATTERN,
    EXIT_SCRIPT_ERROR,
    EXIT_WARNING,
    SyncerateError,
)
from .models import (
    AppConfig,
    DatasetPair,
    MissingDatasetFailure,
    NoMatchingSnapshotsFailure,
    ReplicationSummary,
    RunContext,
    SSHAgentSession,
    SyncoidAttemptResult,
)


_TRANSFER_START_RE = re.compile(
    r"(?i)(?:INFO:\s*)?(?:"
    r"Sending oldest full snapshot|"
    r"Sending incremental|"
    r"Sending full|"
    r"Updating new target filesystem with incremental|"
    r"Resuming interrupted zfs send/receive|"
    r"--no-stream selected; sending newest full snapshot"
    r")"
)

# Syncoid uses 0 for a disappeared recursive child, 1 for some incremental
# failures, and 2 for initial/property-query failures. Never classify by exit
# code alone; matching missing-data output is also required.
_SYNCOID_MISSING_DATASET_EXIT_CODES = {0, 1, 2}

# A definitive non-warning missing dataset/pool error means the current
# replication pair cannot succeed. Give Syncoid a brief chance to unwind its
# pipeline normally, but do not let a stuck zfs send/receive, mbuffer, or SSH
# child block every later configured dataset forever.
_MISSING_DATASET_FINISH_TIMEOUT_SECONDS = 5.0

# Full English OpenZFS error lines, optionally wrapped by Syncoid. Exclude
# snapshot/bookmark names: a missing snapshot is not a missing dataset/pool.
_ZFS_NAME = r"'[^'@#\r\n]+'"
_ZFS_MISSING_DATASET_OR_POOL_TEXT = (
    # Syncoid prefixes vary by version: "CRITICAL ERROR:" (with an optional
    # getzfsvalue context) and, in Syncoid 2.2.0, a plain "ERROR:" for a
    # missing source dataset. The rest of the line must still be a definitive
    # missing-dataset/pool diagnostic, so other "ERROR:" lines never match.
    r"[ \t]*(?:(?:CRITICAL[ \t]+)?ERROR:[ \t]*(?:getzfsvalue[ \t]+[^\r\n]*?:[ \t]*)?)?"
    r"(?:"
    r"cannot (?:open|import) " + _ZFS_NAME
    + r": (?:dataset does not exist|no such pool(?: available| or dataset)?)"
    r"|cannot create " + _ZFS_NAME
    + r": (?:parent does not exist|no such pool " + _ZFS_NAME + r")"
    r"|cannot receive (?:new filesystem|incremental|resume) stream: "
    r"(?:destination " + _ZFS_NAME + r" does not exist|parent does not exist|no such pool " + _ZFS_NAME + r")"
    r")[ \t]*"
)
_ZFS_MISSING_DATASET_OR_POOL_RE = re.compile(
    _ZFS_MISSING_DATASET_OR_POOL_TEXT, re.IGNORECASE
)
# Match definitive, non-warning ZFS ENOSPC diagnostics from receive/create/write.
# A full line boundary prevents explanatory/debug text or partial output from
# triggering a destructive interruption of a still-healthy replication.
_ZFS_OUT_OF_SPACE_TEXT = (
    r"[ \t]*(?:"
    r"cannot receive(?: (?:resume|incremental|new filesystem|full) stream)?"
    r"|cannot (?:create|write to) " + _ZFS_NAME
    + r"):[ \t]*(?:out of space|no space left on device)[ \t]*"
)
_ZFS_OUT_OF_SPACE_RE = re.compile(_ZFS_OUT_OF_SPACE_TEXT, re.IGNORECASE)


_SYNCOID_MISSING_DATASET_WARNING_RE = re.compile(
    r"WARN(?:ING)?[ \t]*:?[ \t]+Skipping dataset \(dataset no longer exists\):"
    r"[ \t]+[^@#\r\n]+\.\.\.[ \t]*", re.IGNORECASE
)


# Syncoid's refusal to overwrite an existing target that shares no snapshot (or
# bookmark) with its source. Syncoid sets exit status 2 and, in recursive mode,
# still processes the remaining children. Exact wording, checked in upstream
# sanoid source (jimsalterjrs/sanoid, syncoid):
#   2.1.0/2.2.0: "CRITICAL ERROR: Target X exists but has no snapshots matching with Y!"
#   2.3.0:       "CRITICAL ERROR: " then a tab-indented "Target X exists but ..." line.
# Only the full "Target ... !" line is matched; dataset names may contain spaces.
_SYNCOID_NO_MATCHING_SNAPSHOTS_TEXT = (
    r"[ \t]*(?:CRITICAL[ \t]+ERROR:[ \t]*)?"
    r"Target[ \t]+[^\r\n]+?[ \t]+exists but has no snapshots matching with[ \t]+[^\r\n]+?![ \t]*"
)
_SYNCOID_NO_MATCHING_SNAPSHOTS_RE = re.compile(_SYNCOID_NO_MATCHING_SNAPSHOTS_TEXT)
# Syncoid uses exit status 2 for this refusal in every version checked above.
_SYNCOID_NO_MATCHING_SNAPSHOTS_EXIT_CODE = 2


def no_matching_snapshots_message(text: str) -> str:
    """Return the "Target ... !" sentence without Syncoid's CRITICAL ERROR prefix."""

    return re.sub(r"^\s*(?:CRITICAL[ \t]+ERROR:[ \t]*)?", "", text).strip()


_PV_PROGRESS_RE = re.compile(
    r"^\s*(?P<amount>\d+(?:[.,]\d+)?)\s*"
    r"(?P<unit>[KMGTPE]?i?B)\s+"
    r"\d+:\d{2}:\d{2}\s+\[",
    re.IGNORECASE,
)


_TRANSFER_ESTIMATE_RE = re.compile(
    r"\(~\s*(?P<amount>\d+(?:[.,]\d+)?)\s*(?P<unit>[KMGTPE]?i?B)\s*\)",
    re.IGNORECASE,
)
_PV_RATE_RE = re.compile(
    r"\[\s*(?P<amount>\d+(?:[.,]\d+)?)\s*(?P<unit>[KMGTPE]?i?B)/s\s*\]",
    re.IGNORECASE,
)


def pv_amount_to_bytes(amount_text: str, unit_text: str) -> int:
    """Convert one pv human-readable byte counter value to whole bytes."""

    amount = float(amount_text.replace(",", "."))
    unit = unit_text.upper()

    binary_units = {
        "B": 1,
        "KIB": 1024,
        "MIB": 1024**2,
        "GIB": 1024**3,
        "TIB": 1024**4,
        "PIB": 1024**5,
        "EIB": 1024**6,
    }
    decimal_units = {
        "KB": 1000,
        "MB": 1000**2,
        "GB": 1000**3,
        "TB": 1000**4,
        "PB": 1000**5,
        "EB": 1000**6,
    }

    if unit in binary_units:
        multiplier = binary_units[unit]
    elif unit in decimal_units:
        multiplier = decimal_units[unit]
    else:
        raise ValueError(f"Unsupported pv byte unit: {unit_text}")

    return max(0, round(amount * multiplier))


class TransferByteCounter:
    """Accumulate actual pv byte counters without double-counting progress refreshes."""

    def __init__(
        self, measurement_possible: bool = True,
        progress_callback: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self.progress_callback = progress_callback
        self.current_transfer = ""
        self.estimated_bytes: Optional[int] = None
        self.bytes_per_second: Optional[int] = None
        self.total_bytes = 0
        self.measurement_complete = measurement_possible
        self._current_transfer_active = False
        self._current_transfer_bytes = 0
        self._current_transfer_measured = False
        self._buffer = ""

    def _notify_progress(self) -> None:
        """Copy the latest stream measurement to monitoring; never abort replication."""
        if self.progress_callback is None:
            return
        measured = self._current_transfer_bytes if self._current_transfer_measured else None
        snapshot = {
            "current_transfer": self.current_transfer,
            "current_dataset_estimated_bytes": self.estimated_bytes,
            "current_dataset_transferred_bytes": measured,
            "current_dataset_progress_percent": (
                round(measured * 100 / self.estimated_bytes, 2)
                if measured is not None and self.estimated_bytes else None
            ),
            "current_dataset_bytes_per_second": self.bytes_per_second,
        }
        try:
            self.progress_callback(snapshot)
        except Exception:
            # Optional instrumentation must never alter a backup's result.
            logging.getLogger(__name__).warning("Live transfer progress callback failed; disabling it for this attempt")
            self.progress_callback = None

    def write(self, text: str) -> None:
        """Observe Pexpect reads immediately, independently of its error/prompt matcher."""
        self.feed(text)

    def flush(self) -> None:
        """Satisfy Pexpect's stream interface; incomplete read fragments stay buffered."""

    def _finish_current_transfer(self) -> None:
        """Commit the maximum observed pv value for the current Syncoid stream."""

        if not self._current_transfer_active:
            return

        if self._current_transfer_measured:
            self.total_bytes += self._current_transfer_bytes
        else:
            self.measurement_complete = False

        self._current_transfer_active = False
        self._current_transfer_bytes = 0
        self._current_transfer_measured = False

    def _start_transfer(self) -> None:
        """Finish the previous stream and begin tracking a new Syncoid stream."""

        self._finish_current_transfer()
        self._current_transfer_active = True

    def _process_line(self, line: str) -> None:
        """Consume one physical Syncoid/pv output line in stream order."""

        if _TRANSFER_START_RE.match(line.lstrip()):
            self._start_transfer()
            self.current_transfer = line.strip()
            estimate = _TRANSFER_ESTIMATE_RE.search(line)
            self.estimated_bytes = None
            self.bytes_per_second = None
            if estimate is not None:
                unit = estimate.group("unit")
                # Syncoid's readablebytes uses powers of 1024 even for KB/MB/GB.
                if len(unit) == 2:
                    unit = unit[0] + "iB"
                self.estimated_bytes = pv_amount_to_bytes(estimate.group("amount"), unit)
            self._notify_progress()

        progress_match = _PV_PROGRESS_RE.match(line)
        if progress_match is None:
            return

        if not self._current_transfer_active:
            # Be tolerant of Syncoid versions or custom output that omit a
            # recognized transfer heading while still using pv's byte counter.
            self._current_transfer_active = True

        transferred_bytes = pv_amount_to_bytes(
            progress_match.group("amount"),
            progress_match.group("unit"),
        )
        self._current_transfer_measured = True
        self._current_transfer_bytes = max(
            self._current_transfer_bytes,
            transferred_bytes,
        )
        rate = _PV_RATE_RE.search(line)
        self.bytes_per_second = (
            pv_amount_to_bytes(rate.group("amount"), rate.group("unit"))
            if rate is not None else None
        )
        self._notify_progress()

    def feed(self, text: str) -> None:
        """Consume streamed output, treating both CR and LF as pv line boundaries."""

        if not text:
            return

        combined = self._buffer + text
        parts = re.split(r"[\r\n]+", combined)
        self._buffer = parts.pop()

        for line in parts:
            self._process_line(line)

    def finish(self) -> tuple[int, bool]:
        """Flush the final partial line and return bytes plus completeness state."""

        if self._buffer:
            self._process_line(self._buffer)
            self._buffer = ""

        self._finish_current_transfer()
        return self.total_bytes, self.measurement_complete


def build_attempt_result(
    child: Any,
    modified_command: list[str],
    transfer_counter: TransferByteCounter,
    *,
    repeated_pattern: bool,
    ignored_missing_destroy_snapshot: bool,
    broken_pipe_detected: bool = False,
    missing_dataset_or_pool_detected: bool = False,
    missing_dataset_or_pool_messages: tuple[str, ...] = (),
    missing_dataset_cleanup_forced: bool = False,
    no_matching_snapshots_detected: bool = False,
    no_matching_snapshots_messages: tuple[str, ...] = (),
) -> SyncoidAttemptResult:
    """Finalize transfer accounting and build one Syncoid attempt result."""

    transferred_bytes, measurement_complete = transfer_counter.finish()
    return SyncoidAttemptResult(
        child=child,
        command=modified_command,
        repeated_pattern=repeated_pattern,
        ignored_missing_destroy_snapshot=ignored_missing_destroy_snapshot,
        broken_pipe_detected=broken_pipe_detected,
        missing_dataset_or_pool_detected=missing_dataset_or_pool_detected,
        missing_dataset_or_pool_messages=missing_dataset_or_pool_messages,
        missing_dataset_cleanup_forced=missing_dataset_cleanup_forced,
        no_matching_snapshots_detected=no_matching_snapshots_detected,
        no_matching_snapshots_messages=no_matching_snapshots_messages,
        transferred_bytes=transferred_bytes,
        transfer_measurement_complete=measurement_complete,
    )


def resolve_password(
    app_config: AppConfig,
    logger: logging.Logger,
) -> Optional[str]:
    """Resolve No, Ask, or a literal password/passphrase from the config."""

    password_option = app_config.password_option

    if password_option.upper() == "ASK":
        password = getpass("PLz. insert a desiret password if needed :    ")
        logger.info("")
        logger.info("----------")
        logger.info("")
        logger.info("The Password has been manualy added, not written to log")
        logger.info("")
        return password

    if password_option.upper() == "NO":
        logger.info("")
        logger.info("----------")
        logger.info("")
        logger.info("No password is in use")
        return None

    logger.info("")
    logger.info("----------")
    logger.info("")
    logger.info("Password is in the config file, not written to log")
    return password_option

def safe_text(value: Any) -> str:
    """Convert optional pexpect output values to safe text."""

    if value is None:
        return ""
    return str(value)



def log_failure_output_lines(
    logger: logging.Logger,
    text: str,
    *,
    heading: str,
    max_lines: int = 40,
) -> None:
    """Copy a bounded tail of raw child output into normal ERROR logging.

    Pexpect's raw logfile remains the complete `.out` stream.  This helper
    duplicates the useful failure context into `.err` so mail attachments and
    terminal logs show what Syncoid/ZFS/mbuffer actually printed without
    copying an unbounded progress stream.
    """

    physical_lines: deque[str] = deque(maxlen=max_lines)
    for match in re.finditer(r"[^\r\n]+", safe_text(text)):
        line = match.group(0).rstrip()
        if line.strip():
            physical_lines.append(line)

    if not physical_lines:
        return

    logger.error("%s", heading)
    for line in physical_lines:
        logger.error("%s", line)

def fail_out_of_space(child: Any, logger: logging.Logger, diagnostic: str) -> None:
    """Stop the failed Syncoid pipeline and raise a fatal, not-retriable error.

    Pexpect launches Syncoid in its own session.  If that isolation is still
    verifiable, signal *only* that process group so Syncoid's mbuffer/ssh/zfs
    descendants cannot outlive the failed receive.  Otherwise fall back to
    terminating only the known child, never an unrelated process group.
    """

    diagnostic = diagnostic.strip()
    logger.error("Fatal ZFS out-of-space error: %s", diagnostic)
    log_failure_output_lines(
        logger,
        safe_text(getattr(child, "before", "")),
        heading="Syncoid/ZFS/mbuffer output leading up to the out-of-space failure:",
    )
    captured_output = safe_text(getattr(child, "before", ""))
    own_group = False
    child_pid = getattr(child, "pid", None)
    if isinstance(child_pid, int) and child_pid > 0:
        try:
            own_group = os.getpgid(child_pid) == child_pid and os.getsid(child_pid) == child_pid
        except ProcessLookupError:
            # Syncoid may have exited between matching the line and cleanup.
            pass
        except OSError:
            logger.exception("Could not verify Syncoid process-group isolation")

    if own_group:
        try:
            os.killpg(child_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            logger.exception("Could not signal the failed Syncoid process group")

    try:
        child.terminate(force=True)
    except Exception:
        logger.exception("Could not terminate the out-of-space Syncoid child")

    if own_group:
        # TERM can leave child pipelines behind even after Syncoid has exited.
        # The verified, dedicated Pexpect session is the only group targeted.
        try:
            os.killpg(child_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            logger.exception("Could not finish cleaning up the failed Syncoid process group")

    close_child_logfile(child, logger)
    raise SyncerateError(
        f"ZFS receive/write failed because the destination ran out of space: {diagnostic}",
        EXIT_OUT_OF_SPACE,
        kind="known_child",
        child_before=captured_output,
        child_warning=diagnostic,
    )


def send_secret(
    child: Any,
    password: str,
    output_handle: Any,
    logging_enabled: bool,
    *,
    wait_for_noecho: bool = True,
) -> None:
    """Send a secret while suppressing it from an attached Pexpect logfile."""

    if logging_enabled:
        child.logfile = None

    try:
        if wait_for_noecho and not child.waitnoecho(timeout=3):
            raise SyncerateError(
                "Credential prompt did not disable terminal echo; refusing to send the secret.",
                EXIT_PASSWORD_DENIED,
                kind="script",
            )
        child.sendline(password)
    finally:
        if logging_enabled:
            child.logfile = output_handle


def extract_ssh_key_path(command_template: str) -> Optional[str]:
    """Return the last Syncoid --sshkey value from the configured command."""

    command_parts = shlex.split(command_template)
    identity_file: Optional[str] = None

    for index, argument in enumerate(command_parts):
        if argument == "--sshkey":
            if index + 1 >= len(command_parts):
                raise SyncerateError(
                    "UseSSHAgent is enabled, but --sshkey has no identity-file value.",
                    EXIT_SCRIPT_ERROR,
                    kind="script",
                )
            identity_file = command_parts[index + 1]
        elif argument.startswith("--sshkey="):
            identity_file = argument.split("=", 1)[1]

    return identity_file


def start_private_ssh_agent(
    app_config: AppConfig,
    logger: logging.Logger,
) -> SSHAgentSession:
    """Start one isolated foreground ssh-agent with a private per-run socket."""

    identity_file = extract_ssh_key_path(app_config.syncoid_command)
    if not identity_file:
        raise SyncerateError(
            "UseSSHAgent is enabled, but SyncoidCommand does not contain --sshkey.",
            EXIT_SCRIPT_ERROR,
            kind="script",
        )

    identity_file = os.path.expanduser(identity_file)
    if not os.path.isfile(identity_file):
        raise SyncerateError(
            f"UseSSHAgent identity file does not exist or is not a regular file: {identity_file}",
            EXIT_SCRIPT_ERROR,
            kind="script",
        )

    ssh_agent_path = shutil.which("ssh-agent")
    ssh_add_path = shutil.which("ssh-add")
    if ssh_agent_path is None or ssh_add_path is None:
        raise SyncerateError(
            "UseSSHAgent requires both ssh-agent and ssh-add from OpenSSH.",
            EXIT_SCRIPT_ERROR,
            kind="script",
        )

    temp_directory = tempfile.mkdtemp(prefix="syncerate-ssh-agent-")
    os.chmod(temp_directory, 0o700)
    socket_path = os.path.join(temp_directory, "agent.sock")

    environment = os.environ.copy()
    environment.pop("SSH_AUTH_SOCK", None)
    environment.pop("SSH_AGENT_PID", None)
    environment.pop("SSH_ASKPASS", None)
    environment["SSH_ASKPASS_REQUIRE"] = "never"

    process: Optional[subprocess.Popen[str]] = None
    try:
        process = subprocess.Popen(
            [
                ssh_agent_path,
                "-D",
                "-a",
                socket_path,
                "-t",
                str(app_config.ssh_agent_key_lifetime_seconds),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
            umask=0o077,
        )

        environment["SSH_AUTH_SOCK"] = socket_path
        environment["SSH_AGENT_PID"] = str(process.pid)

        deadline = time.monotonic() + 5
        while not os.path.exists(socket_path):
            if process.poll() is not None:
                stderr_text = ""
                if process.stderr is not None:
                    stderr_text = process.stderr.read().strip()
                raise SyncerateError(
                    "Private ssh-agent exited during startup"
                    + (f": {stderr_text}" if stderr_text else "."),
                    EXIT_SCRIPT_ERROR,
                    kind="script",
                )

            if time.monotonic() >= deadline:
                raise SyncerateError(
                    "Timed out waiting for the private ssh-agent socket.",
                    EXIT_SCRIPT_ERROR,
                    kind="script",
                )

            time.sleep(0.05)

        socket_stat = os.stat(socket_path)
        if not stat.S_ISSOCK(socket_stat.st_mode):
            raise SyncerateError(
                "Private ssh-agent path exists but is not a Unix-domain socket.",
                EXIT_SCRIPT_ERROR,
                kind="script",
            )

        os.chmod(socket_path, 0o600)

        logger.info("")
        logger.info("----------")
        logger.info("")
        logger.info("Started isolated per-run ssh-agent")
        logger.info("SSH identity file: %s", identity_file)
        logger.info(
            "Agent identity lifetime: %s seconds",
            app_config.ssh_agent_key_lifetime_seconds,
        )
        logger.info("")

        return SSHAgentSession(
            process=process,
            temp_directory=temp_directory,
            socket_path=socket_path,
            environment=environment,
            identity_file=identity_file,
            ssh_add_path=ssh_add_path,
            key_lifetime_seconds=app_config.ssh_agent_key_lifetime_seconds,
        )

    except Exception:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        shutil.rmtree(temp_directory, ignore_errors=True)
        raise


def add_identity_to_private_agent(
    session: SSHAgentSession,
    password: Optional[str],
    logger: logging.Logger,
) -> None:
    """Load the configured identity into the isolated agent using direct Pexpect."""

    child = pexpect.spawn(
        session.ssh_add_path,
        [
            "-q",
            "-t",
            str(session.key_lifetime_seconds),
            session.identity_file,
        ],
        timeout=30,
        encoding="utf-8",
        codec_errors="replace",
        env=session.environment,
    )

    passphrase_sent = False
    prompt_pattern = r"(?i)enter passphrase for [^\r\n]*:\s*"
    bad_passphrase_pattern = r"(?i)bad passphrase[^\r\n]*"

    while True:
        index = child.expect(
            [
                prompt_pattern,
                bad_passphrase_pattern,
                pexpect.EOF,
                pexpect.TIMEOUT,
            ]
        )

        if index == 0:
            if password is None:
                child.terminate(force=True)
                child.close()
                raise SyncerateError(
                    "The SSH identity requires a passphrase, but PassWord is set to No.",
                    EXIT_PASSWORD_DENIED,
                    kind="script",
                )

            if passphrase_sent:
                child.terminate(force=True)
                child.close()
                raise SyncerateError(
                    "ssh-add rejected the configured SSH-key passphrase.",
                    EXIT_PASSWORD_DENIED,
                    kind="script",
                )

            send_secret(child, password, None, False)
            passphrase_sent = True
            continue

        if index == 1:
            child.terminate(force=True)
            child.close()
            raise SyncerateError(
                "ssh-add rejected the configured SSH-key passphrase.",
                EXIT_PASSWORD_DENIED,
                kind="script",
            )

        if index == 2:
            child.close()
            if child.exitstatus != EXIT_OK:
                raise SyncerateError(
                    "ssh-add could not load the configured SSH identity into the private agent.",
                    EXIT_PASSWORD_DENIED,
                    kind="script",
                )

            logger.info("SSH identity loaded into the isolated agent")
            return

        child.terminate(force=True)
        child.close()
        raise SyncerateError(
            "Timed out while loading the SSH identity into the private agent.",
            EXIT_CONNECTION_TIMEOUT,
            kind="script",
        )


def private_agent_has_identity(session: SSHAgentSession) -> bool:
    """Return whether the isolated agent currently contains an identity."""

    if session.process.poll() is not None:
        raise SyncerateError(
            "The private ssh-agent exited before replication completed.",
            EXIT_SCRIPT_ERROR,
            kind="script",
        )

    try:
        result = subprocess.run(
            [session.ssh_add_path, "-l"],
            env=session.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
    except subprocess.TimeoutExpired as exc:
        raise SyncerateError(
            "Timed out while checking the private ssh-agent identity.",
            EXIT_SCRIPT_ERROR,
            kind="script",
        ) from exc

    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False

    raise SyncerateError(
        "ssh-add could not query the private ssh-agent.",
        EXIT_SCRIPT_ERROR,
        kind="script",
    )


def ensure_private_agent_identity(
    session: SSHAgentSession,
    password: Optional[str],
    logger: logging.Logger,
) -> None:
    """Reload the one private-agent identity if its bounded lifetime expired."""

    if private_agent_has_identity(session):
        return

    logger.info(
        "Private ssh-agent identity lifetime expired; reloading the configured key before the next dataset."
    )
    add_identity_to_private_agent(session, password, logger)


def stop_private_ssh_agent(
    session: SSHAgentSession,
    logger: logging.Logger,
) -> None:
    """Delete agent identities, terminate the private agent, and remove its socket."""

    try:
        subprocess.run(
            [session.ssh_add_path, "-D"],
            env=session.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
    except Exception:
        logger.warning("Could not explicitly remove identities from the private ssh-agent")

    try:
        if session.process.poll() is None:
            session.process.terminate()
            try:
                session.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                session.process.kill()
                session.process.wait(timeout=3)
    except Exception:
        logger.exception("Could not terminate the private ssh-agent cleanly")
    finally:
        shutil.rmtree(session.temp_directory, ignore_errors=True)
        logger.info("Private ssh-agent stopped and its temporary socket directory removed")


@contextmanager
def private_ssh_agent(
    app_config: AppConfig,
    password: Optional[str],
    logger: logging.Logger,
):
    """Yield an isolated agent session when UseSSHAgent is enabled."""

    if not app_config.use_ssh_agent:
        yield None
        return

    session = start_private_ssh_agent(app_config, logger)
    try:
        add_identity_to_private_agent(session, password, logger)
        yield session
    finally:
        stop_private_ssh_agent(session, logger)

def close_child_logfile(
    child: Any,
    logger: Optional[logging.Logger] = None,
) -> None:
    """Flush and close a pexpect logfile without closing the child process."""

    if child is None:
        return

    logfile = getattr(child, "logfile", None)
    if logfile is None:
        return

    try:
        logfile.flush()
        logfile.close()
    except Exception:
        if logger is not None:
            logger.exception("Could not close pexpect logfile cleanly")
    finally:
        child.logfile = None

def die(
    child: Any = None,
    errstr: Optional[str] = None,
    error_code: Optional[int] = None,
    SynCoidFail: Optional[int] = None,
    MQTT_Fail: Optional[int] = None,
    SynCoidFailChild: Any = None,
    logger: Optional[logging.Logger] = None,
) -> None:
    """Convert the old internal exit paths into one SyncerateError exception."""

    if error_code is not None:
        exit_code = int(error_code)
    elif SynCoidFail is not None:
        exit_code = int(SynCoidFail)
    elif MQTT_Fail is not None:
        exit_code = int(MQTT_Fail)
    else:
        exit_code = EXIT_LIST_ERROR

    if child is not None:
        child_before = safe_text(getattr(child, "before", ""))
        child_warning = safe_text(getattr(child, "after", "")) + safe_text(
            getattr(child, "buffer", "")
        )

        try:
            child.terminate(force=True)
        except Exception:
            if logger is not None:
                logger.exception("Could not terminate child process cleanly")

        close_child_logfile(child, logger)

        raise SyncerateError(
            errstr or "Known Syncoid error",
            exit_code,
            kind="known_child",
            child_before=child_before,
            child_warning=child_warning,
        )

    if SynCoidFail is not None:
        syncoid_before = ""
        if SynCoidFailChild is not None:
            syncoid_before = safe_text(getattr(SynCoidFailChild, "before", ""))

        raise SyncerateError(
            "Unknown Syncoid crash",
            exit_code,
            kind="syncoid",
            syncoid_before=syncoid_before,
        )

    if MQTT_Fail is not None:
        raise SyncerateError(
            "MQTT error",
            exit_code,
            kind="mqtt",
        )

    raise SyncerateError(
        errstr or "Script error",
        exit_code,
        kind="script",
    )

def log_command_debug(command_list: list[str], logger: logging.Logger) -> None:
    """Log shell-style, raw-list, and argument-by-argument command views."""

    logger.info("")
    logger.info("Syncoid command debug:")
    logger.info("")
    logger.info("Shell-style command:")
    logger.info("%s", shlex.join(command_list))
    logger.info("")
    logger.info("Raw Python argv:")
    logger.info("%r", command_list)
    logger.info("")
    logger.info("Individual arguments:")
    logger.info("Argument count: %s", len(command_list))

    for number, argument in enumerate(command_list):
        logger.info("argv[%s] = %r", number, argument)

    logger.info("")

def build_syncoid_command(
    command_template: str,
    source_dataset: str,
    destination_dataset: str,
    extra_args: Optional[Sequence[str]] = None,
) -> list[str]:
    """Build a safe argv-style command while preserving dataset spaces."""

    if extra_args is None:
        extra_args = []

    validate_syncoid_command_template(command_template)
    command_parts = shlex.split(command_template)
    command_parts = [
        part.replace("SourceDataSet", source_dataset).replace(
            "DestDataSet",
            destination_dataset,
        )
        for part in command_parts
    ]
    command_parts.extend(extra_args)
    return command_parts

def format_dry_run_report(
    app_config: AppConfig,
    dataset_pairs: Sequence[DatasetPair],
) -> str:
    """Return the non-destructive execution plan shown for ``--dry-run``."""

    success_mail = app_config.mail_enabled and app_config.send_mail_on_success
    success_mqtt = (
        (app_config.use_mqtt or app_config.mqtt_json_status)
        and app_config.send_mqtt_on_success
    )
    failure_mail = app_config.mail_enabled
    failure_mqtt = app_config.use_mqtt or app_config.mqtt_json_status
    template_parts = shlex.split(app_config.syncoid_command)
    executable = find_syncoid_executable(template_parts)
    executable_text = (
        executable if executable is not None
        else f"NOT FOUND - a real run would fail. {missing_syncoid_message(template_parts[0])}"
    )

    lines = [
        "Dry run report",
        "",
        "NO REPLICATION WAS PERFORMED.",
        "Syncoid was not started, credentials were not requested, a private ssh-agent was not started, and SystemAction was not executed.",
        "",
        f"Dataset pairs planned :   {len(dataset_pairs)}",
        f"Success email        :   {'enabled' if success_mail else 'disabled'}",
        f"Success MQTT report  :   {'enabled' if success_mqtt else 'disabled'}",
        f"Failure email        :   {'enabled' if failure_mail else 'disabled'}",
        f"Failure MQTT         :   {'enabled' if failure_mqtt else 'disabled'}",
        f"Syncoid executable   :   {executable_text}",
        f"Broken Pipe policy   :   {broken_pipe_policy_text(app_config)}",
        *(f"WARNING              :   {warning}" for warning in shared_source_warnings(app_config, dataset_pairs)),
        *(f"WARNING              :   {warning}" for warning in broken_pipe_policy_warnings(app_config)),
        "",
        "Planned Syncoid commands:",
    ]

    for number, dataset_pair in enumerate(dataset_pairs, start=1):
        command = build_syncoid_command(
            app_config.syncoid_command,
            dataset_pair.source,
            dataset_pair.destination,
            dataset_pair.extra_arguments,
        )
        lines.extend(
            [
                "",
                f"{number}. {dataset_pair.source} -> {dataset_pair.destination}",
                f"   {shlex.join(command)}",
            ]
        )

    return "\n".join(lines)


def _syncoid_identifier(command: Sequence[str]) -> Optional[str]:
    """Return the last ``--identifier`` value in a Syncoid argv, if any."""

    identifier: Optional[str] = None
    for index, argument in enumerate(command):
        if argument == "--identifier" and index + 1 < len(command):
            identifier = command[index + 1]
        elif argument.startswith("--identifier="):
            identifier = argument.split("=", 1)[1]
    return identifier


def shared_source_warnings(
    app_config: AppConfig, dataset_pairs: Sequence[DatasetPair]
) -> list[str]:
    """Warn when one source is replicated to several destinations unsafely.

    Syncoid names its sync snapshot ``syncoid_<host>_<time to the second>``
    and prunes older ones of the same name pattern. Two pairs with the same
    source therefore collide when they start within one second ("dataset
    already exists"), and each run deletes the other destination's incremental
    base. A distinct ``--identifier`` per destination, or ``--no-sync-snap``,
    avoids both. Found by the 0.4.57 sandbox run; reported, not enforced, so
    existing configurations keep working.
    """

    by_source: dict[str, list[tuple[DatasetPair, list[str]]]] = {}
    for pair in dataset_pairs:
        command = build_syncoid_command(
            app_config.syncoid_command, pair.source, pair.destination, pair.extra_arguments
        )
        by_source.setdefault(pair.source, []).append((pair, command))

    warnings = []
    for source, entries in by_source.items():
        if len(entries) < 2:
            continue
        uses_sync_snapshots = [e for e in entries if "--no-sync-snap" not in e[1]]
        identifiers = [_syncoid_identifier(command) for _, command in uses_sync_snapshots]
        if len(uses_sync_snapshots) < 2 or (
            None not in identifiers and len(set(identifiers)) == len(identifiers)
        ):
            continue
        destinations = ", ".join(pair.destination for pair, _ in entries)
        warnings.append(
            f"Source {source} is replicated to {len(entries)} destinations ({destinations}) "
            "without a distinct --identifier for each. Syncoid's sync snapshots can then "
            "collide (\"dataset already exists\") and each run can delete the other "
            "destination's incremental base. Add a different --identifier=NAME to each of "
            "these destination lines (for example \"backup/data: --identifier=offsite\"), "
            "or use --no-sync-snap with Sanoid-managed snapshots."
        )
    return warnings


def find_syncoid_executable(
    command: Sequence[str], environment: Optional[dict[str, str]] = None
) -> Optional[str]:
    """Return the executable that would run for ``command[0]``, or None.

    Uses the same PATH the child will receive. Scheduled jobs often run with a
    short PATH (cron uses /usr/bin:/bin), while packaged Syncoid lives in
    /usr/sbin, so a bare "syncoid" can be missing there.
    """

    if not command:
        return None
    program = command[0]
    if "/" in program:
        return program if os.path.isfile(program) and os.access(program, os.X_OK) else None
    search_path = (environment or os.environ).get("PATH", os.defpath)
    return shutil.which(program, path=search_path)


def missing_syncoid_message(program: str, environment: Optional[dict[str, str]] = None) -> str:
    """Explain an unavailable Syncoid executable and how to fix it."""

    search_path = (environment or os.environ).get("PATH", os.defpath)
    return (
        f"The Syncoid executable {program!r} from SyncoidCommand was not found or is not "
        f"executable (PATH={search_path}). Scheduled jobs such as cron often use a shorter "
        "PATH than an interactive shell; use the absolute path in SyncoidCommand, for "
        "example /usr/sbin/syncoid."
    )


def effective_user_name() -> str:
    """Return the username belonging to Syncerate's effective local UID."""

    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except (KeyError, OSError):
        return f"UID {os.geteuid()}"

def read_warning_line(child: Any, prefix: str) -> str:
    """Consume a warning through its line ending or EOF before classifying it.

    Reading the complete line prevents error-like words inside a warning from
    reaching the error/prompt matchers, including when output arrives in chunks.
    Pexpect still writes the raw output to the configured child logfile.
    """

    child.expect([r"[\r\n]", pexpect.EOF])
    return prefix + safe_text(child.before)


def ssh_command(
    syncoid_command: list[str],
    password: Optional[str],
    run_context: RunContext,
    logger: logging.Logger,
    retry_broken_pipe: bool = False,
    process_env: Optional[dict[str, str]] = None,
    continue_without_resume: bool = True,
    transfer_callback: Optional[Callable[[dict[str, Any]], None]] = None,
) -> SyncoidAttemptResult:
    """Start and monitor one Syncoid process and return explicit flags."""

    repeated_pattern = False
    ignored_missing_destroy_snapshot = False
    stale_resume_recovery_active = False
    stale_resume_reset_announced = False
    broken_pipe_detected = False
    missing_dataset_or_pool_detected = False
    missing_dataset_or_pool_messages: list[str] = []
    missing_dataset_finish_deadline: Optional[float] = None
    missing_dataset_cleanup_forced = False
    no_matching_snapshots_detected = False
    no_matching_snapshots_messages: list[str] = []
    modified_command = list(syncoid_command)
    transfer_counter = TransferByteCounter(
        measurement_possible="--quiet" not in modified_command,
        progress_callback=transfer_callback,
    )

    logger.info("")
    logger.info(
        "Local Syncoid process identity: %s (effective UID %s)",
        effective_user_name(),
        os.geteuid(),
    )
    logger.info(
        "Local ZFS commands inherit this identity; remote ZFS commands use the SSH user in the dataset endpoint."
    )
    logger.info("")

    if run_context.logging_enabled:
        assert run_context.output_file is not None
        with open(run_context.output_file, "a", encoding="utf-8") as output_file:
            for line in ["", "----------", ""]:
                output_file.write(line + "\n")

    try:
        child = pexpect.spawn(
            syncoid_command[0],
            syncoid_command[1:],
            timeout=None,
            encoding="utf-8",
            # Syncoid relays SSH banners, remote shell and ZFS text that is not
            # guaranteed to be UTF-8. One undecodable byte must not abort the run.
            codec_errors="replace",
            env=process_env,
        )
    except pexpect.ExceptionPexpect as exc:
        # Previously an unhandled traceback ("Unhandled script error").
        message = missing_syncoid_message(syncoid_command[0], process_env)
        logger.error("%s", message)
        raise SyncerateError(message, EXIT_SCRIPT_ERROR, kind="script") from exc

    # Read-only observation sees bytes while expect() is waiting for an error
    # or EOF. It neither consumes matches nor introduces a timeout. logfile_read
    # excludes sent passwords; the original raw logfile remains unchanged.
    child.logfile_read = transfer_counter
    transfer_counter._notify_progress()  # Clear a previous attempt, including retries.

    output_handle = None
    if run_context.logging_enabled:
        assert run_context.output_file is not None
        output_handle = open(run_context.output_file, "a", encoding="utf-8")
        child.logfile = output_handle

    PATTERN_WARNING = 0
    PATTERN_HOSTKEY = 1
    PATTERN_NO_DESTROY_SNAP = 2
    PATTERN_PERMISSION_DENIED = 3
    PATTERN_TIMEOUT = 4
    PATTERN_REFUSED = 5
    PATTERN_PASSPHRASE = 6
    PATTERN_EOF = 7
    PATTERN_STALE_RESUME_SOURCE = 8
    PATTERN_FRESH_SEND = 9
    PATTERN_BROKEN_PIPE = 10
    PATTERN_ZFS_MISSING_DATASET_OR_POOL = 11
    PATTERN_PASSWORD = 12
    PATTERN_ZFS_OUT_OF_SPACE = 13
    PATTERN_MISSING_DATASET_FINISH_TIMEOUT = 14
    PATTERN_NO_MATCHING_SNAPSHOTS = 15
    PATTERN_PROGRESS_REFRESH = 16

    # Match a warning prefix before any prompt/error on the same line, then
    # consume that entire line. Warnings cannot be mistaken for nested errors.
    #
    # PATTERN_PROGRESS_REFRESH consumes text up to a lone carriage return that
    # is followed by more output (pv/mbuffer redraws). Without it, pexpect
    # keeps every unmatched progress refresh in its buffer and re-scans the
    # whole buffer on each read, so CPU use grows with transfer duration.
    # It is listed last: any other pattern starting at or before the same
    # position wins, and none of the other patterns can span a lone CR.
    # "\r\n" line endings are never consumed by it. The raw .out logfile and
    # the transfer byte counter still receive all output unchanged.
    patterns = [
        r"(?im)(?:^|[\r\n])[ \t]*(?:WARN|WARNING)(?=[ \t:\r\n]):?",
        "Are you sure you want to continue connecting",
        "could not find any snapshots to destroy; check snapshot names.",
        "Permission denied",
        "Connection timed out",
        "Connection refused",
        r"(?im)(?:^|[\r\n])[^\r\n]*\benter passphrase for [^\r\n]*:\s*",
        pexpect.EOF,
        r"(?i)used in the initial send no longer exists",
        r"(?i)INFO: Sending (?:incremental|full)",
        r"(?i)broken pipe",
        r"(?im)(?:^|[\r\n])" + _ZFS_MISSING_DATASET_OR_POOL_TEXT + r"(?=[\r\n])",
        r"(?im)(?:^|[\r\n])[^\r\n]*\bpassword:\s*$",
        r"(?im)(?:^|[\r\n])" + _ZFS_OUT_OF_SPACE_TEXT + r"(?=[\r\n])",
        pexpect.TIMEOUT,
        r"(?im)(?:^|[\r\n])" + _SYNCOID_NO_MATCHING_SNAPSHOTS_TEXT + r"(?=[\r\n])",
        r"\r(?=[^\r\n])",
    ]

    max_pattern_executions = 5
    repeat_guarded_patterns = {
        PATTERN_HOSTKEY,
        PATTERN_PASSPHRASE,
        PATTERN_PASSWORD,
    }
    pattern_count = {index: 0 for index in repeat_guarded_patterns}

    while True:
        expect_timeout = None
        if missing_dataset_finish_deadline is not None:
            expect_timeout = max(
                0.0,
                missing_dataset_finish_deadline - time.monotonic(),
            )
        index = child.expect(patterns, timeout=expect_timeout)

        if index in repeat_guarded_patterns:
            pattern_count[index] += 1

        if (
            index in repeat_guarded_patterns
            and pattern_count[index] > max_pattern_executions
        ):
            logger.error("")
            logger.error(
                "Pattern '%s' has been executed more than %s times.",
                patterns[index],
                max_pattern_executions,
            )
            logger.error("")
            repeated_pattern = True
            break

        if index == PATTERN_PROGRESS_REFRESH:
            # Already observed by the .out logfile and transfer counter.
            continue

        if index == PATTERN_WARNING:
            warning_text = read_warning_line(child, safe_text(child.after)).strip()
            if _SYNCOID_MISSING_DATASET_WARNING_RE.fullmatch(warning_text):
                missing_dataset_or_pool_detected = True
                if warning_text not in missing_dataset_or_pool_messages:
                    missing_dataset_or_pool_messages.append(warning_text)
                logger.error("Syncoid reported a disappeared dataset: %s", warning_text)
                logger.error("Recording this pair as failed; waiting for Syncoid to finish before continuing the list.")
            elif re.search(
                r"(?i)^WARN(?:ING)?[ \t]*:?[ \t]*ZFS resume feature not available\b",
                warning_text,
            ):
                logger.warning("%s", warning_text)
                if not continue_without_resume:
                    die(
                        child,
                        "ERROR! Syncoid resume support is unavailable and "
                        "ContinueWithoutResume is disabled.\n" + warning_text,
                        EXIT_WARNING,
                        logger=logger,
                    )
                logger.warning(
                    "ContinueWithoutResume is enabled; waiting for Syncoid's real exit status."
                )
            elif re.search(
                r"(?i)^WARN(?:ING)?[ \t]*:?[ \t]*resetting partially receive state because the snapshot source no longer exists",
                warning_text,
            ):
                # Silent recovery bookkeeping only: this warning never becomes
                # a failure or a separately logged warning. Keep the existing
                # treatment of a subsequent non-warning Broken Pipe during reset.
                stale_resume_recovery_active = True
                stale_resume_reset_announced = True
            continue

        elif index == PATTERN_HOSTKEY:
            child.sendline("yes")

        elif index == PATTERN_NO_DESTROY_SNAP:
            logger.info("")
            logger.info("----------")
            logger.info("")
            logger.info(
                "Syncoid wanted to delete a syncoid-created snapshot that no longer exists."
            )
            logger.info("This can happen when multiple hosts share the same datasets.")
            logger.info("Marking this as non-fatal and continuing until Syncoid exits.")
            logger.info("")
            ignored_missing_destroy_snapshot = True
            continue

        elif index == PATTERN_PERMISSION_DENIED:
            die(
                child=child,
                errstr="ERROR! Incorrect password or SSH permission denied.",
                error_code=EXIT_PASSWORD_DENIED,
                logger=logger,
            )

        elif index == PATTERN_TIMEOUT:
            die(
                child,
                "ERROR! Connection timed out.",
                EXIT_CONNECTION_TIMEOUT,
                logger=logger,
            )

        elif index == PATTERN_REFUSED:
            die(
                child,
                "ERROR! Connection refused.",
                EXIT_CONNECTION_REFUSED,
                logger=logger,
            )

        elif index == PATTERN_PASSPHRASE:
            if password is None:
                die(
                    child,
                    "ERROR! Password/passphrase prompt appeared, but PassWord is set to NO.",
                    EXIT_PASSWORD_DENIED,
                    logger=logger,
                )

            send_secret(
                child,
                password,
                output_handle,
                run_context.logging_enabled,
                wait_for_noecho=False,
            )

        elif index == PATTERN_EOF:
            if missing_dataset_or_pool_detected:
                log_failure_output_lines(
                    logger,
                    safe_text(child.before),
                    heading="Additional Syncoid/ZFS/mbuffer output before the failed attempt exited:",
                )

            # A final diagnostic need not have a newline. Preserve fatal
            # ENOSPC even if Syncoid exits before emitting its line ending.
            for line in safe_text(child.before).splitlines():
                if _ZFS_OUT_OF_SPACE_RE.fullmatch(line):
                    fail_out_of_space(child, logger, line)
                if _SYNCOID_NO_MATCHING_SNAPSHOTS_RE.fullmatch(line):
                    no_matching_snapshots_detected = True
                    message = no_matching_snapshots_message(line)
                    if message not in no_matching_snapshots_messages:
                        no_matching_snapshots_messages.append(message)
                if _ZFS_MISSING_DATASET_OR_POOL_RE.fullmatch(line):
                    missing_dataset_or_pool_detected = True
                    message = line.strip()
                    if message not in missing_dataset_or_pool_messages:
                        missing_dataset_or_pool_messages.append(message)
            close_child_logfile(child, logger)
            return build_attempt_result(
                child,
                modified_command,
                transfer_counter,
                repeated_pattern=repeated_pattern,
                ignored_missing_destroy_snapshot=ignored_missing_destroy_snapshot,
                missing_dataset_or_pool_detected=missing_dataset_or_pool_detected,
                missing_dataset_or_pool_messages=tuple(missing_dataset_or_pool_messages),
                missing_dataset_cleanup_forced=missing_dataset_cleanup_forced,
                no_matching_snapshots_detected=no_matching_snapshots_detected,
                no_matching_snapshots_messages=tuple(no_matching_snapshots_messages),
            )

        elif index == PATTERN_STALE_RESUME_SOURCE:
            stale_resume_recovery_active = True
            stale_resume_reset_announced = False

            logger.warning("")
            logger.warning("----------")
            logger.warning("")
            logger.warning(
                "Syncoid reported that the source snapshot required by the interrupted receive no longer exists."
            )
            logger.warning(
                "Allowing Syncoid to finish its built-in stale receive-state recovery instead of interrupting it."
            )
            logger.warning(
                "Syncerate will keep the original Syncoid command unchanged and wait for Syncoid to reset the partial receive state itself."
            )
            logger.warning("")
            continue

        elif index == PATTERN_FRESH_SEND:
            if stale_resume_recovery_active:
                logger.info("")
                logger.info(
                    "Syncoid stale receive-state recovery completed; a new valid send is starting."
                )
                logger.info("")
                stale_resume_recovery_active = False
                stale_resume_reset_announced = False
            continue

        elif index == PATTERN_BROKEN_PIPE:
            if missing_dataset_or_pool_detected:
                logger.info("Broken Pipe followed a missing dataset/pool error; waiting for Syncoid's final status.")
                continue
            if stale_resume_recovery_active:
                logger.warning("")
                logger.warning(
                    "Broken Pipe occurred while Syncoid is recovering a stale interrupted receive."
                )
                if stale_resume_reset_announced:
                    logger.warning(
                        "This is treated as part of Syncoid's reset sequence; Syncerate will keep waiting for the replacement send."
                    )
                else:
                    logger.warning(
                        "This is an expected secondary symptom of the failed resume attempt; Syncerate will keep waiting for Syncoid's reset."
                    )
                logger.warning("")
                continue

            if not retry_broken_pipe:
                logger.warning("")
                logger.warning(
                    "Broken Pipe appeared in Syncoid output, but RetryBrokenPipe is disabled."
                )
                logger.warning(
                    "Waiting for Syncoid's real exit status and preserving normal failure handling."
                )
                logger.warning("")
                continue

            logger.warning("")
            logger.warning("Broken Pipe appeared in Syncoid output.")
            logger.warning(
                "Stopping this attempt so the dataset-level retry policy can handle it."
            )
            logger.warning("")

            broken_pipe_detected = True

            try:
                child.terminate(force=True)
            except Exception:
                logger.exception(
                    "Could not terminate the Broken Pipe attempt cleanly"
                )

            close_child_logfile(child, logger)
            return build_attempt_result(
                child,
                modified_command,
                transfer_counter,
                repeated_pattern=repeated_pattern,
                ignored_missing_destroy_snapshot=ignored_missing_destroy_snapshot,
                broken_pipe_detected=broken_pipe_detected,
                missing_dataset_or_pool_detected=missing_dataset_or_pool_detected,
                missing_dataset_or_pool_messages=tuple(missing_dataset_or_pool_messages),
                missing_dataset_cleanup_forced=missing_dataset_cleanup_forced,
                no_matching_snapshots_detected=no_matching_snapshots_detected,
                no_matching_snapshots_messages=tuple(no_matching_snapshots_messages),
            )

        elif index == PATTERN_ZFS_MISSING_DATASET_OR_POOL:
            missing_dataset_or_pool_detected = True
            message = safe_text(child.after).strip()
            if message and message not in missing_dataset_or_pool_messages:
                missing_dataset_or_pool_messages.append(message)

            logger.error("")
            logger.error("ZFS reported a missing dataset or pool.")
            log_failure_output_lines(
                logger,
                safe_text(child.before),
                heading="Syncoid/ZFS/mbuffer output leading up to the failure:",
            )
            if message:
                logger.error("ZFS/Syncoid: %s", message)
            logger.error(
                "Recording this dataset pair as failed. Giving Syncoid up to %.1f seconds to finish cleanly before applying the configured missing-dataset continuation policy.",
                _MISSING_DATASET_FINISH_TIMEOUT_SECONDS,
            )
            logger.error("")
            if missing_dataset_finish_deadline is None:
                missing_dataset_finish_deadline = (
                    time.monotonic() + _MISSING_DATASET_FINISH_TIMEOUT_SECONDS
                )
            continue

        elif index == PATTERN_ZFS_OUT_OF_SPACE:
            # This is fatal regardless of RetryBrokenPipe, resume recovery,
            # or ContinueOnMissingDataset. Never start the next dataset.
            fail_out_of_space(child, logger, safe_text(child.after))

        elif index == PATTERN_PASSWORD:
            if password is None:
                die(
                    child,
                    "ERROR! Password/passphrase prompt appeared, but PassWord is set to NO.",
                    EXIT_PASSWORD_DENIED,
                    logger=logger,
                )

            send_secret(
                child,
                password,
                output_handle,
                run_context.logging_enabled,
                wait_for_noecho=False,
            )

        elif index == PATTERN_NO_MATCHING_SNAPSHOTS:
            # Syncoid refused this target and exits on its own (status 2); in
            # recursive mode it first continues with the remaining children.
            # Record it and wait for the real exit status. run_replications()
            # applies ContinueOnNoMatchingSnapshots.
            no_matching_snapshots_detected = True
            message = no_matching_snapshots_message(safe_text(child.after))
            if message and message not in no_matching_snapshots_messages:
                no_matching_snapshots_messages.append(message)
            logger.error("")
            logger.error(
                "Syncoid refused to replicate: the existing target has no snapshot in common with the source."
            )
            logger.error("Syncoid: %s", message)
            logger.error("Waiting for Syncoid to finish before applying ContinueOnNoMatchingSnapshots.")
            logger.error("")
            continue

        elif index == PATTERN_MISSING_DATASET_FINISH_TIMEOUT:
            # This timeout is only enabled after a definitive non-warning ZFS
            # missing-data diagnostic.  The pair is already failed; force
            # cleanup so one wedged pipeline cannot block the remaining list.
            missing_dataset_cleanup_forced = True
            log_failure_output_lines(
                logger,
                safe_text(child.before),
                heading="Additional Syncoid/ZFS/mbuffer output before forced cleanup:",
            )
            logger.error(
                "Syncoid did not exit within %.1f seconds after the missing dataset/pool failure.",
                _MISSING_DATASET_FINISH_TIMEOUT_SECONDS,
            )
            logger.error(
                "Stopping only this failed Syncoid attempt so Syncerate can continue with the next configured dataset pair."
            )
            try:
                child.terminate(force=True)
            except Exception:
                logger.exception(
                    "Could not terminate the missing-dataset Syncoid attempt cleanly"
                )
            close_child_logfile(child, logger)
            return build_attempt_result(
                child,
                modified_command,
                transfer_counter,
                repeated_pattern=repeated_pattern,
                ignored_missing_destroy_snapshot=ignored_missing_destroy_snapshot,
                broken_pipe_detected=broken_pipe_detected,
                missing_dataset_or_pool_detected=missing_dataset_or_pool_detected,
                missing_dataset_or_pool_messages=tuple(missing_dataset_or_pool_messages),
                missing_dataset_cleanup_forced=missing_dataset_cleanup_forced,
                no_matching_snapshots_detected=no_matching_snapshots_detected,
                no_matching_snapshots_messages=tuple(no_matching_snapshots_messages),
            )

    close_child_logfile(child, logger)
    return build_attempt_result(
        child,
        modified_command,
        transfer_counter,
        repeated_pattern=repeated_pattern,
        ignored_missing_destroy_snapshot=ignored_missing_destroy_snapshot,
        missing_dataset_or_pool_detected=missing_dataset_or_pool_detected,
        missing_dataset_or_pool_messages=tuple(missing_dataset_or_pool_messages),
        missing_dataset_cleanup_forced=missing_dataset_cleanup_forced,
        no_matching_snapshots_detected=no_matching_snapshots_detected,
        no_matching_snapshots_messages=tuple(no_matching_snapshots_messages),
    )

def broken_pipe_policy_text(app_config: AppConfig) -> str:
    """Describe the effective ordinary Broken Pipe policy in one line."""

    if not app_config.retry_broken_pipe:
        return "disabled (RetryBrokenPipe = false)"
    retries = app_config.broken_pipe_retry_count
    retry_text = (
        f"retry each dataset {retries} time(s), "
        f"{app_config.broken_pipe_retry_wait_seconds} s apart"
        if retries
        else "no retries"
    )
    if not app_config.continue_on_broken_pipe:
        return f"{retry_text}; then stop the run (exit 2)"
    limit = app_config.broken_pipe_max_datasets
    limit_text = (
        f"stop the run (exit 2) once {limit} dataset(s) have been skipped"
        if limit
        else "no limit on skipped datasets"
    )
    return (
        f"{retry_text}; then skip that dataset and continue ({limit_text}); "
        "any skipped dataset makes the run fail with exit 2"
    )


def broken_pipe_policy_warnings(app_config: AppConfig) -> list[str]:
    """Warn about Broken Pipe options that have no effect with the current settings.

    These are warnings, not configuration errors, so an existing TOML file that
    carries an unused option keeps running exactly as before.
    """

    warnings: list[str] = []
    if app_config.continue_on_broken_pipe and not app_config.retry_broken_pipe:
        warnings.append(
            "ContinueOnBrokenPipe = true has no effect because RetryBrokenPipe = false. "
            "Without RetryBrokenPipe, Broken Pipe gets no special handling and "
            "Syncoid's real exit status decides the result. Set RetryBrokenPipe = true "
            "to retry and then skip affected datasets."
        )
    if app_config.broken_pipe_max_datasets and not (
        app_config.retry_broken_pipe and app_config.continue_on_broken_pipe
    ):
        warnings.append(
            f"BrokenPipeMaxDatasets = {app_config.broken_pipe_max_datasets} has no effect "
            "unless both RetryBrokenPipe = true and ContinueOnBrokenPipe = true. "
            "Without ContinueOnBrokenPipe the first dataset that exhausts its Broken Pipe "
            "retries already stops the run."
        )
    return warnings


def _skip_broken_pipe_pair(
    app_config: AppConfig,
    dataset_pair: DatasetPair,
    summary: ReplicationSummary,
    logger: logging.Logger,
) -> bool:
    """Record a pair whose Broken Pipe retries ran out; return True to continue.

    Returns False when BrokenPipeMaxDatasets has been reached, so the caller
    stops the run instead of starting the next pair.
    """

    summary.broken_pipe_failed_datasets.append(dataset_pair)
    skipped = len(summary.broken_pipe_failed_datasets)
    limit = app_config.broken_pipe_max_datasets

    logger.error("")
    logger.error("----------")
    logger.error("")
    logger.error(
        "Broken Pipe retries exhausted for %s -> %s after %s retries.",
        dataset_pair.source,
        dataset_pair.destination,
        app_config.broken_pipe_retry_count,
    )
    if limit and skipped >= limit:
        logger.error(
            "This is skipped dataset %s of BrokenPipeMaxDatasets = %s; stopping the run.",
            skipped,
            limit,
        )
        logger.error("")
        return False

    logger.error(
        "Skipping this dataset pair and continuing because ContinueOnBrokenPipe is enabled "
        "(skipped so far: %s%s). The run will end as failed with exit code 2.",
        skipped,
        f" of at most {limit}" if limit else "",
    )
    logger.error("")
    return True


def run_replications(
    app_config: AppConfig,
    run_context: RunContext,
    dataset_pairs: list[DatasetPair],
    password: Optional[str],
    logger: logging.Logger,
    ssh_agent_session: Optional[SSHAgentSession] = None,
    *,
    summary: Optional[ReplicationSummary] = None,
    progress_callback: Optional[Callable[[str, DatasetPair, ReplicationSummary], None]] = None,
    transfer_callback: Optional[Callable[[dict[str, Any]], None]] = None,
) -> ReplicationSummary:
    """Run pairs and update shared statistics even if a fatal error interrupts the list."""

    if summary is None:
        summary = ReplicationSummary()
    summary.total_datasets = len(dataset_pairs)

    for dataset_pair in dataset_pairs:
        summary.attempted_datasets += 1
        if progress_callback is not None:
            progress_callback("started", dataset_pair, summary)
        syncoid_execute = build_syncoid_command(
            app_config.syncoid_command,
            dataset_pair.source,
            dataset_pair.destination,
            dataset_pair.extra_arguments,
        )

        logger.info("")
        logger.info("----------")
        logger.info("")

        if dataset_pair.extra_arguments:
            logger.info("Extra Syncoid arguments for this destination:")
            logger.info("%s", list(dataset_pair.extra_arguments))
            logger.info("")

        if ssh_agent_session is not None:
            ensure_private_agent_identity(ssh_agent_session, password, logger)
            logger.info(
                "Private ssh-agent identity is loaded; Syncoid will inherit SSH_AUTH_SOCK and keep the configured Syncoid command unchanged."
            )

        logger.info(
            "Executing the altered Syncoid Command    :   %s",
            shlex.join(syncoid_execute),
        )
        logger.info("")

        log_command_debug(syncoid_execute, logger)

        current_command = list(syncoid_execute)
        broken_pipe_retries_used = 0

        while True:
            result = ssh_command(
                current_command,
                password,
                run_context,
                logger,
                retry_broken_pipe=app_config.retry_broken_pipe,
                continue_without_resume=app_config.continue_without_resume,
                **({"transfer_callback": transfer_callback} if transfer_callback is not None else {}),
                process_env=(
                    ssh_agent_session.environment
                    if ssh_agent_session is not None
                    else None
                ),
            )
            child = result.child
            summary.transferred_bytes += result.transferred_bytes
            summary.transfer_measurement_complete = (
                summary.transfer_measurement_complete
                and result.transfer_measurement_complete
            )
            if progress_callback is not None:
                progress_callback("updated", dataset_pair, summary)

            if result.broken_pipe_detected:
                child.close()

                if broken_pipe_retries_used < app_config.broken_pipe_retry_count:
                    broken_pipe_retries_used += 1
                    current_command = list(result.command)

                    logger.warning("")
                    logger.warning("----------")
                    logger.warning("")
                    logger.warning(
                        "Broken Pipe detected for %s -> %s.",
                        dataset_pair.source,
                        dataset_pair.destination,
                    )
                    logger.warning(
                        "RetryBrokenPipe is enabled; waiting %s seconds before retry %s of %s for this dataset.",
                        app_config.broken_pipe_retry_wait_seconds,
                        broken_pipe_retries_used,
                        app_config.broken_pipe_retry_count,
                    )
                    logger.warning("")
                    time.sleep(app_config.broken_pipe_retry_wait_seconds)
                    continue

                if app_config.continue_on_broken_pipe:
                    keep_going = _skip_broken_pipe_pair(
                        app_config, dataset_pair, summary, logger
                    )
                    if progress_callback is not None:
                        progress_callback("failed", dataset_pair, summary)
                    if keep_going:
                        break
                    skipped = len(summary.broken_pipe_failed_datasets)
                    raise SyncerateError(
                        f"{skipped} dataset pair(s) were skipped after exhausting their "
                        "Broken Pipe retries, reaching BrokenPipeMaxDatasets = "
                        f"{app_config.broken_pipe_max_datasets}; stopping the run.",
                        EXIT_SCRIPT_ERROR,
                        kind="broken_pipe",
                        child_before=format_broken_pipe_failures(summary),
                    )

                raise SyncerateError(
                    "Broken Pipe retries exhausted for "
                    f"{dataset_pair.source} -> {dataset_pair.destination} "
                    f"after {app_config.broken_pipe_retry_count} retries; stopping the run.",
                    EXIT_SCRIPT_ERROR,
                    kind="script",
                )


            child.close()

            if result.repeated_pattern:
                die(
                    child,
                    "ERROR: The script is repeating itself",
                    EXIT_REPEATED_PATTERN,
                    logger=logger,
                )

            missing_dataset_detected = (
                result.missing_dataset_or_pool_detected
                and (
                    result.missing_dataset_cleanup_forced
                    or child.exitstatus in _SYNCOID_MISSING_DATASET_EXIT_CODES
                )
            )

            if missing_dataset_detected:
                failure = MissingDatasetFailure(
                    dataset_pair=dataset_pair,
                    messages=result.missing_dataset_or_pool_messages,
                )
                summary.missing_dataset_failures.append(failure)
                if result.no_matching_snapshots_detected:
                    # Same attempt (e.g. recursive children): report both
                    # reasons, but the missing-dataset policy decides, as it
                    # did before ContinueOnNoMatchingSnapshots existed.
                    summary.no_matching_snapshot_failures.append(
                        NoMatchingSnapshotsFailure(
                            dataset_pair=dataset_pair,
                            messages=result.no_matching_snapshots_messages,
                        )
                    )
                if progress_callback is not None:
                    progress_callback("failed", dataset_pair, summary)

                logger.error("")
                logger.error("----------")
                logger.error("")
                for message in failure.messages:
                    logger.error("ZFS/Syncoid: %s", message)

                if app_config.continue_on_missing_dataset:
                    logger.error(
                        "Skipping failed dataset pair and continuing because ContinueOnMissingDataset is enabled: %s -> %s",
                        dataset_pair.source,
                        dataset_pair.destination,
                    )
                    logger.error("")
                    break

                logger.error(
                    "Stopping after missing dataset/pool because ContinueOnMissingDataset is disabled: %s -> %s",
                    dataset_pair.source,
                    dataset_pair.destination,
                )
                logger.error("")
                return summary

            no_matching_snapshots_refusal = (
                result.no_matching_snapshots_detected
                and child.exitstatus == _SYNCOID_NO_MATCHING_SNAPSHOTS_EXIT_CODE
            )

            if no_matching_snapshots_refusal:
                summary.no_matching_snapshot_failures.append(
                    NoMatchingSnapshotsFailure(
                        dataset_pair=dataset_pair,
                        messages=result.no_matching_snapshots_messages,
                    )
                )
                logger.error("")
                logger.error("----------")
                logger.error("")
                for message in result.no_matching_snapshots_messages:
                    logger.error("Syncoid: %s", message)
                logger.error(
                    "Syncoid will not overwrite a target that shares no snapshot with its source. "
                    "Nothing was destroyed; fix the target by hand (see README: "
                    "\"Target exists but has no matching snapshots\")."
                )

                if app_config.continue_on_no_matching_snapshots:
                    if progress_callback is not None:
                        progress_callback("failed", dataset_pair, summary)
                    logger.error(
                        "Recording this pair as failed and continuing because "
                        "ContinueOnNoMatchingSnapshots is enabled: %s -> %s",
                        dataset_pair.source,
                        dataset_pair.destination,
                    )
                    logger.error("The run will end as failed with exit code 2.")
                    logger.error("")
                    break

                logger.error(
                    "Stopping the run because ContinueOnNoMatchingSnapshots is disabled: %s -> %s",
                    dataset_pair.source,
                    dataset_pair.destination,
                )
                logger.error("")
                # Fall through to the unchanged Syncoid-failure handling below
                # (exit 2, "Syncoid error occurred" mail).

            if child.exitstatus is None and child.signalstatus is not None:
                exit_code = 128 + int(child.signalstatus)

                logger.error("")
                logger.error(
                    "Syncoid was terminated by signal: %s",
                    child.signalstatus,
                )
                logger.error("Using exit code: %s", exit_code)

                die(
                    SynCoidFail=exit_code,
                    SynCoidFailChild=child,
                    logger=logger,
                )

            if child.exitstatus is None:
                raise SyncerateError(
                    "Syncoid ended without an exit status or terminating signal.",
                    EXIT_SCRIPT_ERROR,
                    kind="script",
                )

            if child.exitstatus != EXIT_OK:
                exit_code = int(child.exitstatus)

                logger.error("")
                if result.ignored_missing_destroy_snapshot:
                    logger.error(
                        "The known missing destroy-snapshot condition was observed, "
                        "but Syncoid still exited non-zero."
                    )
                    logger.error(
                        "Preserving Syncoid's real exit status instead of masking a "
                        "possible later replication failure."
                    )
                logger.error("This is the Syncoid exit status: %s", exit_code)

                die(
                    SynCoidFail=exit_code,
                    SynCoidFailChild=child,
                    logger=logger,
                )

            # Only a genuine zero-exit pair counts as completed. Missing dataset
            # skips, retries and all fatal exits leave it in the failed count.
            summary.completed_datasets += 1
            if progress_callback is not None:
                progress_callback("completed", dataset_pair, summary)
            break

    return summary
