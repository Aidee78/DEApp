# DEApp

DEApp retrieves defined emails from Zoho Mail, extracts and validates their data, updates an Excel workbook stored in Dropbox, and records a successful UTC cutoff after upload confirmation. The command-line workflow is implemented; integration verification and the Phase 7 application lock are still required before unattended production use.

## Requirements

- Python 3.14.7 or later
- Windows is the target platform.
- Microsoft Excel must be installed on the target Windows machine for the `xlwings` workbook update.
- Configure the production workbook path in `config/config.toml` before running DEApp. The test workbook path is only for the separate integration runner.

## Setup

From the project root, create and activate a virtual environment:

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

## Command-line date options

DEApp accepts optional start and end dates:

```powershell
python -m deapp
python -m deapp --start-date 2026-10-01
python -m deapp --end-date 2026-10-15
python -m deapp --start-date 2026-10-01 --end-date 2026-10-15
```

An automatic run starts from `last_successful_cutoff_utc` in `data/state.json`
and captures its new UTC cutoff before retrieving mail. Date overrides use
WAT calendar days; `--end-date` includes the whole named date. Later manual
date-range runs do not move the automatic checkpoint. The first successful
run with an explicit `--start-date` establishes the initial cutoff. The old
date-only test state is not treated as a production cutoff. See the
[workflow and state guide](docs/WORKFLOW_AND_STATE.md) for date boundaries,
state initialization, and upload recovery.

## Activity-record consolidation

The approved rules for consolidating extracted activity records are in the
[activity-record consolidation guide](docs/RECORD_CONSOLIDATION.md). Records
are grouped only when their type and the values and flags for date, shift,
and batch number match. Workbook duplicate-row behavior remains a separate
open decision. Pending Dropbox uploads are reconciled by comparing the remote
revision and Dropbox content hash before DEApp retries or advances the cutoff.

## Zoho authorization

Zoho desktop OAuth setup and secure token storage are documented in the
[Zoho setup guide](docs/ZOHO_SETUP.md). The authorization utility stores the
refresh token in Windows Credential Manager, not in `.env`.

## Dropbox setup

Dropbox authorization and transfer setup are documented in the
[Dropbox setup guide](docs/DROPBOX_SETUP.md). Configure separate production
and test workbook paths before use. The Dropbox service stores its refresh token
in Windows Credential Manager and uses a remote revision check before replacing
a workbook.

## Windows executable packaging

See the [Windows packaging guide](docs/PACKAGING.md) for portable PyInstaller
builds of DEApp and both authorization utilities, including external
configuration and runtime file placement.
