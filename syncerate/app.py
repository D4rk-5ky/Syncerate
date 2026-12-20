"""Top-level application orchestration and final error boundary."""

import logging
import time
import os
import uuid
from typing import Callable, Optional, Sequence

from .cli import parse_arguments
from .config import load_app_config
from .datasets import load_dataset_pairs, format_dataset_validation_report
from .errors import EXIT_DATASET_MISSING, EXIT_OK, EXIT_SCRIPT_ERROR, SyncerateError
from .locking import BackupLock
from .live_status import LiveBackupMonitor, publish_duplicate_event
from .logging_setup import (
    create_run_context,
    get_console_logger,
    get_logger,
    format_broken_pipe_failures,
    format_missing_dataset_failures,
    format_no_matching_snapshot_failures,
    log_startup_configuration,
    log_final_run_summary,
)
from .models import AppConfig, DatasetPair, ReplicationSummary, RunContext
from .notifications import (
    MailTo,
    send_error_mail,
    send_mqtt_failure_status,
    send_mqtt_messages,
)
from .syncoid_runner import (
    broken_pipe_policy_warnings,
    format_dry_run_report,
    private_ssh_agent,
    resolve_password,
    run_replications,
    shared_source_warnings,
)
from .system_actions import SystemAction


def log_syncerate_error(
    error: SyncerateError,
    logger: logging.Logger,
) -> None:
    """Write the old die() diagnostics at the top-level error boundary."""

    if error.kind == "list":
        return

    logger.error("")
    logger.error("----------")
    logger.error("")

    if error.kind == "known_child":
        logger.error("This was a crash known by the script")
        logger.error("")
        logger.error("Check the logs to see what could be the problem")
        logger.error("If no logs exist, enable them to track down the problem")
        logger.error("")

        if error.message:
            logger.error(error.message)
            logger.error("")

        logger.error("This is the last part of Syncoid output:")
        logger.error(error.child_before)
        logger.error("")
        logger.error("This is the warning/error:")
        logger.error(error.child_warning)
        logger.error("")
        logger.error("This is the script exit code: %s", error.exit_code)

    elif error.kind == "dataset_missing":
        logger.error("One or more Syncoid dataset pairs failed because a ZFS dataset or pool was missing")
        logger.error("Syncerate marked the run failed after recording the missing dataset/pool error")
        if error.child_before:
            logger.error("")
            logger.error("Failed dataset pairs:")
            logger.error(error.child_before)
        logger.error("")
        logger.error("This is the script exit code: %s", error.exit_code)

    elif error.kind == "no_matching_snapshots":
        logger.error(
            "One or more Syncoid dataset pairs failed because the target has no snapshot in common with the source"
        )
        logger.error(
            "ContinueOnNoMatchingSnapshots let the remaining dataset list finish; the run is still marked failed"
        )
        if error.message:
            logger.error(error.message)
        if error.child_before:
            logger.error("")
            logger.error("Failed dataset pairs:")
            logger.error(error.child_before)
        logger.error("")
        logger.error("This is the script exit code: %s", error.exit_code)

    elif error.kind == "broken_pipe":
        logger.error("One or more Syncoid dataset pairs were skipped after exhausting their Broken Pipe retries")
        if error.message:
            logger.error(error.message)
        if error.child_before:
            logger.error("")
            logger.error("Skipped dataset pairs:")
            logger.error(error.child_before)
        logger.error("")
        logger.error("This is the script exit code: %s", error.exit_code)

    elif error.kind == "syncoid":
        logger.error("This was an unknown Syncoid crash")
        logger.error("Syncoid exit code: %s", error.exit_code)

        if error.syncoid_before:
            logger.error("")
            logger.error("This is the last part of Syncoid output:")
            logger.error(error.syncoid_before)

    elif error.kind == "mqtt":
        logger.error("This was an MQTT error")
        logger.error("MQTT exit code: %s", error.exit_code)

    else:
        logger.error("This was a script error")
        if error.message:
            logger.error("%s", error.message)
        logger.error("Exit code: %s", error.exit_code)

    logger.error("")
    logger.error("----------")
    logger.error("")


