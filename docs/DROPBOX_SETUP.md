# Dropbox setup

DEApp uses Dropbox's Python SDK to download one configured workbook, update a
local working copy, validate that copy, then upload it only if the Dropbox file
is still at the revision DEApp downloaded.

## Dropbox app

Create a scoped Dropbox app. Choose App Folder access if the workbook can live
inside the app folder. If DEApp must access a workbook elsewhere in the account,
the app needs Full Dropbox access. Grant only these file scopes:

- `files.content.read`
- `files.content.write`

The existing workbook path and a separate test workbook path must be set in
`config/config.toml` under `[dropbox]`. Dropbox paths start with `/` and are
relative to the app's configured access root. Do not use the production path for
integration runs.

```toml
[dropbox]
workbook_path = "/folder/production-workbook.xlsx"
test_workbook_path = "/DEApp-test/test-workbook.xlsx"
```

These are examples only; replace them with the actual paths in the authorized
Dropbox account. `DropboxClient.from_settings(settings, test_mode=True)` requires
the test path and does not fall back to the production path.

## Authorize the Windows account

Set `DROPBOX_APP_KEY` in the local `.env` file, then run:

```powershell
python scripts/authorize_dropbox.py
```

The script uses PKCE, requests offline access, and stores the refresh token in
Windows Credential Manager. It does not print or save the token in `.env`. Run
authorization as the same Windows account that will run DEApp, including the
Task Scheduler account.

## Transfer safeguards

`download_workbook()` writes to a staging file, verifies its size and Dropbox
content hash, then atomically installs the local copy. It returns the Dropbox
revision and content hash captured at download time. The production workflow
validates the local workbook before and after Excel updates.

Each workbook download and upload uses a newly created Dropbox SDK client with
its own TLS-verified HTTP session. DEApp closes that session when the transfer
finishes, so a later operation does not reuse a connection left idle during
workbook processing. Fresh sessions reduce stale pooled-connection reuse; they
do not prevent resets caused by the network, proxy, or Dropbox service.

Transfer logs share an operation ID and record the endpoint, elapsed time,
response status and Dropbox request ID when available. When no response arrives,
the transport logger records the exception type chain without logging request
headers, authorization tokens, or workbook contents. Download API and network
failures are reported separately from local staging or file-system failures. A
failed download removes its staging file and does not install an incomplete copy
over the existing local workbook. DEApp does not automatically retry
connection-level failures; the SDK's configured rate-limit retries remain
enabled. The workflow stops after a transfer failure and can attempt the
interval again later.

The upload uses Dropbox `WriteMode.update` with that captured revision,
`autorename=False`, and `strict_conflict=True`. If another user or process
changed or removed the remote file, upload fails with `DropboxConflictError`;
DEApp does not retry with unconditional overwrite. Before upload, the workflow
durably records the interval, base revision/hash, and validated candidate hash.
The SDK returns `FileMetadata` (including the new revision and content hash)
for a confirmed upload. It does not expose an HTTP status code as the success
contract. If the network fails without a definite response, DEApp leaves the
pending record and checks the remote workbook on the next run before deciding
whether to commit the cutoff, retry the saved interval, or stop for manual
reconciliation. DEApp disables the SDK's automatic 5xx retries so a lost
upload response is not replayed behind the journal's back; rate-limit retries
remain enabled. See the [workflow and state guide](WORKFLOW_AND_STATE.md).
The SDK's single-request upload is limited to 150 MiB; larger workbooks require
an upload-session implementation, which is not included yet.

After the SDK exhausts retries for HTTP 429, DEApp logs the response code and
notifies the user that the workbook may be open or another Dropbox write may
be in progress. A 429 means Dropbox rate limited the request; it does not
confirm that the workbook is open. For HTTP 409 `path.conflict`, DEApp reports
that the remote revision changed after download. The workbook may have been
opened or edited during processing, but the conflict alone does not establish
that it was open at upload time. Both outcomes stop the run without advancing
the successful-processing checkpoint.

## Dropbox file-lock detection

Before downloading and before uploading, DEApp checks Dropbox metadata for an
active file lock. It also inspects metadata returned by the download and checks
the current lock status after Dropbox rejects an upload, covering locks that
appear between the preflight check and transfer. If a lock is reported,
`DropboxFileLockedError` stops processing and names the lock holder when
Dropbox provides a display name. A definite lock rejection during upload clears
the pending-upload journal but does not advance the processing checkpoint. If
recovery cannot download a locked workbook, its pending journal remains for a
later run.

This detects Dropbox's explicit file-lock feature. It does not detect whether a
user merely has the workbook open in Excel. The message asks the lock holder to
unlock editing in Dropbox and close Excel if the workbook is open; closing Excel
alone may not release a Dropbox lock. See [Dropbox's file-locking
requirements](https://help.dropbox.com/organize/file-locking).

Dropbox associates the lock with the Dropbox account identity, not a particular
DEApp process. Two installations authorized as the same Dropbox account must
not rely on file-lock detection as their only concurrency control. DEApp does
not acquire or release Dropbox locks. Automatic lock acquisition and release
remain future work; if added, crash and uncertain-upload recovery must be
defined and tested against the test workbook first.

The command-line runner constructs the production workflow using the configured
production workbook path. Live integration verification remains outstanding.
Do not point an integration run at the production workbook; use
`tests/integration/run_dropbox_test.py` and a separately configured test path.
