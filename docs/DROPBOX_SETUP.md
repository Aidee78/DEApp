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

The command-line runner constructs the production workflow using the configured
production workbook path. Live integration verification remains outstanding.
Do not point an integration run at the production workbook; use
`tests/integration/run_dropbox_test.py` and a separately configured test path.
