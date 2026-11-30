"""Standalone tests for automatic continuation after pending recovery."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest import TestCase
from unittest.mock import Mock, patch

from deapp.application import runner
from deapp.application.workflow import PendingUploadDiscarded, RunResult
from deapp.state.state_manager import ExecutionState, PendingUpload


UTC = timezone.utc
RUN_CUTOFF = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)


class FrozenDateTime:
    @staticmethod
    def now(tz: object = None) -> datetime:
        return RUN_CUTOFF


class FakeDropboxContext:
    def __enter__(self) -> "FakeDropboxContext":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def make_pending() -> PendingUpload:
    return PendingUpload(
        run_id="pending-run",
        start_cutoff_utc=datetime(2026, 11, 27, 8, 0, tzinfo=UTC),
        end_cutoff_utc=datetime(2026, 11, 28, 8, 0, tzinfo=UTC),
        advances_checkpoint=True,
        base_revision="rev-base",
        base_content_hash="base-hash",
        candidate_content_hash="candidate-hash",
        messages_processed=4,
        records_prepared=10,
    )


def make_result(
    start: datetime,
    end: datetime,
    *,
    recovered: bool = False,
) -> RunResult:
    return RunResult(
        start_cutoff_utc=start,
        end_cutoff_utc=end,
        messages_processed=4,
        records_prepared=10,
        uploaded_revision="rev-result",
        recovered=recovered,
    )


@contextmanager
def patched_runner(
    *,
    states_to_read: list[ExecutionState],
    recovery_result: (
        ExecutionState | RunResult | PendingUploadDiscarded | Exception
    ),
    live_results: list[RunResult],
) -> Iterator[Mock]:
    """Replace external clients and services while exercising run_application."""
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "deapp.application.runner.load_settings",
                return_value=SimpleNamespace(state_file=Path("unused-state.json")),
            )
        )
        stack.enter_context(
            patch(
                "deapp.application.runner.read_execution_state",
                side_effect=states_to_read,
            )
        )
        stack.enter_context(
            patch(
                "deapp.application.runner.DropboxClient.from_settings",
                return_value=FakeDropboxContext(),
            )
        )
        stack.enter_context(
            patch(
                "deapp.application.runner.reconcile_pending_upload",
                side_effect=(
                    recovery_result
                    if isinstance(recovery_result, Exception)
                    else None
                ),
                return_value=(
                    None
                    if isinstance(recovery_result, Exception)
                    else recovery_result
                ),
            )
        )
        live_mock = stack.enter_context(
            patch(
                "deapp.application.runner._run_live_interval",
                side_effect=live_results,
            )
        )
        stack.enter_context(
            patch("deapp.application.runner.datetime", FrozenDateTime)
        )
        yield live_mock


class AutomaticContinuationTests(TestCase):
    def test_candidate_recovery_continues_from_committed_checkpoint(self) -> None:
        pending = make_pending()
        old_state = ExecutionState(
            datetime(2026, 11, 26, 8, 0, tzinfo=UTC),
            pending,
        )
        recovered_state = ExecutionState(pending.end_cutoff_utc, None)
        recovered_result = make_result(
            pending.start_cutoff_utc,
            pending.end_cutoff_utc,
            recovered=True,
        )
        next_result = make_result(pending.end_cutoff_utc, RUN_CUTOFF)

        with patched_runner(
            states_to_read=[old_state, recovered_state],
            recovery_result=recovered_result,
            live_results=[next_result],
        ) as live:
            result = runner.run_application([])

        self.assertEqual(result, next_result)
        live.assert_called_once()
        next_interval = live.call_args.args[0]
        self.assertEqual(next_interval.start_utc, pending.end_cutoff_utc)
        self.assertEqual(next_interval.end_utc, RUN_CUTOFF)
        self.assertTrue(next_interval.advances_checkpoint)

    def test_base_match_retries_saved_interval_then_continues(self) -> None:
        pending = make_pending()
        old_checkpoint = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
        old_state = ExecutionState(old_checkpoint, pending)
        cleared_state = ExecutionState(old_checkpoint, None)
        committed_state = ExecutionState(pending.end_cutoff_utc, None)

        retry_result = make_result(
            pending.start_cutoff_utc,
            pending.end_cutoff_utc,
        )
        next_result = make_result(pending.end_cutoff_utc, RUN_CUTOFF)

        with patched_runner(
            states_to_read=[old_state, committed_state],
            recovery_result=cleared_state,
            live_results=[retry_result, next_result],
        ) as live:
            result = runner.run_application([])

        self.assertEqual(result, next_result)
        self.assertEqual(live.call_count, 2)

        retried_interval = live.call_args_list[0].args[0]
        self.assertEqual(retried_interval.start_utc, pending.start_cutoff_utc)
        self.assertEqual(retried_interval.end_utc, pending.end_cutoff_utc)

        next_interval = live.call_args_list[1].args[0]
        self.assertEqual(next_interval.start_utc, pending.end_cutoff_utc)
        self.assertEqual(next_interval.end_utc, RUN_CUTOFF)

    def test_explicit_date_run_does_not_start_another_interval(self) -> None:
        pending = make_pending()
        state = ExecutionState(
            datetime(2026, 11, 26, 8, 0, tzinfo=UTC),
            pending,
        )
        recovered_state = ExecutionState(pending.end_cutoff_utc, None)
        recovered_result = make_result(
            pending.start_cutoff_utc,
            pending.end_cutoff_utc,
            recovered=True,
        )

        with patched_runner(
            states_to_read=[state, recovered_state],
            recovery_result=recovered_result,
            live_results=[],
        ) as live:
            result = runner.run_application(
                ["--start-date", "2026-11-27", "--end-date", "2026-11-27"]
            )

        self.assertEqual(result, recovered_result)
        live.assert_not_called()

    def test_divergent_remote_state_discards_pending_and_continues_automatic_run(
        self,
    ) -> None:
        pending = make_pending()
        state = ExecutionState(
            datetime(2026, 11, 26, 8, 0, tzinfo=UTC),
            pending,
        )
        discarded_state = ExecutionState(pending.end_cutoff_utc, None)
        discarded = PendingUploadDiscarded(
            pending=pending,
            state=discarded_state,
            remote_revision="rev-manual-change",
            remote_content_hash="remote-content-hash",
        )
        next_result = make_result(pending.end_cutoff_utc, RUN_CUTOFF)

        with patched_runner(
            states_to_read=[state],
            recovery_result=discarded,
            live_results=[next_result],
        ) as live:
            result = runner.run_application([])

        self.assertEqual(result, next_result)
        live.assert_called_once()
        next_interval = live.call_args.args[0]
        self.assertEqual(next_interval.start_utc, pending.end_cutoff_utc)
        self.assertEqual(next_interval.end_utc, RUN_CUTOFF)


if __name__ == "__main__":
    import unittest

    unittest.main()
