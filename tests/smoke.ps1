# Exercise every command against a throwaway fake install, on Windows.
# Windows counterpart of smoke.sh - same commands, same pass/fail output.
#
#   powershell -ExecutionPolicy Bypass -File tests\smoke.ps1
#
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Work = Join-Path ([System.IO.Path]::GetTempPath()) ("vengefly-smoke-" + [guid]::NewGuid())
$env:VENGEFLY_HOME = Join-Path $Work "home"
$env:VENGEFLY_NO_SELF_UPDATE = "1"
$Game = Join-Path $Work "game\Hollow Knight"
$Managed = Join-Path $Game "hollow_knight_Data\Managed"
$Downloads = Join-Path $Work "downloads"
$Fix = Join-Path $Root "tests\fixtures"

try {
    foreach ($dir in @("$Managed\Mods\FixtureLib", "$Managed\Mods\Disabled\FixtureMod", $Downloads)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    New-Item -ItemType File -Force -Path "$Game\hollow_knight.exe" | Out-Null
    Copy-Item "$Fix\modded\Assembly-CSharp.dll" "$Managed\Assembly-CSharp.dll"
    Copy-Item "$Fix\vanilla\Assembly-CSharp.dll" "$Managed\Assembly-CSharp.dll.v"
    Copy-Item "$Fix\FixtureLib.dll" "$Managed\Mods\FixtureLib\"
    Copy-Item "$Fix\FixtureMod.dll" "$Managed\Mods\Disabled\FixtureMod\"

    $env:PYTHONPATH = $Root
    python - $Game $Downloads $Fix @"
import sys, zipfile
from vengefly.config import Config
c = Config()
c["game_path"] = sys.argv[1]
c["downloads_path"] = sys.argv[2]
c["backup_saves_on_launch"] = False
with zipfile.ZipFile(sys.argv[2] + "/TestMod.zip", "w") as f:
    f.write(sys.argv[3] + "/FixtureMod.dll", "TestMod/TestMod.dll")
"@

    $failed = 0
    function Run([string]$command) {
        $arguments = $command.Split(" ")
        $output = ("n`nn`nn`n" | python -m vengefly @arguments 2>&1 | Out-String)
        if ($output -match "Traceback" -or $output -match "a bug in Vengefly") {
            Write-Host "FAIL  /$command"
            Write-Host ($output -split "`n" | Select-Object -First 25 | Out-String)
            $script:failed += 1
        } else {
            Write-Host "ok    /$command"
        }
    }

    foreach ($command in @(
        "toggle", "toggle fixturemod", "toggle fixturemod", "enable fixturemod",
        "ls", "ls --disabled", "ls --json", "add", "add TestMod", "info TestMod",
        "pin TestMod", "pin", "remove TestMod", "updates", "missing",
        "profiles", "profiles create Second", "profiles Second", "profiles save Second",
        "profiles share", "profiles rename Second Third", "profiles delete Third",
        "api", "api off", "api on", "backup", "backup list", "launch",
        "logs", "logs 5", "logs --errors", "logs player", "doctor", "search map",
        "path", "open nowhere", "settings", "settings auto_update on",
        "settings modlinks_url", "help", "help api", "bogus", "--version")) {
        Run $command
    }

    Write-Host "------------------------------"
    if ($failed -eq 0) {
        Write-Host "all checks passed"
    } else {
        Write-Host "$failed failed"
        exit 1
    }
}
finally {
    Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
}
