# Windows executable packaging

DEApp and its two interactive authorization utilities can be built as separate
PyInstaller one-folder applications. Keep their three output folders together
under one package root. All executables read one shared `.env` from that root;
DEApp's other external configuration and writable files stay beside its own
executable. The notification PNG is resolved from the PyInstaller resource
directory.

## Build the three executables

Build on Windows with the same Python version used by the target environment.
From the repository root, activate the project virtual environment, install
the project, and install PyInstaller:

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
python -m pip install pyinstaller
```

Build each executable separately:

```powershell
pyinstaller --clean --noconfirm --onedir --paths src --console --name Authorize-Dropbox scripts\authorize_dropbox.py
pyinstaller --clean --noconfirm --onedir --paths src --console --name Authorize-Zoho scripts\authorize_zoho.py
pyinstaller --clean --noconfirm --onedir --paths src --windowed --name DEApp --icon src\icons\deapp.ico --add-data "src\icons\sam-ace-logo-256.png;icons" src\deapp\__main__.py
```

The two authorization executables keep their console for browser/code prompts.
The DEApp executable has no console and embeds `deapp.ico`; the PNG is added as
a bundled runtime resource for toast notifications. `--noconfirm` replaces an
existing output folder with the same name under `dist`.

## Deploy a code-only update

The current one-folder build embeds DEApp's Python application code in
`DEApp.exe`; `_internal` contains the Python runtime dependencies and bundled
resources. For a code-only change that does not add dependencies or change
bundled resources, replace the deployed `DEApp.exe` with the newly built one.
Keep the existing `_internal`, `config`, `data`, `logs`, and shared `.env`
files in place. If dependencies or bundled resources change, deploy the full
rebuilt `DEApp` folder so those files stay in sync with the executable.

## Prepare the portable folders

PyInstaller creates `dist\DEApp`, `dist\Authorize-Zoho`, and
`dist\Authorize-Dropbox`. Keep each executable together with its supporting
files, and keep the complete `dist` folder together. Place one shared `.env` at
the `dist` root and put DEApp-specific files beside `DEApp.exe`:

```text
dist/
|-- .env
|-- DEApp/
|   |-- DEApp.exe
|   |-- config/config.toml
|   |-- data/       # DEApp creates or updates state.json here
|   `-- logs/       # DEApp creates logs here
|-- Authorize-Zoho/
|   `-- Authorize-Zoho.exe
`-- Authorize-Dropbox/
    `-- Authorize-Dropbox.exe
```

Create the shared `.env` from the safe variable template in `.env.example`; it
can contain the union of settings needed by DEApp and both authorizers. Do not
put refresh tokens, authorization codes, or Zoho client secrets in it. The
authorizers save OAuth credentials to Windows Credential Manager. Run both
authorizers while signed in as the Windows account that will run DEApp. The
Zoho authorizer may remove migrated legacy entries from the shared `.env` file,
so keep the package root writable during authorization.

Copy an approved deployment `config/config.toml` into `dist\DEApp\config`.
Do not copy the development `data/state.json`; initialize production state
according to the workflow guide. DEApp writes its state and logs beside its
executable, so choose a writable installation folder. Move the complete `dist`
tree together so all three executables can find the shared `.env`. The current
repository configuration's Dropbox production path contains `Automation
Testing.xlsx`; confirm the intended production workbook before running a
production build.

## Verify on the target machine

Before scheduling production runs, launch each packaged executable from a
different working directory to confirm the paths are independent of the
current directory. Verify the toast icon, authorization prompts, log and state
creation, Dropbox test target, and Microsoft Excel behavior under the intended
Windows account. Do not use a production workbook for packaging verification.
