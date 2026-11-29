"""Date parsing and UTC cutoff-range resolution for DEApp."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from deapp.application.exceptions import DateRangeError


UTC = timezone.utc
BUSINESS_TIMEZONE = timezone(timedelta(hours=1), name="WAT")


@dataclass(frozen=True, slots=True)
class CutoffInterval:
    """A half-open UTC interval and whether success advances automatic state."""

    start_utc: datetime
    end_utc: datetime
    advances_checkpoint: bool


def resolve_cutoff_interval(
    *,
    start_date: date | None,
    end_date: date | None,
    last_successful_cutoff_utc: datetime | None,
    now: datetime | None = None,
) -> CutoffInterval:
    """Resolve local date overrides into the processing interval ``[start,end)``.

    Explicit dates use WAT midnight boundaries. An automatic run starts from
    the saved UTC cutoff and ends at the current UTC time. A successful first
    run with an explicit start establishes the initial checkpoint; later
    explicit date runs leave the automatic checkpoint unchanged.
    """
    # if either the start or end date was supplied, then this is surely a manual run
    explicit_dates = start_date is not None or end_date is not None
    if start_date is not None:
        # here the start date was supplied.
        # so start_utc is the start_date at mid-night.
        start_utc = datetime.combine(
            start_date,
            time.min,
            tzinfo=BUSINESS_TIMEZONE,
        ).astimezone(UTC)

    elif last_successful_cutoff_utc is not None:
        # else if no start_date was supplied but the last_sucessful_cutoff was 
        # supplied, use it.
        start_utc = _as_utc(last_successful_cutoff_utc)
    else:
        # else an, Error is raised
        # the first run must be a manual run.
        raise DateRangeError(
            "A start date is required before DEApp has a saved UTC cutoff."
        )

    if end_date is not None:
        try:
            exclusive_end_date = end_date + timedelta(days=1)
        except OverflowError as error:
            raise DateRangeError(
                "The end date is outside the supported range."
            ) from error
        end_utc = datetime.combine(
            exclusive_end_date,
            time.min,
            tzinfo=BUSINESS_TIMEZONE,
        ).astimezone(UTC)
    else:
        current = datetime.now(UTC) if now is None else _as_utc(now)
        end_utc = current

    if end_utc <= start_utc:
        raise DateRangeError(
            "The processing end cutoff must be later than the start cutoff."
        )

    return CutoffInterval(
        start_utc=start_utc,
        end_utc=end_utc,
        advances_checkpoint=(
            not explicit_dates or last_successful_cutoff_utc is None
        ),
    )


def _as_utc(value: datetime) -> datetime:
    """Reject naive timestamps and normalize aware values to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise DateRangeError("Cutoff timestamps must include a timezone.")
    return value.astimezone(UTC)


def parse_iso_date(value: str) -> date:
    """Parse a date in the exact YYYY-MM-DD format."""
    try:
        parsed_date = date.fromisoformat(value)
    except ValueError as error:
        raise DateRangeError(
            f"invalid date {value!r}; expected YYYY-MM-DD"
        ) from error

    if parsed_date.isoformat() != value:
        raise DateRangeError(
            f"invalid date {value!r}; expected YYYY-MM-DD"
        )

    return parsed_date


def resolve_date_range(
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    last_successful_date: date | None = None,
    today: date | None = None,
) -> tuple[date, date]:
    """Resolve optional date overrides into a validated processing range.

    A missing end date defaults to today. A missing start date defaults to
    the last successful processing date, which is included again for now.
    On a first run without a saved date, the caller must provide a start date.
    """
    current_date = date.today() if today is None else today
    resolved_end = current_date if end_date is None else end_date
    resolved_start = (
        last_successful_date if start_date is None else start_date
    )

    if resolved_start is None:
        raise DateRangeError(
            "A start date is required when there is no last successful date."
        )

    if resolved_start > resolved_end:
        raise DateRangeError(
            "The start date must be on or before the end date."
        )

    return resolved_start, resolved_end
