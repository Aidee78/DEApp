# Workflow, UTC cutoff, and Dropbox recovery

## Processing interval

Automatic runs process the half-open UTC interval
`[last_successful_cutoff_utc, run_cutoff_utc)`. The upper cutoff is captured
before Zoho mail retrieval. A message is processed only when its Zoho
`received_at` timestamp is at or after the saved cutoff and strictly before
the new cutoff. This lets the next automatic run begin exactly where the last
successful run stopped.

Command-line `--start-date` and `--end-date` values name WAT calendar dates
(UTC+01:00). The start is midnight at the start date. The end date is inclusive
and converted to midnight on the following date, which is the exclusive end of
the interval. A manual range after the initial run does not move the automatic
checkpoint. If no checkpoint exists, a successful run with an explicit start
date establishes the initial checkpoint at that run's end cutoff. A first
automatic run without either a checkpoint or `--start-date` is rejected.

The automatic checkpoint is stored as an ISO 8601 timestamp normalized to UTC,
for example `2026-11-26T07:30:00+00:00`. State is application data, not
configuration or a secret.

## State format and old test state

`data/state.json` uses this schema:

```json
{
  "version": 2,
  "last_successful_cutoff_utc": "2026-11-26T07:30:00+00:00",
  "pending_upload": null
}
```

`pending_upload` is populated before an upload can be sent. It records the
interval and whether it advances the checkpoint, the Dropbox revision and
content hash downloaded as the base, the hash of the validated local candidate,
and summary counts. DEApp writes state through a temporary file and replaces
the state file atomically.

The old `last_successful_date: "D"` format was used only with the test
workbook, so DEApp does not convert it into a production cutoff. If that old
field is present, an automatic production run stops and asks for an explicit
`--start-date`. Supplying `--start-date` ignores the test-only date value; the
first successful production upload then writes the UTC timestamp schema above.

## Workbook transaction

The production workflow performs these steps in order:

1. Resolve the UTC interval and retrieve subject-matched Zoho messages for the
   WAT dates touched by it.
2. Filter messages by their exact UTC received timestamps, parse their content,
   and convert the reports to workbook records.
3. Download the configured production workbook to a temporary local directory.
4. Validate the downloaded workbook, update it with Excel, close Excel, and
   validate the saved workbook again.
5. Calculate the candidate file's Dropbox content hash and persist a pending
   upload record.
6. Upload using Dropbox `WriteMode.update` with the downloaded revision.
7. After Dropbox returns metadata containing the new revision and matching
   content hash, write the new successful cutoff and clear the pending record.

Any failure before upload leaves the remote workbook and successful cutoff
unchanged. An upload conflict clears the pending record because Dropbox
definitively rejected that stale-revision write. An upload/network error with
no definite result leaves the record in place; the cutoff is not advanced.

## Recovering an uncertain upload

At the next run, DEApp handles a pending upload before considering new date
arguments. It downloads the current remote workbook and compares its Dropbox
revision and content hash with the journal:

| Remote workbook | DEApp action |
| --- | --- |
| Content hash matches the saved candidate | Treat the upload as committed, advance the checkpoint if this run was automatic, clear pending state, and do not append the records again. |
| Revision and content hash both match the saved base | Treat the upload as not applied, clear the journal, and retry the exact saved interval against a fresh local download. |
| Matches neither base nor candidate | Stop without changing the workbook or cutoff. Inspect Dropbox and reconcile manually before running again. |

This recovery addresses a lost response after Dropbox may have received the
file. It does not deduplicate workbook rows already present for other reasons;
workbook duplicate-row policy remains unresolved. Dropbox's SDK returns
`FileMetadata` on a successful upload rather than making an HTTP status code
the confirmation contract. DEApp uses the returned revision/hash and the
reconciliation journal to establish the outcome. Automatic SDK retries for
5xx errors are disabled so an upload with an uncertain response is not
silently replayed before this recovery logic can inspect Dropbox. Rate-limit
retries remain enabled.

### Planned: continue automatic processing after recovery

This behavior is **not implemented yet**. Currently, when an automatic
invocation confirms that a pending upload was committed, it completes that
invocation without processing a new interval. The intended follow-up is for an
invocation with no explicit `--start-date` or `--end-date` to process the next
automatic interval in the same invocation after recovery. If Dropbox still
matches the saved base, DEApp must first retry and successfully upload the
saved interval, then continue from the resulting checkpoint. Invocations with
explicit date arguments should not start an additional interval. The follow-up
interval must begin at the latest committed UTC checkpoint so the recovered or
retried interval is not repeated. See Phase 6 in the development plan.

## Operational boundary

The Phase 6 workflow is implemented but has not been integration-verified as
part of this change. The Phase 7 application lock is not integrated yet, so
concurrent production runs are not protected. Do not schedule unattended
production execution until the workflow is verified and the lock is in place.
