"""Per-run timestamp, log-file paths, and logger configuration."""

import datetime
import logging
import os
import sys
from typing import Optional

from .config import CONFIG_SECTIONS
from .models import AppConfig, ReplicationSummary, RunContext


def create_run_context(app_config: AppConfig, *, suffix: str = "") -> RunContext:
    """Create the timestamp and optional log paths for this invocation."""

    timestamp = datetime.datetime.now().strftime(app_config.datetime_format)

    if not app_config.logging_enabled:
        return RunContext(
            timestamp=timestamp,
            log_destination=None,
            log_file=None,
            error_file=None,
            output_file=None,
        )

    destination = app_config.log_destination
    assert destination is not None

    prefix = destination + "Syncerate-" + timestamp + suffix
    return RunContext(
        timestamp=timestamp,
        log_destination=destination,
        log_file=prefix + ".log",
        error_file=prefix + ".err",
        output_file=prefix + ".out",
    )


def get_logger(run_context: RunContext) -> logging.Logger:
    """Create terminal logging and optional per-run .log/.err handlers."""

    logger = logging.getLogger("syncerate")
    logger.setLevel(logging.INFO)

    for existing_handler in list(logger.handlers):
        existing_handler.close()
        logger.removeHandler(existing_handler)

    logger.propagate = False

    formatter = logging.Formatter("%(asctime)s %(levelname)s: %(message)s")

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    stream_handler.setLevel(logging.INFO)
    logger.addHandler(stream_handler)

    if run_context.logging_enabled:
        assert run_context.log_destination is not None
        assert run_context.log_file is not None
        assert run_context.error_file is not None

        os.makedirs(run_context.log_destination, exist_ok=True)

        # Always UTF-8: the mail builder reads these files back as UTF-8, and a
        # locale-dependent encoding could drop records or break mail delivery.
        info_handler = logging.FileHandler(run_context.log_file, mode="w", encoding="utf-8")
        info_handler.setFormatter(formatter)
        info_handler.setLevel(logging.INFO)
        logger.addHandler(info_handler)

        error_handler = logging.FileHandler(run_context.error_file, mode="w", encoding="utf-8")
        error_handler.setFormatter(formatter)
        error_handler.setLevel(logging.ERROR)
        logger.addHandler(error_handler)

    return logger


def get_console_logger() -> logging.Logger:
    """Return a terminal-only logger for failures before RunContext exists."""

    return get_logger(
        RunContext(
            timestamp="",
            log_destination=None,
            log_file=None,
            error_file=None,
            output_file=None,
        )
    )


def _format_multiline_value_lines(prefix: str, value: str) -> list[str]:
    """Return aligned physical lines for one labelled multiline value."""

    value_lines = value.splitlines() or [""]
    formatted_lines = [f"{prefix}{value_lines[0]}"]
    continuation_prefix = " " * len(prefix)
    formatted_lines.extend(
        f"{continuation_prefix}{line}" for line in value_lines[1:]
    )
    return formatted_lines


def log_multiline_value(
    logger: logging.Logger,
    prefix: str,
    value: str,
) -> None:
    """Log a possibly multiline value while prefixing every physical log line."""

    for line in _format_multiline_value_lines(prefix, value):
        logger.info("%s", line)


def log_backup_metadata(app_config: AppConfig, logger: logging.Logger) -> None:
    """Log the optional backup title and multiline comment consistently."""

    if app_config.backup_title:
        log_multiline_value(logger, "Backup title    :   ", app_config.backup_title)

    if app_config.backup_title and app_config.backup_comment:
        logger.info("")

    if app_config.backup_comment:
        log_multiline_value(logger, "Backup comment  :   ", app_config.backup_comment)


def format_runtime_duration(elapsed_seconds: float) -> str:
    """Format monotonic elapsed time as HH:MM:SS.mmm."""

    total_milliseconds = max(0, round(elapsed_seconds * 1000))
    total_seconds, milliseconds = divmod(total_milliseconds, 1000)
    minutes_total, seconds = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes_total, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{milliseconds:03d}"


