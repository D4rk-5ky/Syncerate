"""Dataclasses that carry configuration and per-run state explicitly."""

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class AppConfig:
    """Validated application settings loaded from one configuration file."""

    config_path: str
    raw_config: dict[str, Any]
    mail_option: str
    system_option: str
    use_mqtt: bool
    datetime_format: str
    log_destination: Optional[str]
    backup_title: str
    backup_comment: str
    source_list_path: str
    destination_list_path: str
    password_option: str
    syncoid_command: str
    dry_run: bool = False
    send_mail_on_success: bool = True
    send_mqtt_on_success: bool = True
    mqtt_json_status: bool = False
    use_home_assistant: bool = False
    use_ssh_agent: bool = False
    ssh_agent_key_lifetime_seconds: int = 3600
    retry_broken_pipe: bool = False
    broken_pipe_retry_count: int = 1
    broken_pipe_retry_wait_seconds: int = 10
    continue_on_broken_pipe: bool = False
    # 0 means no limit on how many pairs may be skipped after Broken Pipe.
    broken_pipe_max_datasets: int = 0
    continue_on_missing_dataset: bool = False
    # Syncoid's "Target ... exists but has no snapshots matching with ...!"
    # refusal. False keeps the historical stop-the-run behaviour.
    continue_on_no_matching_snapshots: bool = False
    continue_without_resume: bool = True
    broker_address: str = ""
    broker_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    mqtt_topic: str = ""
    mqtt_message: str = ""
    mqtt_json_topic: str = ""
    home_assistant_available: str = ""
    live_mqtt_enabled: bool = False
    live_mqtt_discovery: bool = True
    live_backup_name: str = ""
    live_heartbeat_seconds: int = 60
    live_notify_start: bool = False
    live_notify_success: bool = True
    live_notify_failure: bool = True

    @property
    def mail_enabled(self) -> bool:
        return self.mail_option.strip().upper() != "NO"

    @property
    def system_action_enabled(self) -> bool:
        return self.system_option.strip().upper() != "NO"

    @property
    def logging_enabled(self) -> bool:
        return self.log_destination is not None

@dataclass(frozen=True)
class RunContext:
    """Per-run values that must not be stored as module globals."""

    timestamp: str
    log_destination: Optional[str]
    log_file: Optional[str]
    error_file: Optional[str]
    output_file: Optional[str]

    @property
    def logging_enabled(self) -> bool:
        return self.log_destination is not None

@dataclass(frozen=True)
class DatasetPair:
    """One validated source/destination replication and its extra arguments."""

    source: str
    destination: str
    extra_arguments: tuple[str, ...]

@dataclass(frozen=True)
class DatasetComparison:
    """Preflight comparison for one aligned line, including an unmatched line."""

    line_number: int
    source: Optional[str]
    destination: Optional[str]
    reason: str = ""


@dataclass
class DatasetValidationReport:
    """Every match and mismatch from a pre-transfer source/destination audit."""

    source_count: int
    destination_count: int
    matches: list[DatasetComparison] = field(default_factory=list)
    mismatches: list[DatasetComparison] = field(default_factory=list)


@dataclass
class SyncoidAttemptResult:
    """Explicit result from one monitored Syncoid process attempt."""

    child: Any
    command: list[str]
    repeated_pattern: bool = False
    ignored_missing_destroy_snapshot: bool = False
    broken_pipe_detected: bool = False
    missing_dataset_or_pool_detected: bool = False
    missing_dataset_or_pool_messages: tuple[str, ...] = ()
    missing_dataset_cleanup_forced: bool = False
    no_matching_snapshots_detected: bool = False
    no_matching_snapshots_messages: tuple[str, ...] = ()
    transferred_bytes: int = 0
    transfer_measurement_complete: bool = True


@dataclass
class SSHAgentSession:
    """One isolated per-run ssh-agent and the environment used by Syncoid."""

    process: Any
    temp_directory: str
    socket_path: str
    environment: dict[str, str]
    identity_file: str
    ssh_add_path: str
    key_lifetime_seconds: int


@dataclass(frozen=True)
class MissingDatasetFailure:
    """One dataset pair that failed because a ZFS dataset or pool was missing."""

    dataset_pair: DatasetPair
    messages: tuple[str, ...]


@dataclass(frozen=True)
class NoMatchingSnapshotsFailure:
    """One dataset pair Syncoid refused because source and target share no snapshot."""

    dataset_pair: DatasetPair
    messages: tuple[str, ...]


@dataclass
class ReplicationSummary:
    """Aggregate conditions collected while processing the dataset list."""

    # Pairs skipped after exhausting their Broken Pipe retries while
    # ContinueOnBrokenPipe is enabled. Kept in run order.
    broken_pipe_failed_datasets: list[DatasetPair] = field(default_factory=list)
    missing_dataset_failures: list[MissingDatasetFailure] = field(default_factory=list)
    # Pairs where Syncoid refused to replicate because the existing target has
    # no snapshot in common with the source. Kept in run order.
    no_matching_snapshot_failures: list[NoMatchingSnapshotsFailure] = field(default_factory=list)
    transferred_bytes: int = 0
    transfer_measurement_complete: bool = True
    # None means the source/destination list could not be validated yet.
    total_datasets: Optional[int] = None
    # A retried dataset counts once. An attempted pair that did not complete
    # successfully is failed; untouched later pairs are not counted as failed.
    attempted_datasets: int = 0
    completed_datasets: int = 0

    @property
    def failed_datasets(self) -> int:
        """Count attempted pairs without a successful replication outcome."""

        return max(0, self.attempted_datasets - self.completed_datasets)

    @property
    def has_broken_pipe_warning(self) -> bool:
        """Return True when at least one dataset exhausted its Broken Pipe retries."""

        return bool(self.broken_pipe_failed_datasets)

    @property
    def has_missing_dataset_failure(self) -> bool:
        """Return True when at least one pair failed on a missing dataset or pool."""

        return bool(self.missing_dataset_failures)

    @property
    def has_no_matching_snapshot_failure(self) -> bool:
        """Return True when Syncoid refused at least one pair for lack of a common snapshot."""

        return bool(self.no_matching_snapshot_failures)
