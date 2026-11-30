"""Persist DEApp's successful UTC cutoff and any pending Dropbox upload."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from deapp.application.exceptions import StateError
from deapp.logging.logger import log_function_call


UTC = timezone.utc
BUSINESS_TIMEZONE = timezone(timedelta(hours=1), name="WAT")
STATE_VERSION = 2


@dataclass(frozen=True, slots=True)
class PendingUpload:
    """Information needed to reconcile an upload after a lost response."""

    run_id: str
    start_cutoff_utc: datetime
    end_cutoff_utc: datetime
    advances_checkpoint: bool
    base_revision: str
    base_content_hash: str
    candidate_content_hash: str
    messages_processed: int
    records_prepared: int


@dataclass(frozen=True, slots=True)
class ExecutionState:
    """Last confirmed cutoff plus an optional uncommitted Dropbox transaction."""

    last_successful_cutoff_utc: datetime | None = None
    pending_upload: PendingUpload | None = None


@log_function_call
def read_execution_state(
    state_file: Path,
    *,
    ignore_legacy_test_date: bool = False,
) -> ExecutionState:
    """Read the UTC timestamp state used by the production workflow.

    The date-only schema belonged to the test workflow and is not a valid
    production cutoff. An explicit initial start date may ignore that old
    test-only value so the first successful production upload seeds UTC state.
    """
    state_file = Path(state_file)
    try:
        contents = state_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        # if there is no state file return
        # ExecutionState(
        # last_successful_cutoff and pending upload as both None
        # )
        return ExecutionState()
    except OSError as error:
        raise StateError(f"Could not read state file: {state_file}") from error

    try:
        raw_state = json.loads(contents)
    except json.JSONDecodeError as error:
        raise StateError(f"State file is not valid JSON: {state_file}") from error

    if not isinstance(raw_state, dict):
        raise StateError(f"State file must contain a JSON object: {state_file}")
    if not raw_state:
        # if there the state file is completely empty return
        # ExecutionState(
        # last_successful_cutoff and pending upload as both None
        # )
        return ExecutionState()

    if "last_successful_cutoff_utc" in raw_state:
        cutoff_value = raw_state["last_successful_cutoff_utc"]
    else:
        cutoff_value = None

    if cutoff_value is not None:
        cutoff = _parse_aware_datetime(
            cutoff_value,
            "last_successful_cutoff_utc",
            state_file,
        )
    elif "last_successful_cutoff_utc" in raw_state:
        cutoff = None
    elif "last_successful_date" in raw_state:
        # this is for the case where the state file was written in the old way
        # that used date instead of the datetime format. so we treat it as a fresh
        # start.
        if ignore_legacy_test_date:
            return ExecutionState()
        raise StateError(
            "The state file contains the old test-only date checkpoint. "
            "Start production with --start-date to establish a UTC cutoff."
        )
    else:
        raise StateError(
            "State file must contain 'last_successful_cutoff_utc': "
            f"{state_file}"
        )

    pending_value = raw_state.get("pending_upload")
    pending = (
        None
        if pending_value is None
        else _parse_pending_upload(pending_value, state_file)
    )
    # at this point it means the application must have been run during prodcution b4
    # so this is the normal flow
    # cutoff can't be none at this point, but it is possible there is a pending upload.
    return ExecutionState(cutoff, pending)


@log_function_call
def write_execution_state(
    state_file: Path,
    state: ExecutionState,
) -> None:
    """Atomically persist the cutoff and pending-upload journal together."""
    payload: dict[str, object] = {
        "version": STATE_VERSION,
        "last_successful_cutoff_utc": (
            _as_utc(state.last_successful_cutoff_utc).isoformat()
            if state.last_successful_cutoff_utc is not None
            else None
        ),
        "pending_upload": (
            _pending_to_json(state.pending_upload)
            if state.pending_upload is not None
            else None
        ),
    }
    _atomic_write_json(Path(state_file), payload)


def _parse_aware_datetime(
    value: object,
    field_name: str,
    state_file: Path,
) -> datetime:
    if not isinstance(value, str):
        raise StateError(
            f"State field {field_name!r} must be a timezone-aware timestamp: "
            f"{state_file}"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise StateError(
            f"State field {field_name!r} is not a valid timestamp: {state_file}"
        ) from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StateError(
            f"State field {field_name!r} must include a timezone: {state_file}"
        )
    return parsed.astimezone(UTC)


def _parse_legacy_date(value: object, state_file: Path) -> date:
    if not isinstance(value, str):
        raise StateError(
            f"Legacy state field 'last_successful_date' must be a date: {state_file}"
        )
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise StateError(
            f"State file contains an invalid last_successful_date: {state_file}"
        ) from error
    if parsed.isoformat() != value:
        raise StateError(
            f"Legacy state date must use YYYY-MM-DD format: {state_file}"
        )
    return parsed


def _parse_pending_upload(value: object, state_file: Path) -> PendingUpload:
    if not isinstance(value, dict):
        raise StateError(f"Pending upload state is invalid: {state_file}")

    run_id = value.get("run_id")
    base_revision = value.get("base_revision")
    base_hash = value.get("base_content_hash")
    candidate_hash = value.get("candidate_content_hash")
    advances = value.get("advances_checkpoint")
    messages = value.get("messages_processed")
    records = value.get("records_prepared")

    string_values = (run_id, base_revision, base_hash, candidate_hash)
    if not all(isinstance(item, str) and item for item in string_values):
        raise StateError(f"Pending upload identifiers are invalid: {state_file}")
    if not isinstance(advances, bool):
        raise StateError(f"Pending upload checkpoint flag is invalid: {state_file}")
    if (
        isinstance(messages, bool)
        or not isinstance(messages, int)
        or messages < 0
        or isinstance(records, bool)
        or not isinstance(records, int)
        or records < 0
    ):
        raise StateError(f"Pending upload counts are invalid: {state_file}")

    start = _parse_aware_datetime(
        value.get("start_cutoff_utc"), "start_cutoff_utc", state_file
    )
    end = _parse_aware_datetime(
        value.get("end_cutoff_utc"), "end_cutoff_utc", state_file
    )
    if start >= end:
        raise StateError(f"Pending upload interval is empty or reversed: {state_file}")

    return PendingUpload(
        run_id=run_id,
        start_cutoff_utc=start,
        end_cutoff_utc=end,
        advances_checkpoint=advances,
        base_revision=base_revision,
        base_content_hash=base_hash,
        candidate_content_hash=candidate_hash,
        messages_processed=messages,
        records_prepared=records,
    )


def _pending_to_json(pending: PendingUpload) -> dict[str, object]:
    return {
        "run_id": pending.run_id,
        "start_cutoff_utc": _as_utc(pending.start_cutoff_utc).isoformat(),
        "end_cutoff_utc": _as_utc(pending.end_cutoff_utc).isoformat(),
        "advances_checkpoint": pending.advances_checkpoint,
        "base_revision": pending.base_revision,
        "base_content_hash": pending.base_content_hash,
        "candidate_content_hash": pending.candidate_content_hash,
        "messages_processed": pending.messages_processed,
        "records_prepared": pending.records_prepared,
    }


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise StateError("Execution timestamps must include a timezone.")
    return value.astimezone(UTC)


def _atomic_write_json(state_file: Path, payload: dict[str, object]) -> None:
    contents = json.dumps(payload, indent=2) + "\n"
    temporary_file: Path | None = None
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_file.parent,
            prefix=f".{state_file.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_file = Path(file.name)
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        temporary_file.replace(state_file)
    except OSError as error:
        if temporary_file is not None:
            try:
                temporary_file.unlink(missing_ok=True)
            except OSError as cleanup_error:
                error.add_note(
                    "State temporary-file cleanup also failed "
                    f"({type(cleanup_error).__name__})."
                )
        raise StateError(f"Could not write state file: {state_file}") from error


# Date-only helpers remain for the Phase 2 date-range compatibility API. The
# production workflow uses the timestamp functions above.
def read_last_successful_date(state_file: Path) -> date | None:
    """Read a date-compatible checkpoint for the legacy date-only helper.

    Timestamp state is represented by its West Africa Time calendar date so
    callers using the older date-range API resume on the date at the cutoff.
    """
    try:
        contents = Path(state_file).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise StateError(f"Could not read state file: {state_file}") from error

    try:
        state = json.loads(contents)
    except json.JSONDecodeError as error:
        raise StateError(f"State file is not valid JSON: {state_file}") from error
    if not isinstance(state, dict):
        raise StateError(f"State file must contain a JSON object: {state_file}")
    if not state:
        return None
    if "last_successful_cutoff_utc" in state:
        value = state["last_successful_cutoff_utc"]
        if value is None:
            return None
        return _parse_aware_datetime(
            value,
            "last_successful_cutoff_utc",
            Path(state_file),
        ).astimezone(BUSINESS_TIMEZONE).date()
    return _parse_legacy_date(state.get("last_successful_date"), Path(state_file))


def write_last_successful_date(state_file: Path, successful_date: date) -> None:
    """Atomically write the legacy date schema for the Phase 2 helper."""
    _atomic_write_json(
        Path(state_file),
        {"last_successful_date": successful_date.isoformat()},
    )