def format_transfer_size(transferred_bytes: int) -> str:
    """Format bytes as KB, MB, GB, or TB using Syncoid-style 1024 scaling."""

    byte_count = max(0, transferred_bytes)
    units = (
        (1024**4, "TB"),
        (1024**3, "GB"),
        (1024**2, "MB"),
        (1024, "KB"),
    )

    for divisor, unit in units:
        if byte_count >= divisor:
            return f"{byte_count / divisor:.2f} {unit}"

    return f"{byte_count / 1024:.2f} KB"


def format_missing_dataset_failures(replication_summary: ReplicationSummary) -> str:
    """Return a readable list of dataset pairs that failed because ZFS data was missing."""

    lines: list[str] = []
    for failure in replication_summary.missing_dataset_failures:
        pair = failure.dataset_pair
        lines.append(f"- {pair.source} -> {pair.destination}")
        if failure.messages:
            for message in failure.messages:
                lines.append(f"  {message}")
        else:
            lines.append("  ZFS/Syncoid reported a missing dataset or pool.")
    return "\n".join(lines)


def format_no_matching_snapshot_failures(replication_summary: ReplicationSummary) -> str:
    """Return a readable list of pairs Syncoid refused for lack of a common snapshot."""

    lines: list[str] = []
    for failure in replication_summary.no_matching_snapshot_failures:
        pair = failure.dataset_pair
        lines.append(f"- {pair.source} -> {pair.destination}")
        if failure.messages:
            for message in failure.messages:
                lines.append(f"  {message}")
        else:
            lines.append("  Syncoid found no snapshot in common between source and target.")
    return "\n".join(lines)


def format_broken_pipe_failures(replication_summary: ReplicationSummary) -> str:
    """Return a readable list of pairs skipped after exhausting Broken Pipe retries."""

    return "\n".join(
        f"- {pair.source} -> {pair.destination}\n"
        "  Broken Pipe retries exhausted; dataset skipped."
        for pair in replication_summary.broken_pipe_failed_datasets
    )


def format_final_run_summary(
    app_config: Optional[AppConfig],
    elapsed_seconds: float,
    replication_summary: Optional[ReplicationSummary] = None,
    *,
    dry_run: bool = False,
    planned_dataset_count: Optional[int] = None,
) -> str:
    """Return the final summary as plain text for logs and email bodies."""

    lines = ["Final run summary", ""]
    metadata_written = False

    if app_config is not None and app_config.backup_title:
        lines.extend(
            _format_multiline_value_lines(
                "Backup title    :   ", app_config.backup_title
            )
        )
        metadata_written = True

    if (
        app_config is not None
        and app_config.backup_title
        and app_config.backup_comment
    ):
        lines.append("")

    if app_config is not None and app_config.backup_comment:
        lines.extend(
            _format_multiline_value_lines(
                "Backup comment  :   ", app_config.backup_comment
            )
        )
        metadata_written = True

    # Keep one visible blank line between optional backup metadata and the run
    # statistics, matching the terminal/log/email layout requested by the user.
    if metadata_written:
        lines.append("")

    if dry_run:
        lines.append("Run mode        :   DRY RUN (no replication performed)")
        if planned_dataset_count is not None:
            lines.append(
                f"Dataset pairs planned :   {planned_dataset_count}"
            )
        lines.append("")

    if not dry_run:
        if replication_summary is not None:
            transfer_text = (
                format_transfer_size(replication_summary.transferred_bytes)
                if replication_summary.transfer_measurement_complete
                else "Unavailable"
            )
        else:
            # A preflight failure cannot establish how much ZFS data moved.
            transfer_text = "Unavailable"
        lines.append(f"Data transferred :   {transfer_text}")

    total_datasets = (
        planned_dataset_count if dry_run else
        replication_summary.total_datasets if replication_summary is not None else None
    )
    if total_datasets is None:
        lines.append("Total datasets   :   Unavailable")
    else:
        lines.append(f"Total datasets   :   {total_datasets}")
    lines.append(
        f"Completed datasets :   {0 if dry_run or replication_summary is None else replication_summary.completed_datasets}"
    )
    lines.append(
        f"Failed datasets  :   {0 if dry_run or replication_summary is None else replication_summary.failed_datasets}"
    )
    lines.append("")
    lines.append(f"Total runtime   :   {format_runtime_duration(elapsed_seconds)}")

    # Put one blank line between every populated summary line, including
    # multiline backup comments. Preserve existing empty lines so deliberate
    # spacing inside user-provided comments is not discarded. Because email
    # and logging use this formatter, both get exactly the same layout.
    spaced_lines: list[str] = []
    for line in lines:
        if line and spaced_lines and spaced_lines[-1]:
            spaced_lines.append("")
        spaced_lines.append(line)
    return "\n".join(spaced_lines)


