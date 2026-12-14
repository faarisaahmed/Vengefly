# Install the `vengefly` launcher onto your PATH. Windows counterpart of
# install.sh - it writes one .cmd shim that points back at this folder.
#
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
#
$ErrorActionPreference = "Stop"

$SrcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not (Test-Path (Join-Path $SrcDir "vengefly"))) {
    Write-Error "install.ps1: run this from the Vengefly source folder."
}

# `py` is the launcher the python.org installer adds; `python` is what the
# Microsoft Store build and most PATH setups provide.
# get.ps1 passes its private Python in VENGEFLY_PYTHON when the system has none.
$Python = $env:VENGEFLY_PYTHON
foreach ($candidate in @("py", "python", "python3")) {
    if ($Python) { break }
    $found = Get-Command $candidate -ErrorAction SilentlyContinue
    if (-not $found) { continue }
    $version = & $candidate -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
    if ($LASTEXITCODE -eq 0 -and [version]$version -ge [version]"3.8") {
        $Python = $candidate
        break
    }
}
if (-not $Python) {
    Write-Error "vengefly needs Python 3.8 or newer. The easy way: irm https://raw.githubusercontent.com/faarisaahmed/Vengefly/main/get.ps1 | iex sets up a private Python for Vengefly. Or install it from https://www.python.org/downloads/ and reopen this window."
}

$BinDir = if ($env:BIN_DIR) { $env:BIN_DIR } else { Join-Path $env:LOCALAPPDATA "Programs\vengefly" }
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$Target = Join-Path $BinDir "vengefly.cmd"

@"
@echo off
rem vengefly - Hollow Knight mod manager
if "%VENGEFLY_DIR%"=="" set "VENGEFLY_DIR=$SrcDir"
if not exist "%VENGEFLY_DIR%\vengefly" (
  echo vengefly: source not found at %VENGEFLY_DIR% 1>&2
  echo           set VENGEFLY_DIR to the folder containing the vengefly\ package. 1>&2
  exit /b 1
)
set "PYTHONPATH=%VENGEFLY_DIR%;%PYTHONPATH%"
"$Python" -m vengefly %*
"@ | Set-Content -Path $Target -Encoding ASCII

Write-Host "Installed $Target"

# Put the shim on PATH for future terminals, without disturbing what's there.
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath -split ";" -notcontains $BinDir) {
    $joined = if ([string]::IsNullOrEmpty($userPath)) { $BinDir } else { "$userPath;$BinDir" }
    [Environment]::SetEnvironmentVariable("Path", $joined, "User")
    Write-Host "Added $BinDir to your PATH. Open a new terminal, then run: vengefly"
} else {
    Write-Host "Run: vengefly"
}
