#!/usr/bin/env python3
"""Check install discovery, save lookup and launching for every platform.

Vengefly has to find a Steam install on Windows, a GOG copy inside a
Wineskin wrapper on macOS, a Proton prefix on Linux, and several more - but
any one machine can only ever be one of those. So this builds fake installs
on disk, tells `platforms` it is running somewhere else, and checks what
comes back.

Run it directly: python3 tests/platforms.py
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
ASSEMBLY = ROOT / "tests/fixtures/vanilla/Assembly-CSharp.dll"

from vengefly import config as cfg              # noqa: E402
from vengefly import game as game_mod           # noqa: E402
from vengefly import platforms as plat          # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("ok    %s" % name) if condition else
          ("FAIL  %s%s" % (name, ("  - " + str(detail)) if detail else "")))


def equal(name, got, want):
    check(name, _same(got, want), "got %r, wanted %r" % (got, want))


def _same(got, want):
    """Equality that sees through symlinked temp dirs (/var -> /private/var)."""
    if isinstance(got, list) and isinstance(want, list):
        return len(got) == len(want) and all(_same(a, b) for a, b in zip(got, want))
    if isinstance(got, Path) and isinstance(want, Path):
        try:
            return got.resolve() == want.resolve()
        except OSError:
            return got == want
    return got == want


# ------------------------------------------------------------- fixtures

def touch(path, data=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def managed(path):
    path.mkdir(parents=True, exist_ok=True)
    shutil.copy(str(ASSEMBLY), str(path / "Assembly-CSharp.dll"))


def windows_install(folder, exe="hollow_knight.exe"):
    """A Windows build: the exe, plus <exe>_Data/Managed beside it."""
    touch(folder / exe)
    managed(folder / (exe[:-4] + "_Data") / "Managed")
    return folder


def macos_install(folder, app="hollow_knight.app"):
    """A macOS build: Managed lives inside the bundle."""
    (folder / app / "Contents/MacOS").mkdir(parents=True, exist_ok=True)
    managed(folder / app / "Contents/Resources/Data/Managed")
    return folder


def linux_install(folder, binary="hollow_knight.x86_64"):
    touch(folder / binary)
    managed(folder / (binary.rsplit(".", 1)[0] + "_Data") / "Managed")
    return folder


def steam_library(root, extra=()):
    apps = root / "steamapps"
    (apps / "common").mkdir(parents=True, exist_ok=True)
    entries = "\n".join('    "%d" {  "path"  "%s"  }'
                        % (index, str(path).replace("\\", "\\\\"))
                        for index, path in enumerate(extra))
    (apps / "libraryfolders.vdf").write_text('"libraryfolders"\n{\n%s\n}\n' % entries)
    return apps


class Pretend:
    """Run a block as if this were another OS, with a throwaway home folder."""

    def __init__(self, host, home, **patches):
        patches.setdefault("spotlight", lambda query, limit=20: [])
        patches.setdefault("manager_dirs", lambda: [home / ".config/HKModInstaller"])
        self.patches = dict(patches, HOST=host, HOME=home)
        self.saved = {}

    def __enter__(self):
        for key, value in self.patches.items():
            self.saved[key] = getattr(plat, key)
            setattr(plat, key, value)
        return self

    def __exit__(self, *_):
        for key, value in self.saved.items():
            setattr(plat, key, value)
        return False


class FakeConf:
    def __init__(self, game, wrapper=None, **values):
        self.game = Path(game)
        self.wrapper = Path(wrapper) if wrapper else None
        self.configured = True
        self.values = {"launch_via_wrapper": True, "launch_via_steam": False}
        self.values.update(values)

    def __getitem__(self, key):
        return self.values.get(key)


# ------------------------------------------------------------ detection

def test_build_detection(tmp):
    windows = windows_install(tmp / "builds/win/Hollow Knight")
    gog = windows_install(tmp / "builds/gog/Hollow Knight", exe="Hollow Knight.exe")
    mac = macos_install(tmp / "builds/mac/Hollow Knight")
    linux = linux_install(tmp / "builds/linux/Hollow Knight")

    equal("steam windows build detected", plat.build_of(windows), plat.WINDOWS)
    equal("gog windows build detected", plat.build_of(gog), plat.WINDOWS)
    equal("gog managed folder", plat.managed_dir(gog),
          gog / "Hollow Knight_Data/Managed")
    equal("macos build detected", plat.build_of(mac), plat.MACOS)
    equal("macos managed folder inside the bundle", plat.managed_dir(mac),
          mac / "hollow_knight.app/Contents/Resources/Data/Managed")
    equal("linux build detected", plat.build_of(linux), plat.LINUX)
    equal("empty folder is not an install", plat.build_of(tmp / "builds"), None)

    # A Wineskin wrapper is also "Hollow Knight.app" but is not the game.
    wrapper = tmp / "wrap/Hollow Knight.app"
    (wrapper / "Contents/Wineskin.app").mkdir(parents=True)
    equal("wineskin wrapper is not a native app", plat.build_of(wrapper.parent), None)


def test_windows_host(tmp):
    """Steam on C:, a second library on D:, Xbox, and GOG - all at once."""
    drive_c, drive_d = tmp / "C", tmp / "D"
    steam = steam_library(drive_c / "Program Files (x86)/Steam", extra=[drive_d / "SteamLib"])
    steam_library(drive_d / "SteamLib")
    windows_install(steam / "common/Hollow Knight")
    windows_install(drive_d / "SteamLib/steamapps/common/Hollow Knight")
    windows_install(drive_c / "GOG Games/Hollow Knight", exe="Hollow Knight.exe")
    windows_install(drive_c / "XboxGames/Hollow Knight/Content", exe="Hollow Knight.exe")

    home = tmp / "winhome"
    (home / "AppData/LocalLow" / plat.SAVE_FOLDER).mkdir(parents=True)

    with Pretend(plat.WINDOWS, home,
                 _steam_roots=lambda: [drive_c / "Program Files (x86)/Steam"],
                 _drives=lambda: [drive_c, drive_d],
                 _registry_value=lambda *a, **k: None):
        os.environ["USERPROFILE"] = str(home)
        installs = cfg.find_installs()
        found = {str(i["game"]) for i in installs}
        kinds = {str(i["game"]): i["kind"] for i in installs}
        for label, path in (
                ("steam install", steam / "common/Hollow Knight"),
                ("second steam library", drive_d / "SteamLib/steamapps/common/Hollow Knight"),
                ("gog install", drive_c / "GOG Games/Hollow Knight"),
                ("xbox Content/ install", drive_c / "XboxGames/Hollow Knight/Content")):
            check("windows: %s found" % label, str(path.resolve()) in found, found)
        equal("windows: steam copy labelled steam",
              kinds.get(str((steam / "common/Hollow Knight").resolve())), "steam")
        equal("windows: xbox copy labelled xbox",
              kinds.get(str((drive_c / "XboxGames/Hollow Knight/Content").resolve())), "xbox")
        saves = plat.save_candidates(steam / "common/Hollow Knight")
        equal("windows: saves in AppData/LocalLow", saves[:1],
              [home / "AppData/LocalLow" / plat.SAVE_FOLDER])
        os.environ.pop("USERPROFILE", None)


def test_macos_wineskin(tmp):
    """The Wineskin case: a GOG Windows build inside 'Hollow Knight.app'."""
    home = tmp / "machome"
    wrapper = home / "Documents/Hollow Knight.app"
    (wrapper / "Contents/Wineskin.app").mkdir(parents=True)
    drive_c = wrapper / "Contents/SharedSupport/prefix/drive_c"
    game = windows_install(drive_c / "GOG Games/Hollow Knight", exe="Hollow Knight.exe")
    saves = drive_c / "users/Wineskin/AppData/LocalLow" / plat.SAVE_FOLDER
    touch(saves / "user1.dat", b"x")

    with Pretend(plat.MACOS, home, _steam_roots=lambda: []):
        installs = cfg.find_installs()
        equal("wineskin: one install found", len(installs), 1)
        equal("wineskin: wrapper recorded", installs[0]["wrapper"].name, "Hollow Knight.app")
        equal("wineskin: labelled wineskin", installs[0]["kind"], "wineskin")
        equal("wineskin: windows build", installs[0]["build"], plat.WINDOWS)
        equal("wineskin: saves inside the prefix", plat.save_candidates(game)[:1], [saves])
        equal("wineskin: wrapper found from the game", cfg.wrapper_for(game), wrapper)
        located = cfg.locate_game(wrapper)
        equal("wineskin: dragging the wrapper finds the game",
              located and located["game"], game)


def test_macos_native(tmp):
    """A Mac Steam install, saves in Application Support."""
    home = tmp / "machome2"
    steam = steam_library(home / "Library/Application Support/Steam")
    game = macos_install(steam / "common/Hollow Knight")
    support = home / "Library/Application Support/unity.Team Cherry.Hollow Knight"
    touch(support / "user2.dat", b"x")

    with Pretend(plat.MACOS, home,
                 _steam_roots=lambda: [home / "Library/Application Support/Steam"]):
        installs = cfg.find_installs()
        equal("macos native: install found", len(installs), 1)
        equal("macos native: macos build", installs[0]["build"], plat.MACOS)
        equal("macos native: saves in Application Support",
              plat.save_candidates(game)[:1], [support])
        located = cfg.locate_game(game / "hollow_knight.app/Contents/Resources/Data/Managed")
        equal("macos native: dragging Managed finds the game", located and located["game"],
              game)


def test_lumafly_settings(tmp):
    """An install only Lumafly knows about, found through its settings file."""
    home = tmp / "lumahome"
    game = windows_install(tmp / "odd/place/Hollow Knight")
    settings = home / ".config/HKModInstaller/HKInstallerSettings.json"
    touch(settings, json.dumps({"ManagedFolder": str(
        game / "hollow_knight_Data/Managed")}).encode())
    with Pretend(plat.LINUX, home, _steam_roots=lambda: []):
        installs = cfg.find_installs()
    equal("lumafly: install from its settings", [i["game"] for i in installs], [game])
    equal("lumafly: labelled", installs[0]["kind"] if installs else None, "lumafly")


def test_linux_native(tmp):
    home = tmp / "linhome"
    steam = steam_library(home / ".local/share/Steam")
    game = linux_install(steam / "common/Hollow Knight")
    (home / ".config/unity3d" / plat.SAVE_FOLDER).mkdir(parents=True)

    with Pretend(plat.LINUX, home, _steam_roots=lambda: [home / ".local/share/Steam"]):
        installs = cfg.find_installs()
        equal("linux native: install found", len(installs), 1)
        equal("linux native: linux build", installs[0]["build"], plat.LINUX)
        equal("linux native: saves in ~/.config/unity3d", plat.save_candidates(game)[:1],
              [home / ".config/unity3d" / plat.SAVE_FOLDER])


def test_linux_proton(tmp):
    """A Windows build on Linux: game in common/, saves in compatdata/."""
    home = tmp / "protonhome"
    steam = steam_library(home / ".local/share/Steam")
    game = windows_install(steam / "common/Hollow Knight")
    prefix = steam / "compatdata" / plat.STEAM_APP_ID / "pfx/drive_c"
    (prefix / "users/steamuser/AppData/LocalLow" / plat.SAVE_FOLDER).mkdir(parents=True)

    with Pretend(plat.LINUX, home, _steam_roots=lambda: [home / ".local/share/Steam"]):
        installs = cfg.find_installs()
        equal("proton: install found", len(installs), 1)
        equal("proton: windows build", installs[0]["build"], plat.WINDOWS)
        equal("proton: saves in the compatdata prefix", plat.save_candidates(game)[:1],
              [prefix / "users/steamuser/AppData/LocalLow" / plat.SAVE_FOLDER])


def test_linux_wine_prefix(tmp):
    home = tmp / "winehome"
    drive_c = home / ".wine/drive_c"
    game = windows_install(drive_c / "GOG Games/Hollow Knight", exe="Hollow Knight.exe")
    (drive_c / "users/player/AppData/LocalLow" / plat.SAVE_FOLDER).mkdir(parents=True)

    with Pretend(plat.LINUX, home, _steam_roots=lambda: []):
        installs = cfg.find_installs()
        equal("wine: install found", len(installs), 1)
        equal("wine: no wrapper", installs[0]["wrapper"], None)
        equal("wine: saves inside the prefix", plat.save_candidates(game)[:1],
              [drive_c / "users/player/AppData/LocalLow" / plat.SAVE_FOLDER])


def test_ranking(tmp):
    """A native, modded install beats a vanilla one and a wrapped one."""
    home = tmp / "rankhome"
    steam = steam_library(home / ".local/share/Steam")
    vanilla = linux_install(steam / "common/Hollow Knight")
    modded = linux_install(home / "Games/Hollow Knight")
    (modded / "hollow_knight_Data/Managed/Mods").mkdir()
    windows_install(home / ".wine/drive_c/GOG Games/Hollow Knight", exe="Hollow Knight.exe")
    with Pretend(plat.LINUX, home, _steam_roots=lambda: [home / ".local/share/Steam"]):
        installs = cfg.find_installs()
    equal("rank: three installs", len(installs), 3)
    equal("rank: modded native first", installs[0]["game"], modded)
    equal("rank: vanilla native second", installs[1]["game"], vanilla)


# -------------------------------------------------------------- launching

def spy():
    calls = []

    def record(command, cwd=None, env=None):
        calls.append({"command": [str(c) for c in command],
                      "cwd": str(cwd) if cwd else None, "env": env})
    return calls, record


def test_launch(tmp):
    home = tmp / "launchhome"

    game = windows_install(home / "Games/Hollow Knight")
    calls, record = spy()
    with Pretend(plat.WINDOWS, home, spawn=record):
        how = game_mod.launch(FakeConf(game))
    equal("launch windows: runs the exe", calls[0]["command"][0],
          str(game / "hollow_knight.exe"))
    equal("launch windows: described", how, "hollow_knight.exe")

    mac = macos_install(home / "Mac/Hollow Knight")
    calls, record = spy()
    with Pretend(plat.MACOS, home, spawn=record, opener=lambda: ["open"]):
        game_mod.launch(FakeConf(mac))
    equal("launch macos: opens the app", calls[0]["command"],
          ["open", str(mac / "hollow_knight.app")])

    wrapper = home / "Wrap/Hollow Knight.app"
    (wrapper / "Contents/Wineskin.app").mkdir(parents=True)
    wrapped = windows_install(wrapper / "Contents/SharedSupport/prefix/drive_c/GOG Games/"
                                        "Hollow Knight", exe="Hollow Knight.exe")
    calls, record = spy()
    with Pretend(plat.MACOS, home, spawn=record, opener=lambda: ["open"]):
        how = game_mod.launch(FakeConf(wrapped, wrapper))
    equal("launch wineskin: opens the wrapper", calls[0]["command"], ["open", str(wrapper)])
    equal("launch wineskin: described", how, "Hollow Knight.app")

    linux = linux_install(home / "Lin/Hollow Knight")
    calls, record = spy()
    with Pretend(plat.LINUX, home, spawn=record):
        game_mod.launch(FakeConf(linux))
    equal("launch linux: runs the binary", calls[0]["command"],
          [str(linux / "hollow_knight.x86_64")])

    prefix_game = windows_install(home / ".wine/drive_c/GOG Games/Hollow Knight",
                                  exe="Hollow Knight.exe")
    calls, record = spy()
    with Pretend(plat.LINUX, home, spawn=record, wine_command=lambda: "/usr/bin/wine"):
        game_mod.launch(FakeConf(prefix_game))
    equal("launch wine: wine runs the exe", calls[0]["command"][:1], ["/usr/bin/wine"])
    equal("launch wine: WINEPREFIX set", Path(calls[0]["env"]["WINEPREFIX"]),
          home / ".wine")

    steam_game = windows_install(home / ".steam/steam/steamapps/common/Hollow Knight")
    calls, record = spy()
    with Pretend(plat.LINUX, home, spawn=record,
                 steam_command=lambda app_id=plat.STEAM_APP_ID: ["steam", "-applaunch", app_id]):
        how = game_mod.launch(FakeConf(steam_game))
    equal("launch proton: handed to Steam", calls[0]["command"],
          ["steam", "-applaunch", plat.STEAM_APP_ID])


def test_vdf_parsing(tmp):
    root = tmp / "vdf/Steam"
    extra = tmp / "vdf/Other Drive/SteamLibrary"
    steam_library(root, extra=[extra])
    steam_library(extra)
    with Pretend(plat.LINUX, tmp / "vdfhome", _steam_roots=lambda: [root]):
        libraries = plat.steam_libraries()
    equal("vdf: both libraries", libraries, [root / "steamapps", extra / "steamapps"])


def main():
    tmp = Path(tempfile.mkdtemp(prefix="vengefly-platforms-"))
    try:
        for name, test in sorted(globals().items()):
            if name.startswith("test_") and callable(test):
                try:
                    test(tmp / name)
                except Exception as error:                # noqa: BLE001
                    import traceback
                    traceback.print_exc()
                    check(name + " raised", False, error)
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)
    print("------------------------------")
    print("%d passed, %d failed" % (len(PASSED), len(FAILED)))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
