<img src="docs/assets/logo.png" alt="Vengefly" width="120" align="right">

# Vengefly

[![release](https://img.shields.io/github/v/release/faarisaahmed/Vengefly?label=release)](https://github.com/faarisaahmed/Vengefly/releases/latest)
[![downloads](https://img.shields.io/github/downloads/faarisaahmed/Vengefly/total)](https://github.com/faarisaahmed/Vengefly/releases)
[![ci](https://github.com/faarisaahmed/Vengefly/actions/workflows/ci.yml/badge.svg)](https://github.com/faarisaahmed/Vengefly/actions/workflows/ci.yml)

A terminal mod manager for **Hollow Knight**, built on the **Modding API** and
the community's **ModLinks** index. It runs wherever the game does:
**Windows, macOS and Linux**, from **Steam, GOG or the Xbox app**, as the
native build or as the Windows build under **Wineskin, Porting Kit,
CrossOver, Whisky, Wine or Proton**.

```
vengefly> /search #boss

ModLinks  · #boss  ·  ✓ installed  ↑ update  ★ new

   [ ] Abskoth                  1.0.0.0
   [x] Ancient Aspid            1.0.0.9   ★
 ❯ [x] Pale Court               1.1.1.7

  A new area and boss rush  ·  needs FrogCore, SFCore, Vasi
```

- **Install mods from a list.** `/search` browses every mod in ModLinks,
  grouped by category. Mark with space, press enter, and every dependency
  comes along — each download checked against its SHA-256.
- **The Modding API in one command.** `/api install` fetches the build that
  matches your game version and keeps the vanilla file. `/api off` plays
  vanilla without uninstalling anything.
- **Find out why a mod didn't load.** `/doctor` reads ModLog.txt and the
  Mods folder: crashed mods, duplicates, DLLs a folder too deep, missing
  libraries, an API a game update removed. Most fixes are one keypress.
- **Nexus mods install themselves.** Download one in your browser and Vengefly
  picks it up.
- **Profiles you can share**, update checks, pinning, and save backups before
  every launch — without ever typing a mod's folder name.

Pure Python 3, standard library only — down to reading .NET assembly
metadata. No pip, no build step, no .NET.

**[faarisaahmed.github.io/Vengefly](https://faarisaahmed.github.io/Vengefly/)** has
the install command for your system with a copy button.

## Quick start

**Mac or Linux:** open Terminal and run

```sh
curl -fsSL https://raw.githubusercontent.com/faarisaahmed/Vengefly/main/get.sh | sh
```

**Windows:** open PowerShell and run

```powershell
irm https://raw.githubusercontent.com/faarisaahmed/Vengefly/main/get.ps1 | iex
```

**Homebrew:**

```sh
brew install faarisaahmed/tap/vengefly
```

Then **open a new window** and type `vengefly`. It finds the game, offers to
install the Modding API, adopts any mods you already have, and you're in.

**No Python needed.** If your computer doesn't have Python 3.8 or newer, the
installer downloads a private copy for Vengefly alone into
`~/.vengefly/python`. Nothing is installed system-wide.

**Nothing to set up in Steam.** The Modding API is part of the game's own
code, so mods load however you start the game — Steam's *Play* button, GOG
Galaxy, your Wineskin wrapper, or `/launch`.

### Updating

```sh
vengefly update
```

That updates Vengefly itself, then the Modding API, then your mods. Vengefly
also tells you when a new version is out each time you open it. (Installed
with Homebrew? `brew upgrade vengefly`.)

## Commands

Type `/` at the prompt for a menu of everything. Every command also works
one-shot from your shell: `vengefly updates`, `vengefly ls --json`.

### Mods

| Command | What it does |
|---|---|
| `/search` | Browse ModLinks by category. `/search <words>` searches names, authors and descriptions; `/search #boss` filters by tag. Space marks, enter installs with dependencies. |
| `/toggle` | A checklist of installed mods: space switches, enter saves. `/toggle <mod>` flips one. |
| `/add` | Pick from your Downloads folder. `/add all` installs everything there; `/add <name>` searches Downloads and ModLinks; `/add <path>` installs a zip, DLL or folder you drag in; `/add <url>` downloads one. |
| `/remove <mod>` | Uninstall, warning first if something needs it. |
| `/info <mod>` | Version (and where it was read from), authors, files, the dependency tree, and what depends on it. |
| `/updates` | Update Vengefly, the Modding API and your mods. `--refresh` re-downloads ModLinks first. |
| `/pin <mod>` | Keep a mod at its current version; `/updates` skips it. Again to unpin. |
| `/missing` | Every dependency an enabled mod lacks — switches on the ones that are installed but off, installs the ones in ModLinks. |

### Mods from Nexus

Download the mod in your browser, with the normal **Manual download** button.
That's all: if Vengefly is open it installs the mod as soon as the download
finishes, and if it isn't, it does so the next time you open it. A free Nexus
account is enough and no API key is needed.

```
vengefly>   New from Nexus: Some Mod-28-1-2-0-1758980847.zip
  ✓ Installed Some Mod 1.2.0
```

- **Only real Nexus downloads install without a question.** Browsers record
  where a file came from, and that record is what's checked, not the file's
  name. Other mods that land in Downloads are asked about first, because a mod
  is code that runs on your computer. Firefox on Linux, and Safari when it
  unzips downloads for you, leave no record, so those are asked about too.
- **Only Hollow Knight mods.** The DLLs inside say which game they were built
  for. Silksong mods are left for
  [Beastfly](https://github.com/faarisaahmed/Beastfly).
- **A newer version replaces the old one**, even if the file was renamed, and
  a mod you had switched off stays off. An older version asks first.
- `.zip`, `.7z`, `.rar`, `.dll` and unzipped folders all work. `.7z` and `.rar`
  are opened with what your system has: macOS and recent Windows can do it
  alone, otherwise install 7-Zip.
- Files already in Downloads before this feature first runs are left alone;
  `/add` lists them. Your downloads are never moved or deleted.

`/settings` has both switches: *Pick up new downloads* and *Install Nexus
downloads unasked*.

Many mods are in ModLinks too, where `/search` installs them with their
dependencies and `/updates` keeps them current. Skins and other files with no
DLL aren't installed; Vengefly says so and leaves them in Downloads.

### Profiles

| Command | What it does |
|---|---|
| `/profiles` | Switch with enter; `n` new, `r` rename, `s` save, `c` share, `d` delete. |
| `/profiles <name>` | Switch straight to one. |
| `/profiles share [name]` | Print a share code for a profile. |
| `/profiles import <code>` | Recreate someone's profile, installing what you're missing from ModLinks. |

A profile records which mods are switched on. Every profile shares one set of
installed mods, so settings and skins stay in one place. A mod installed while
a profile is active belongs to that profile only; dependencies stay on
everywhere.

### Game

| Command | What it does |
|---|---|
| `/api` | Modding API status and the latest version for your game. |
| `/api install` | Install or update it: SHA-256 verified, and refused if it was built for a different game version. |
| `/api off` · `/api on` | Swap the vanilla game in and out. Mods stay installed. |
| `/api uninstall` | Back to vanilla for good. |
| `/launch` | Back up saves, check dependencies, start the game. |
| `/doctor` | Check everything between the game and loaded mods, and fix what it can. |
| `/logs` | Which mods loaded or failed last run. `/logs 100`, `/logs --errors`, `/logs old`, `/logs player`. |
| `/backup` | Snapshot save slots. `/backup all`, `/backup list`, `/backup restore`. |
| `/setup` | Find the game, install the API, adopt existing mods. |

### Other

`/settings` (everything toggleable, paths, ModLinks URL, a GitHub mirror,
Nexus key) · `/open mods|game|managed|saves|logs|backups|downloads|vengefly` ·
`/path` · `/ls` · `/help <command>` · `/clear` · `/exit`.

## How it works

The Modding API is a rebuilt `Assembly-CSharp.dll` — the game's main code —
that loads every DLL directly inside a folder under `Managed/Mods/`, and skips
`Mods/Disabled/`. So:

- **A mod is a folder.** Installing writes `Mods/<Name>/`; switching it off
  moves the folder into `Mods/Disabled/`. These are the same layout and names
  Lumafly and Scarab use, so all three can manage one install.
- **The API swap keeps the original.** Installing copies the vanilla file to
  `Assembly-CSharp.dll.v`; `/api off` parks the API as `.m` and puts vanilla
  back. Every step is undone if a later one fails.
- **The right ModLinks for your game.** Hollow Knight 1.5.78 and the newer
  1.5.12620 builds need different mods and APIs. Vengefly reads the game
  version from `Assembly-CSharp.dll` itself and uses the matching ModLinks
  revision (the same map Lumafly publishes). If a new game update has no API
  in ModLinks yet, it falls back to the API's own GitHub releases, still
  SHA-256 verified.
- **Versions you can trust.** ModLinks rarely matches the version a DLL
  reports, so Vengefly records what it installs. For mods it didn't install,
  it reads Lumafly's records, then the versions the last ModLog printed, then
  the DLL — and only calls something outdated when ModLinks is strictly newer.
- **Dependencies two ways.** From ModLinks' lists, and from each DLL's own
  assembly references, so a hand-installed mod that needs HKMP is caught too.
- **Safe by construction.** Archives are unpacked with path checks; a
  reinstall moves the old copy aside and restores it on failure, carrying
  over files the mod keeps beside itself (skins, configs); nothing is ever
  deleted outside the `Mods` folder.

## Where things are

| | |
|---|---|
| Vengefly's settings, profiles, cache, backups | `~/.vengefly` (set `VENGEFLY_HOME` to move it) |
| Mods | `<game>/hollow_knight_Data/Managed/Mods` · macOS: inside the `.app`, `Contents/Resources/Data/Managed/Mods` |
| Saves and ModLog.txt | Windows `%USERPROFILE%\AppData\LocalLow\Team Cherry\Hollow Knight` · macOS `~/Library/Application Support/unity.Team Cherry.Hollow Knight` · Linux `~/.config/unity3d/Team Cherry/Hollow Knight` · under Wine, inside the prefix |

`/path` shows the actual ones for your install.

## Install, step by step

The quick start is all most people need. This is the long way round, with a
Python you already have (3.8 or newer).

### macOS and Linux

```sh
mkdir -p ~/vengefly/app && cd ~/vengefly/app
curl -fsSL https://github.com/faarisaahmed/Vengefly/releases/latest/download/vengefly.tar.gz | tar xz --strip-components=1
./install.sh
```

`install.sh` puts a `vengefly` launcher in `~/.local/bin` and, if that folder
isn't on your `PATH`, adds one line to your shell profile
(`VENGEFLY_NO_MODIFY_PATH=1` skips that). Open a new window and run `vengefly`.

Or from a clone, where `git pull && ./install.sh` updates it:

```sh
git clone https://github.com/faarisaahmed/Vengefly.git ~/vengefly
cd ~/vengefly && ./install.sh
```

### Windows

```powershell
mkdir "$env:USERPROFILE\vengefly"; cd "$env:USERPROFILE\vengefly"
curl.exe -fsSLo vengefly.zip https://github.com/faarisaahmed/Vengefly/releases/latest/download/vengefly.zip
Expand-Archive -Force vengefly.zip -DestinationPath .
cd vengefly-*
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.ps1` writes `vengefly.cmd` to `%LOCALAPPDATA%\Programs\vengefly` and
adds that folder to your user PATH. Open a new terminal and run `vengefly`.

### If something goes wrong

- **Mods don't show up in game.** `/doctor`. It reads the last ModLog and
  says which mod failed and why.
- **Everything vanished after a game update.** The update restored the
  vanilla `Assembly-CSharp.dll`. `/api install` gets the API for the new
  version; your mods are untouched.
- **`vengefly: command not found`.** Open a new terminal window. If it's still
  missing, add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile.
- **Can't write to the game folder.** On Windows, a game in
  `Program Files` needs an administrator terminal. On macOS, give your
  terminal Full Disk Access or move the game out of `/Applications`.
- **GitHub is slow or blocked.** Set a mirror in `/settings` (for example
  `https://ghproxy.net/`). ModLinks also falls back to the jsDelivr CDN.
- **Anything else.** `VENGEFLY_DEBUG=1 vengefly <command>` prints the full
  error; please [open an issue](https://github.com/faarisaahmed/Vengefly/issues).

## Development

```sh
python3 tests/core.py        # API, ModLinks, installs, dependencies, logs, profiles
python3 tests/platforms.py   # discovery and launching, pretending to be each OS
sh tests/smoke.sh            # every command against a fake install
```

The fixture assemblies in `tests/fixtures` are compiled from
`tests/fixtures/src` (`mcs -target:library ...`); no game files are in this
repository. CI runs everything on Windows, macOS and Linux with Python 3.8
and 3.12, plus the one-line installers.

Releases: bump `VERSION` in `vengefly/ui.py`, add a `CHANGELOG.md` entry, and
push a `v<version>` tag.

## Credits

Vengefly stands on the Hollow Knight modding community's work: the
[Modding API](https://github.com/hk-modding/api),
[ModLinks](https://github.com/hk-modding/modlinks), and
[Lumafly](https://github.com/TheMulhima/Lumafly), whose conventions it follows.
Its sibling [Beastfly](https://github.com/faarisaahmed/Beastfly) does the same
job for Silksong.

A fan project, not affiliated with or endorsed by Team Cherry. Hollow Knight
is a trademark of Team Cherry.

MIT licensed.
