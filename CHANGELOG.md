# Changelog

## 0.1.0 — 2026-12-14

First release.

- **ModLinks**: browse by category, search by words or `#tag`, install with
  dependencies, SHA-256 verified. The ModLinks revision is chosen to match the
  installed game version (1.5.78, 1.5.12620, 1.4.3.2), with a jsDelivr mirror
  and offline cache. New and recently updated mods are marked.
- **Modding API**: `/api install` picks the build for your game version and
  platform (falling back to verified GitHub releases when ModLinks lags a game
  update), keeps the vanilla `Assembly-CSharp.dll`, and refuses a build for
  the wrong game version. `/api off` / `/api on` swap vanilla in and out.
  Lumafly/Scarab-compatible file names.
- **Mods**: install from ModLinks, Downloads, a dragged path or a URL; zips
  with wrapper folders or several mods are untangled; reinstalls keep user
  files beside the mod. Toggle via `Mods/Disabled`. Pinning.
- **Dependencies** from ModLinks and from each DLL's assembly references;
  `/missing` switches on or installs what's needed.
- **Doctor**: reads ModLog.txt (failed, crashed and duplicate mods, missing
  assemblies), spots DLLs nested too deep or loose in `Mods/`, mods both
  enabled and disabled, a missing vanilla backup, an API removed by a game
  update — and fixes what it can.
- **Profiles** with share codes; save backups before every launch with slot
  grouping that keeps `userN.modded.json` with its save.
- **Everywhere the game runs**: Windows, macOS and Linux; Steam (every
  library), GOG, Xbox; Wineskin, Porting Kit, CrossOver, Whisky, Wine, Proton,
  Lutris, Heroic, Bottles; Lumafly's settings as a discovery source.
- Pure Python standard library, including a .NET metadata reader.