def successfull_run(
    app_config: AppConfig,
    run_context: RunContext,
    logger: logging.Logger,
    replication_summary: Optional[ReplicationSummary] = None,
    runtime_seconds: Optional[float] = None,
    *,
    dry_run: bool = False,
    dry_run_report: str = "",
    dry_run_dataset_pairs: Optional[list[DatasetPair]] = None,
    before_system_action: Optional[Callable[[], None]] = None,
) -> None:
    """Run success-stage notifications and the optional system action.

    ``before_system_action`` runs after every success notification and before
    the optional SystemAction. main() uses it to publish the live MQTT result,
    because a SystemAction such as ``shutdown -P now`` may end this process.
    """

    if replication_summary is None:
        replication_summary = ReplicationSummary()

    logger.info("")
    logger.info("----------")
    logger.info("")
    if dry_run:
        logger.info("The DRY RUN ended successfully - no replication was performed")
    elif replication_summary.has_broken_pipe_warning:
        logger.warning("The Script ended successfully with Broken Pipe warnings")
        logger.warning(
            "%s dataset(s) were skipped after exhausting %s configured Broken Pipe retries per dataset.",
            len(replication_summary.broken_pipe_failed_datasets),
            app_config.broken_pipe_retry_count,
        )
        for dataset_pair in replication_summary.broken_pipe_failed_datasets:
            logger.warning(
                "Skipped after Broken Pipe retry limit: %s -> %s",
                dataset_pair.source,
                dataset_pair.destination,
            )
    else:
        logger.info("The Script ended successfully")
    logger.info("")
    logger.info(
        "Now going over MAIL, MQTT and System Option, if option is set in the TOML file"
    )
    logger.info("")
    logger.info(
        "MQTT failures can still be fatal here; mail and system-action failures are logged as best-effort post-run actions"
    )
    logger.info("")

    if run_context.logging_enabled and not dry_run:
        assert run_context.output_file is not None
        with open(run_context.output_file, "a", encoding="utf-8") as output_file:
            lines_of_text = [
                "",
                "----------",
                "",
                (
                    "The Script ended successfully with Broken Pipe warnings"
                    if replication_summary.has_broken_pipe_warning
                    else "The Script ended successfully"
                ),
                "",
            ]

            if replication_summary.has_broken_pipe_warning:
                lines_of_text.append(
                    f"{len(replication_summary.broken_pipe_failed_datasets)} dataset(s) were skipped after exhausting {app_config.broken_pipe_retry_count} configured Broken Pipe retries per dataset."
                )
                for dataset_pair in replication_summary.broken_pipe_failed_datasets:
                    lines_of_text.append(
                        "Skipped after Broken Pipe retry limit: "
                        f"{dataset_pair.source} -> {dataset_pair.destination}"
                    )
                lines_of_text.append("")

            lines_of_text.extend(
                [
                    "Now going over MAIL, MQTT and System Option, if option is set in the TOML file",
                    "",
                    "MQTT failures can still be fatal here; mail and system-action failures are logged as best-effort post-run actions",
                    "",
                    "----------",
                    "",
                ]
            )

            for line in lines_of_text:
                output_file.write(line + "\n")

    if (
        app_config.send_mqtt_on_success
        and (app_config.use_mqtt or app_config.mqtt_json_status)
    ):
        send_mqtt_messages(
            app_config,
            logger,
            success=True,
            exit_code=EXIT_OK,
            replication_summary=None if dry_run else replication_summary,
            dry_run=dry_run,
            dry_run_dataset_pairs=dry_run_dataset_pairs,
        )
    elif app_config.use_mqtt or app_config.mqtt_json_status:
        logger.info("MQTT success notifications are disabled by SendMQTTOnSuccess")

    if runtime_seconds is not None:
        log_final_run_summary(
            app_config,
            runtime_seconds,
            logger,
            None if dry_run else replication_summary,
            dry_run=dry_run,
            planned_dataset_count=(
                len(dry_run_dataset_pairs or []) if dry_run else None
            ),
        )

    if app_config.mail_enabled and app_config.send_mail_on_success:
        try:
            MailTo(
                app_config,
                run_context,
                logger,
                Exit_Code=EXIT_OK,
                BrokenPipeWarning=replication_summary.has_broken_pipe_warning,
                BrokenPipeDatasets=replication_summary.broken_pipe_failed_datasets,
                RuntimeSeconds=runtime_seconds,
                ReplicationSummaryData=None if dry_run else replication_summary,
                DryRun=dry_run,
                DryRunReportText=dry_run_report,
                DryRunDatasetCount=(
                    len(dry_run_dataset_pairs or []) if dry_run else None
                ),
            )
        except Exception:
            logger.exception(
                "Failed sending the success email; continuing because mail delivery "
                "is a best-effort notification and replication already completed."
            )
    elif app_config.mail_enabled:
        logger.info("Success email is disabled by SendMailOnSuccess")

    if before_system_action is not None:
        try:
            before_system_action()
        except Exception:
            # Optional reporting must never prevent the configured action.
            logger.exception("Pre-SystemAction reporting failed; continuing")

    if app_config.system_action_enabled:
        if dry_run:
            logger.info(
                "SystemAction is configured but was skipped because this is a DRY RUN"
            )
        else:
            SystemAction(app_config, logger)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Perform all startup and runtime work, returning the final exit code."""

    app_config: Optional[AppConfig] = None
    run_context: Optional[RunContext] = None
    logger: Optional[logging.Logger] = None
    replication_summary: Optional[ReplicationSummary] = None
    dataset_pairs: Optional[list[DatasetPair]] = None
    dry_run = False
    backup_lock: Optional[BackupLock] = None
    live_monitor: Optional[LiveBackupMonitor] = None
    started_at = time.monotonic()

    try:
        args = parse_arguments(argv)
        dry_run = bool(args.dry_run)
        try:
            app_config = load_app_config(args.conf)
            dry_run = bool(args.dry_run or app_config.dry_run)
        except (OSError, ValueError) as exc:
            raise SyncerateError(
                f"Configuration error: {exc}",
                EXIT_SCRIPT_ERROR,
                kind="script",
            ) from exc

        # This must precede logging, dataset processing, SSH, and Syncoid.
        # Only the owner holds the lock until all notifications have finished.
        backup_lock = BackupLock.acquire(app_config.config_path)

        run_context = create_run_context(app_config)
        logger = get_logger(run_context)
        if app_config.live_mqtt_enabled:
            live_monitor = LiveBackupMonitor(app_config, logger, dry_run=dry_run)
            live_monitor.start()

        log_startup_configuration(app_config, run_context, logger)
        dataset_pairs = load_dataset_pairs(app_config, logger)
        for warning in shared_source_warnings(app_config, dataset_pairs):
            logger.warning("%s", warning)
        for warning in broken_pipe_policy_warnings(app_config):
            logger.warning("%s", warning)
        # Keep this object across runner exceptions so the failure email can
        # report completed, failed and untouched dataset pairs accurately.
        replication_summary = ReplicationSummary(total_datasets=len(dataset_pairs))
        if live_monitor is not None:
            live_monitor.planned(len(dataset_pairs))

        if dry_run:
            report_text = format_dry_run_report(app_config, dataset_pairs)
            logger.info("")
            logger.info("----------")
            logger.info("")
            for report_line in report_text.splitlines():
                logger.info("%s", report_line)
            logger.info("")
            logger.info("----------")
            logger.info("")

            runtime_seconds = time.monotonic() - started_at
            successfull_run(
                app_config,
                run_context,
                logger,
                ReplicationSummary(),
                runtime_seconds=runtime_seconds,
                dry_run=True,
                dry_run_report=report_text,
                dry_run_dataset_pairs=dataset_pairs,
            )
            if live_monitor is not None:
                live_monitor.finish("success", EXIT_OK, summary=replication_summary)
            return EXIT_OK

        password = resolve_password(app_config, logger)

        with private_ssh_agent(app_config, password, logger) as ssh_agent_session:
            replication_summary = run_replications(
                app_config,
                run_context,
                dataset_pairs,
                password,
                logger,
                ssh_agent_session=ssh_agent_session,
                summary=replication_summary,
                **({"progress_callback": live_monitor.progress,
                    "transfer_callback": live_monitor.transfer_progress} if live_monitor is not None else {}),
            )
        if replication_summary.has_missing_dataset_failure:
            failure_details = format_missing_dataset_failures(replication_summary)
            message = (
                f"{len(replication_summary.missing_dataset_failures)} dataset pair(s) "
                "failed because a ZFS dataset or pool was missing."
            )
            if replication_summary.has_broken_pipe_warning:
                # Exit 8 stays the more specific code; the Broken Pipe skips
                # are still listed so no failed pair is hidden.
                failure_details += (
                    "\n\nSkipped after exhausting Broken Pipe retries:\n"
                    + format_broken_pipe_failures(replication_summary)
                )
                message += (
                    f" {len(replication_summary.broken_pipe_failed_datasets)} other "
                    "dataset pair(s) were skipped after exhausting their Broken Pipe retries."
                )
            if replication_summary.has_no_matching_snapshot_failure:
                failure_details += (
                    "\n\nTarget has no snapshot in common with the source:\n"
                    + format_no_matching_snapshot_failures(replication_summary)
                )
                message += (
                    f" {len(replication_summary.no_matching_snapshot_failures)} "
                    "dataset pair(s) failed because the target has no snapshot in "
                    "common with the source."
                )
            raise SyncerateError(
                message,
                EXIT_DATASET_MISSING,
                kind="dataset_missing",
                child_before=failure_details,
            )
        if replication_summary.has_no_matching_snapshot_failure:
            # ContinueOnNoMatchingSnapshots finished the list, but the refused
            # pairs were not replicated: report failure and skip SystemAction.
            failure_details = format_no_matching_snapshot_failures(replication_summary)
            message = (
                f"{len(replication_summary.no_matching_snapshot_failures)} dataset pair(s) "
                "failed because the target has no snapshot in common with the source; "
                "the remaining dataset list was completed."
            )
            if replication_summary.has_broken_pipe_warning:
                failure_details += (
                    "\n\nSkipped after exhausting Broken Pipe retries:\n"
                    + format_broken_pipe_failures(replication_summary)
                )
                message += (
                    f" {len(replication_summary.broken_pipe_failed_datasets)} other "
                    "dataset pair(s) were skipped after exhausting their Broken Pipe retries."
                )
            raise SyncerateError(
                message,
                EXIT_SCRIPT_ERROR,
                kind="no_matching_snapshots",
                child_before=failure_details,
            )
        if replication_summary.has_broken_pipe_warning:
            # ContinueOnBrokenPipe finished the list, but skipped pairs were
            # not replicated: report failure and skip SystemAction.
            raise SyncerateError(
                f"{len(replication_summary.broken_pipe_failed_datasets)} dataset pair(s) "
                "were skipped after exhausting their Broken Pipe retries; the remaining "
                "dataset list was completed.",
                EXIT_SCRIPT_ERROR,
                kind="broken_pipe",
                child_before=format_broken_pipe_failures(replication_summary),
            )

        runtime_seconds = time.monotonic() - started_at

        def publish_live_success() -> None:
            # Report success and flush the live MQTT client before
            # SystemAction, which may shut the host down. finish() and stop()
            # are idempotent, so the calls after successfull_run() stay safe.
            if live_monitor is not None:
                live_monitor.finish("success", EXIT_OK, summary=replication_summary)
                live_monitor.stop()

        successfull_run(
            app_config,
            run_context,
            logger,
            replication_summary,
            runtime_seconds=runtime_seconds,
            before_system_action=publish_live_success,
        )
        if live_monitor is not None:
            live_monitor.finish("success", EXIT_OK, summary=replication_summary)
        return EXIT_OK

    except SyncerateError as error:
        if error.kind in ("locked", "lock_error") and app_config is not None:
            # Never open the active run's timestamped logs in "w" mode.
            # Rejected launches need isolated .log/.err files for failure mail.
            try:
                suffix = f"-lock-rejected-{os.getpid()}-{uuid.uuid4().hex}"
                run_context = create_run_context(app_config, suffix=suffix)
                logger = get_logger(run_context)
            except Exception:
                # Even if per-run log files cannot be opened, use the normal
                # no-logging mail path rather than silently suppressing mail.
                run_context = RunContext(
                    timestamp="", log_destination=None,
                    log_file=None, error_file=None, output_file=None,
                )
                logger = get_console_logger()
        if logger is None:
            logger = get_console_logger()

        log_syncerate_error(error, logger)
        # An invalid dataset list is a preflight failure: all unattempted
        # pairs are still unattempted, not failed replication operations.
        if error.dataset_validation_report is not None:
            replication_summary = ReplicationSummary(
                total_datasets=error.dataset_validation_report.source_count
            )
        runtime_seconds = time.monotonic() - started_at
        completed_failure_summary = replication_summary
        if (
            completed_failure_summary is not None
            and completed_failure_summary.failed_datasets
            and error.kind != "dataset_missing"
            and not (
                # Every refused pair exited normally; only a Broken Pipe skip in
                # the same run can have cut a pv stream short.
                error.kind == "no_matching_snapshots"
                and not completed_failure_summary.has_broken_pipe_warning
            )
        ):
            # A fatal child error can interrupt the pv stream before it returns
            # its final counter. Do not label a partial byte count as complete.
            completed_failure_summary.transfer_measurement_complete = False
        log_final_run_summary(
            app_config,
            runtime_seconds,
            logger,
            completed_failure_summary,
            dry_run=dry_run,
            planned_dataset_count=(
                len(dataset_pairs) if dry_run and dataset_pairs is not None else None
            ),
        )
        send_mqtt_failure_status(
            error,
            app_config,
            logger,
            replication_summary=completed_failure_summary,
            dry_run=dry_run,
        )
        send_error_mail(
            error,
            app_config,
            run_context,
            logger,
            runtime_seconds=runtime_seconds,
            replication_summary=completed_failure_summary,
            dry_run=dry_run,
            dry_run_dataset_count=(
                len(dataset_pairs) if dry_run and dataset_pairs is not None else None
            ),
        )
        # Keep the actionable mismatches as the last terminal/log output,
        # after the run summary and any notification delivery diagnostics.
        if live_monitor is not None:
            live_monitor.finish("failed", error.exit_code, error=error.message,
                                summary=completed_failure_summary)
        elif error.kind in ("locked", "lock_error") and app_config is not None:
            publish_duplicate_event(app_config, logger, reason=error.message,
                                    exit_code=error.exit_code)
        if error.dataset_validation_report is not None:
            logger.error("")
            logger.error("========== DATASET VALIDATION FAILURE ==========")
            for line in format_dataset_validation_report(error.dataset_validation_report).splitlines():
                logger.error("%s", line)
            logger.error("========== END DATASET VALIDATION FAILURE ==========")
        return error.exit_code

    except Exception:
        if logger is None:
            logger = get_console_logger()

        logger.exception("Unhandled script error")

        unexpected_error = SyncerateError(
            "Unhandled script error",
            EXIT_SCRIPT_ERROR,
            kind="script",
        )
        runtime_seconds = time.monotonic() - started_at
        if replication_summary is not None and replication_summary.failed_datasets:
            replication_summary.transfer_measurement_complete = False
        log_final_run_summary(
            app_config,
            runtime_seconds,
            logger,
            replication_summary,
            dry_run=dry_run,
            planned_dataset_count=(
                len(dataset_pairs) if dry_run and dataset_pairs is not None else None
            ),
        )
        send_mqtt_failure_status(
            unexpected_error,
            app_config,
            logger,
            replication_summary=replication_summary,
            dry_run=dry_run,
        )
        send_error_mail(
            unexpected_error,
            app_config,
            run_context,
            logger,
            runtime_seconds=runtime_seconds,
            replication_summary=replication_summary,
            dry_run=dry_run,
            dry_run_dataset_count=(
                len(dataset_pairs) if dry_run and dataset_pairs is not None else None
            ),
        )
        if live_monitor is not None:
            live_monitor.finish("failed", EXIT_SCRIPT_ERROR, error=unexpected_error.message,
                                summary=replication_summary)
        return EXIT_SCRIPT_ERROR

    finally:
        if live_monitor is not None:
            live_monitor.stop()
        # Kernel closes lock FDs on crash/kill; normal completion keeps the
        # lock through error reporting, mail, MQTT, and SystemAction.
        if backup_lock is not None:
            backup_lock.release()
