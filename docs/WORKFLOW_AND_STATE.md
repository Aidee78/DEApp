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

1. Resolve the UTC interval and download the configured production workbook to
   a temporary local directory.
2. Validate the downloaded workbook and load the four required reference
   tables from its `DATA VALIDATION` sheet. If any table is missing or invalid,
   stop before retrieving Zoho messages.
3. Retrieve subject-matched Zoho messages for the WAT dates touched by the
   interval. Filter by their exact UTC received timestamps, parse their
   content, and convert the reports using the loaded workbook reference data.
   Missing report types, a day-scoped Zoho search HTTP 404, an unavailable or
   malformed individual message, a missing message timestamp, and an email
   parsing failure are logged and skipped. DEApp sends a warning notification
   naming any missing report types and business date. Other Zoho failures,
   including authentication, network, and non-404 API failures, stop the run.
   Successfully parsed reports continue through the workflow when another
   message is skipped.
4. If records are available, update the same local workbook with Excel, close
   Excel, and validate the saved workbook again. If the interval produces no
   usable records, keep the already validated local download unchanged and
   continue to the upload step.
5. Calculate the candidate file's Dropbox content hash and persist a pending
   upload record.
6. Upload using Dropbox `WriteMode.update` with the downloaded revision.
7. After Dropbox returns metadata containing the new revision and matching
   content hash, write the new successful cutoff and clear the pending record.

Critical failures before upload leave the remote workbook and successful
cutoff unchanged. Skipped mail and parsing problems are not fatal: DEApp
uploads the workbook with the records that were prepared. If no usable records
were prepared, it uploads the validated workbook unchanged. The automatic
checkpoint advances only after Dropbox confirms either upload. An upload
conflict clears the pending record because Dropbox
definitively rejected that stale-revision write. A confirmed Dropbox file lock
also clears the pending record after the rejected upload; the cutoff is not
advanced. If a lock prevents download during pending-upload recovery, the
pending record stays in place for a later run. An upload/network error with no
definite result leaves the record in place; the cutoff is not advanced at that
time. A later reconciliation may advance it under the divergent-remote rule
below.

## Recovering an uncertain upload

At the next run, DEApp handles a pending upload before considering new date
arguments. It downloads the current remote workbook and compares its Dropbox
revision and content hash with the journal:

| Remote workbook | DEApp action |
| --- | --- |
| Content hash matches the saved candidate | Treat the upload as committed, advance the checkpoint if the saved interval was automatic, clear pending state, and do not append the records again. |
| Revision and content hash both match the saved base | Treat the upload as not applied, clear the journal, and retry the exact saved interval against a fresh local download. |
| Matches neither base nor candidate | Treat the current remote workbook as authoritative, warn that the saved interval is being discarded and will not be retried, clear the pending journal, and advance the checkpoint to at least the end of that interval. Do not overwrite the current remote workbook during reconciliation. |

The mismatch case means DEApp cannot establish whether the pending records
made it into the current workbook. They may be missing or may already be
present. The automatic checkpoint moves forward so a later automatic run can
start after the discarded interval; the checkpoint never moves backwards if a
historical manual interval ends before it. Review the workbook and run a
specific manual range only if the records need to be applied again. A manual
invocation that encounters a discarded pending upload stops after reporting
the discard; it does not also process its requested date range.

This recovery addresses a lost response after Dropbox may have received the
file. It does not deduplicate workbook rows already present for other reasons;
workbook duplicate-row policy remains unresolved. Dropbox's SDK returns
`FileMetadata` on a successful upload rather than making an HTTP status code
the confirmation contract. DEApp uses the returned revision/hash and the
reconciliation journal to establish the outcome. Automatic SDK retries for
5xx errors are disabled so an upload with an uncertain response is not
silently replayed before this recovery logic can inspect Dropbox. Rate-limit
retries remain enabled.

### Automatic continuation after recovery

For an automatic invocation, DEApp resolves the pending upload first. If the
remote candidate is confirmed, it continues from the committed checkpoint. If
the remote workbook still matches the saved base, DEApp retries the saved
interval and continues only after that upload succeeds. If the remote workbook
matches neither, DEApp discards the pending transaction, advances the
checkpoint past its interval, and continues with the next automatic interval
from the current remote workbook. The next interval ends at the cutoff
captured when the invocation started. An invocation with explicit date
arguments resolves the pending upload and then returns without starting a
second interval.

## Reading workflow logs

Log timestamps end in `Z` and are UTC. Workflow messages include the exact
half-open UTC interval (`[start, end)`), the WAT dates touched by that interval,
whether it advances the automatic checkpoint, and the checkpoint before and
after the Dropbox transaction. Zoho search and selection entries include the
date searched, result counts, and the subject and UTC received time of each
target report actually processed. Dropbox entries include the configured file
path, revision, and content hashes used to track the conditional upload and
pending-upload recovery. Email bodies, credentials, and tokens are not logged.

## Operational boundary

The Phase 6 workflow has been completed and tested. The production runner
acquires a Windows application lock before reading execution state and holds it
through pending-upload recovery, Dropbox workbook processing, and checkpoint
updates. Concurrent-run verification remains part of Phase 7 acceptance; do
not schedule unattended production execution until that verification and the
remaining Phase 7 production-readiness checks are complete.

## Single-instance application lock

The production runner uses `deapp.lock` in the same directory as the configured
state file. Runs that share this state directory therefore contend for the same
lock. DEApp opens the lock file and asks Windows to lock byte zero without
waiting. If another process owns that byte, the new process exits with an
`InstanceAlreadyRunningError` before it reads state or contacts Zoho or
Dropbox. Other lock-file access failures stop the run with a `LockError`.

The lock is held for the complete production run, including pending-upload
reconciliation and the Dropbox transaction. The operating-system lock is
released when DEApp exits or closes its handle. The `deapp.lock` file may remain
on disk; its existence does not indicate an active run. No marker byte is
written: every process locks the same byte, and Windows supports locking a
region that extends beyond the current end of the file. This avoids a race
between two processes trying to initialize an empty lock file.

Processes must use the same configured state directory to coordinate through
this lock. Separate installations or configurations with different state
directories have different lock files and do not block each other. Direct
calls to lower-level workflow functions do not acquire this production lock;
the supported application entry point is `python -m deapp`.
