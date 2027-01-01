$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

& python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) { throw "Python 3.10 or newer is required." }

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    python -m venv .venv
}
& .venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements-dev.txt
if ($LASTEXITCODE -ne 0) { throw "Dependency install failed." }

# PyInstaller writes progress to stderr. Windows PowerShell 5.1 treats that as
# a terminating error when $ErrorActionPreference is Stop, so check its exit
# code explicitly instead.
$previous = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& .venv\Scripts\pyinstaller.exe `
    --noconfirm --clean --onefile --windowed `
    --name "ThotsauceDownloader" `
    --icon "app.ico" `
    --add-data "app.ico;." `
    --hidden-import websocket `
    --collect-submodules websocket `
    "app.py"
$buildExit = $LASTEXITCODE
$ErrorActionPreference = $previous
if ($buildExit -ne 0) { throw "PyInstaller failed with exit code $buildExit." }

Write-Host "Built: $PSScriptRoot\dist\ThotsauceDownloader.exe"