def log_final_run_summary(
    app_config: Optional[AppConfig],
    elapsed_seconds: float,
    logger: logging.Logger,
    replication_summary: Optional[ReplicationSummary] = None,
    *,
    dry_run: bool = False,
    planned_dataset_count: Optional[int] = None,
) -> None:
    """Log the shared final summary to terminal and the optional .log file."""

    logger.info("")
    logger.info("----------")
    logger.info("")

    for line in format_final_run_summary(
        app_config,
        elapsed_seconds,
        replication_summary,
        dry_run=dry_run,
        planned_dataset_count=planned_dataset_count,
    ).splitlines():
        logger.info("%s", line)

    logger.info("")
    logger.info("----------")
    logger.info("")


def log_startup_configuration(
    app_config: AppConfig,
    run_context: RunContext,
    logger: logging.Logger,
) -> None:
    """Log startup information while deliberately hiding credentials."""

    if not run_context.logging_enabled:
        logger.info("")
        logger.info("----------")
        logger.info("Logging has beend disabled")
        logger.info("")
        logger.info("Only writing to terminal")

    logger.info("")
    logger.info("----------")
    logger.info("")
    logger.info("Config file destination  :   %s", app_config.config_path)

    if app_config.backup_title or app_config.backup_comment:
        logger.info("")
        logger.info("----------")
        logger.info("")
        logger.info("Backup information")
        logger.info("")

        log_backup_metadata(app_config, logger)

    logger.info("")
    logger.info("The Date used for Log Files  :   %s", run_context.timestamp)

    # Log only the known Syncerate TOML tables. Unknown tables are ignored so a
    # shared TOML file cannot accidentally expose another application's values.
    # Password/credential-like keys are suppressed regardless of table.
    logger.info("")
    logger.info("----------")
    logger.info("")
    logger.info("These are the imported variables in the TOML config file")
    logger.info("Omitting password/credential values from logging")

    for section_name in CONFIG_SECTIONS:
        section = app_config.raw_config.get(section_name, {})
        if not isinstance(section, dict) or not section:
            continue

        logger.info("")
        logger.info("[%s]", section_name)
        logger.info("")

        for option, value in section.items():
            option_lower = option.lower()
            if option_lower in {"password", "mqtt_username", "mqtt_password"}:
                continue

            if any(
                marker in option_lower
                for marker in [
                    "password",
                    "secret",
                    "token",
                    "credential",
                    "api_key",
                    "apikey",
                ]
            ):
                continue

            if section_name == "home_assistant" and option in {
                "Use_HomeAssistant",
                "HomeAssistant_Available",
            } and not app_config.use_home_assistant:
                continue

            if section_name == "mqtt":
                if (
                    not (app_config.use_mqtt or app_config.mqtt_json_status)
                    and option in {"broker_address", "broker_port"}
                ):
                    continue
                if not app_config.use_mqtt and option in {"mqtt_topic", "mqtt_message"}:
                    continue
                if not app_config.mqtt_json_status and option == "mqtt_json_topic":
                    continue

            log_multiline_value(logger, f"{option} ", str(value))
            logger.info("")

    if app_config.syncoid_command.startswith("syncoid"):
        logger.info("The syncoid command is in use")
        logger.info("")
        logger.info("----------")
        logger.info("")
