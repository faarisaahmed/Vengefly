#!/bin/sh
# Exercise every command against a throwaway fake install.
# Usage: tests/smoke.sh
# Builds a minimal Windows-layout install from the fixture assemblies, so it
# works on any machine. The real game is never touched.
set -e

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
export VENGEFLY_HOME="$WORK/home"
export VENGEFLY_NO_SELF_UPDATE=1
GAME="$WORK/game/Hollow Knight"
MANAGED="$GAME/hollow_knight_Data/Managed"
DOWNLOADS="$WORK/downloads"
FIX="$ROOT/tests/fixtures"

cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT

mkdir -p "$MANAGED/Mods/FixtureLib" "$MANAGED/Mods/Disabled/FixtureMod" "$DOWNLOADS"
: > "$GAME/hollow_knight.exe"
cp "$FIX/modded/Assembly-CSharp.dll" "$MANAGED/Assembly-CSharp.dll"
cp "$FIX/vanilla/Assembly-CSharp.dll" "$MANAGED/Assembly-CSharp.dll.v"
cp "$FIX/FixtureLib.dll" "$MANAGED/Mods/FixtureLib/"
cp "$FIX/FixtureMod.dll" "$MANAGED/Mods/Disabled/FixtureMod/"

PYTHONPATH="$ROOT" python3 - "$GAME" "$DOWNLOADS" "$FIX" <<'PY'
import sys, zipfile
from vengefly.config import Config
c = Config()
c["game_path"] = sys.argv[1]
c["downloads_path"] = sys.argv[2]
c["backup_saves_on_launch"] = False
with zipfile.ZipFile(sys.argv[2] + "/TestMod.zip", "w") as f:
    f.write(sys.argv[3] + "/FixtureMod.dll", "TestMod/TestMod.dll")
PY

run() {
  printf 'n\nn\nn\n' | PYTHONPATH="$ROOT" python3 -m vengefly "$@" > "$WORK/out.txt" 2>&1 || true
  if grep -q -e Traceback -e "a bug in Vengefly" "$WORK/out.txt"; then
    echo "FAIL  /$*"; sed -n '1,25p' "$WORK/out.txt"; FAILED=$((FAILED+1))
  else
    printf 'ok    /%s\n' "$*"
  fi
}

FAILED=0
run toggle
run toggle fixturemod
run toggle fixturemod
run enable fixturemod
run ls
run ls --disabled
run ls --json
run add
run add TestMod
run info TestMod
run pin TestMod
run pin
run remove TestMod
run updates
run missing
run profiles
run profiles create Second
run profiles Second
run profiles save Second
run profiles share
run profiles rename Second Third
run profiles delete Third
run api
run api off
run api on
run backup
run backup list
run launch
run logs
run logs 5
run logs --errors
run logs player
run doctor
run search map
run search '#boss'
run add "$DOWNLOADS/TestMod.zip"
run remove TestMod
run path
run open nowhere
run settings
run settings auto_update on
run settings modlinks_url
run help
run help api
run bogus
run --version

echo "------------------------------"
if [ "$FAILED" -eq 0 ]; then
  echo "all checks passed"
else
  echo "$FAILED failed"; exit 1
fi
