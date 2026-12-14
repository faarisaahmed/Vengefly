"""Where Hollow Knight lives, and how to start it, on each machine it runs on.

Hollow Knight ships native builds for Windows, macOS and Linux, sold on
Steam, GOG and the Xbox app. The Windows build also gets run on macOS through
Wineskin, Porting Kit, Whisky and CrossOver, and on Linux through Proton,
Lutris, Heroic and Bottles.

Unlike a BepInEx game, nothing has to be injected at launch: the Modding API
*is* the game's Assembly-CSharp.dll, so mods load however the game is
started. What differs per platform is only where things are - the Managed
folder, the saves, the logs - and which command starts the game. All of that
lives here, so the rest of Vengefly can stay platform-blind.
"""

import os
import platform
import plistlib
import re
import shutil
import string
import subprocess
import sys
from pathlib import Path

HOME = Path.home()

WINDOWS = "windows"
MACOS = "macos"
LINUX = "linux"


def _host():
    if sys.platform.startswith("win") or os.name == "nt":
        return WINDOWS
    if sys.platform == "darwin":
        return MACOS
    return LINUX          # anything else is close enough to Linux to try


HOST = _host()
HOST_LABEL = {WINDOWS: "Windows", MACOS: "macOS", LINUX: "Linux"}[HOST]
BUILD_LABEL = {WINDOWS: "Windows", MACOS: "macOS", LINUX: "Linux"}

STEAM_APP_ID = "367520"
GOG_GAME_ID = "1308320804"

# The install folder, whichever store it came from.
GAME_DIR_NAMES = ("Hollow Knight", "Hollow Knight - Voidheart Edition",
                  "Hollow Knight Voidheart Edition", "HollowKnight", "hollow_knight")

# Steam names everything hollow_knight; GOG and the Xbox app use the title.
WINDOWS_EXES = ("hollow_knight.exe", "Hollow Knight.exe")
LINUX_BINARIES = ("hollow_knight.x86_64", "Hollow Knight.x86_64", "hollow_knight",
                  "Hollow Knight")
MACOS_APPS = ("hollow_knight.app", "Hollow Knight.app")
# Inside a macOS bundle, Unity keeps the managed code here.
MAC_DATA = ("Contents", "Resources", "Data")

ASSEMBLY = "Assembly-CSharp.dll"
SAVE_FOLDER = "Team Cherry/Hollow Knight"


# ------------------------------------------------------------ filesystem

def is_dir(path):
    """is_dir() that shrugs off the unreadable corners of /Applications."""
    try:
        return path.is_dir()
    except OSError:
        return False


def is_file(path):
    try:
        return path.is_file()
    except OSError:
        return False


def exists(path):
    try:
        return path.exists()
    except OSError:
        return False


def listdir(path):
    try:
        return list(path.iterdir())
    except OSError:
        return []


def children(path, limit=400):
    """Immediate subdirectories, capped so a huge folder can't stall a scan."""
    return [p for p in listdir(path)[:limit] if is_dir(p)]


# ------------------------------------------------------- build detection

def _native_mac_app(path):
    """True if `path` is the game's own macOS bundle, not a Wine wrapper.

    A Wineskin wrapper is also called 'Hollow Knight.app', so the name proves
    nothing: the game's bundle is the one with Unity's Managed folder inside.
    """
    return is_file(Path(path).joinpath(*MAC_DATA) / "Managed" / ASSEMBLY)


def executable(game_dir):
    """The thing you actually run in `game_dir`, as (path, build).

    `build` is the platform the *game* was compiled for, which is not always
    the platform you are on: a Mac running Porting Kit has a Windows build.
    Returns (None, None) when the folder holds no Hollow Knight.
    """
    if game_dir is None:
        return None, None
    game_dir = Path(game_dir)

    for name in WINDOWS_EXES:
        exe = game_dir / name
        if is_file(exe) and is_dir(game_dir / (exe.stem + "_Data")):
            return exe, WINDOWS

    for name in MACOS_APPS:
        app = game_dir / name
        if is_dir(app) and _native_mac_app(app):
            return app, MACOS

    for name in LINUX_BINARIES:
        binary = game_dir / name
        stem = name.rsplit(".", 1)[0] if name.endswith(".x86_64") else name
        if is_file(binary) and is_dir(game_dir / (stem + "_Data")):
            return binary, LINUX

    # A Windows exe with a data folder named differently from the exe - some
    # repacks rename one but not the other.
    for name in WINDOWS_EXES:
        if is_file(game_dir / name):
            for data in ("hollow_knight_Data", "Hollow Knight_Data"):
                if is_dir(game_dir / data):
                    return game_dir / name, WINDOWS
    return None, None


def build_of(game_dir):
    return executable(game_dir)[1]


def holds_game(game_dir):
    return executable(game_dir)[0] is not None


def managed_dir(game_dir):
    """The Managed folder: where Assembly-CSharp.dll and Mods/ live.

    Windows and Linux keep it in <exe>_Data/Managed beside the executable;
    macOS keeps it inside the .app bundle.
    """
    path, build = executable(game_dir)
    if path is None:
        return None
    if build == MACOS:
        return path.joinpath(*MAC_DATA) / "Managed"
    stem = path.name[:-len(".x86_64")] if path.name.endswith(".x86_64") else path.stem
    data = path.parent / (stem + "_Data")
    if not is_dir(data):
        for name in ("hollow_knight_Data", "Hollow Knight_Data"):
            if is_dir(path.parent / name):
                data = path.parent / name
                break
    return data / "Managed"


def app_info(app):
    """Info.plist of a macOS bundle as a dict, or {} if it can't be read."""
    try:
        with open(str(Path(app) / "Contents/Info.plist"), "rb") as handle:
            data = plistlib.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def runs_natively(build):
    """True if this machine can start that build without a compatibility layer."""
    return build == HOST


def prefix_of(path):
    """The drive_c a path sits inside, or None if it isn't in a Wine prefix."""
    if path is None:
        return None
    for parent in [Path(path)] + list(Path(path).parents):
        if parent.name == "drive_c":
            return parent
    return None


_apple_silicon = None


def apple_silicon():
    """True on an M-series Mac, even when this Python runs under Rosetta."""
    global _apple_silicon
    if _apple_silicon is not None:
        return _apple_silicon
    result = False
    if HOST == MACOS:
        if platform.machine() == "arm64":
            result = True
        else:
            try:
                out = subprocess.run(["sysctl", "-n", "hw.optional.arm64"],
                                     capture_output=True, text=True, timeout=5)
                result = out.stdout.strip() == "1"
            except (OSError, subprocess.SubprocessError):
                result = False
    _apple_silicon = result
    return result


# ------------------------------------------------------------ Steam

_VDF_PATH = re.compile(r'"path"\s*"([^"]+)"')


def _steam_roots():
    if HOST == WINDOWS:
        roots = [_program_files("Steam"), _program_files("Steam", x86=False),
                 Path("C:/Steam")]
        registry = _registry_value(r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath")
        if registry:
            roots.insert(0, Path(registry))
    elif HOST == MACOS:
        roots = [HOME / "Library/Application Support/Steam"]
    else:
        roots = [
            HOME / ".steam/steam",
            HOME / ".steam/root",
            HOME / ".local/share/Steam",
            # Flatpak keeps its own copy of everything under ~/.var.
            HOME / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
            HOME / ".var/app/com.valvesoftware.Steam/data/Steam",
            HOME / "snap/steam/common/.local/share/Steam",
        ]
    return [r for r in roots if r is not None and is_dir(r)]


def steam_libraries():
    """Every steamapps folder Steam knows about, including extra drives.

    Steam records additional libraries in libraryfolders.vdf. Parsing it is the
    difference between finding a game on D: and telling the user we looked.
    """
    found, seen = [], set()

    def add(apps):
        try:
            resolved = apps.resolve()
        except OSError:
            return
        if resolved in seen or not is_dir(resolved):
            return
        seen.add(resolved)
        found.append(resolved)

    for root in _steam_roots():
        apps = root / "steamapps"
        add(apps)
        manifest = apps / "libraryfolders.vdf"
        try:
            text = manifest.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in _VDF_PATH.findall(text):
            # VDF escapes backslashes, so "D:\\Games" comes through doubled.
            add(Path(raw.replace("\\\\", "\\")) / "steamapps")
    return found


def proton_prefixes():
    """drive_c folders Proton made for Hollow Knight."""
    out = []
    for library in steam_libraries():
        drive_c = library / "compatdata" / STEAM_APP_ID / "pfx" / "drive_c"
        if is_dir(drive_c):
            out.append(drive_c)
    return out


# ------------------------------------------------------- native installs

def _program_files(*parts, **kwargs):
    """A path under Program Files, honouring the env vars Windows sets."""
    if kwargs.get("x86", True):
        base = os.environ.get("ProgramFiles(x86)") or "C:/Program Files (x86)"
    else:
        base = os.environ.get("ProgramFiles") or "C:/Program Files"
    return Path(base).joinpath(*parts)


def _registry_value(key, value, hive="HKEY_LOCAL_MACHINE"):
    """A string from the Windows registry, or None anywhere else."""
    if HOST != WINDOWS:
        return None
    try:
        import winreg
        root = getattr(winreg, hive)
        with winreg.OpenKey(root, key) as handle:
            result, _ = winreg.QueryValueEx(handle, value)
        return result if isinstance(result, str) else None
    except (ImportError, OSError):
        return None


def _drives():
    """Drive roots that exist, so C:, D: and an external E: all get searched."""
    if HOST != WINDOWS:
        return []
    # A: and B: are the floppy letters; probing them can spin up a card
    # reader and, on an empty drive, pop a "no disk" dialog.
    return [Path("%s:/" % letter) for letter in string.ascii_uppercase[2:]
            if is_dir(Path("%s:/" % letter))]


# Store layouts inside a Windows filesystem - a real one, or a Wine drive_c.
WINDOWS_STORE_DIRS = (
    "GOG Games",
    "Program Files (x86)/Steam/steamapps/common",
    "Program Files/Steam/steamapps/common",
    "SteamLibrary/steamapps/common",
    "Steam/steamapps/common",
    "Games",
    "XboxGames",
    "Program Files (x86)/GOG Galaxy/Games",
    "Program Files/GOG Galaxy/Games",
    "GOG Galaxy/Games",
    "Program Files",
    "Program Files (x86)",
)


def windows_roots():
    """(folder, store) pairs to look for a Windows install under `folder`."""
    out = []
    gog = _registry_value(r"SOFTWARE\WOW6432Node\GOG.com\Games\%s" % GOG_GAME_ID,
                          "workingDir")
    if gog:
        out.append((Path(gog), "gog"))
    for drive in _drives():
        for store in WINDOWS_STORE_DIRS:
            candidate = drive / store
            if is_dir(candidate):
                out.append((candidate, store_name(store)))
    return out


def store_name(text):
    lowered = str(text).lower()
    for marker, store in (("steamapps", "steam"), ("steam", "steam"), ("gog", "gog"),
                          ("xbox", "xbox"), ("epic", "epic"),
                          ("porting kit", "porting-kit"), ("whisky", "whisky"),
                          ("crossover", "crossover"), ("heroic", "heroic"),
                          ("lutris", "lutris"), ("bottles", "bottles")):
        if marker in lowered:
            return store
    return "installed"


def native_roots():
    """(folder, store) pairs that hold native builds for this platform."""
    out = [(library / "common", "steam") for library in steam_libraries()]

    if HOST == MACOS:
        out += [(HOME / "Applications", "installed"),
                (Path("/Applications"), "installed"),
                (HOME / "Games", "installed"),
                (HOME / "Documents", "installed"),
                (HOME / "Library/Application Support/GOG.com", "gog")]
    elif HOST == LINUX:
        out += [(HOME / "GOG Games", "gog"),
                (HOME / "Games", "installed"),
                (HOME / "Games/Heroic", "gog"),
                (HOME / ".itch/apps", "itch")]
    elif HOST == WINDOWS:
        out += windows_roots()

    return [(root, store) for root, store in out if is_dir(root)]


# --------------------------------------------------------- Wine prefixes

def _glob_prefixes(root, tail="drive_c", depth=1):
    """drive_c folders `depth` levels under `root`."""
    out = []
    if not is_dir(root):
        return out
    frontier = [(root, 0)]
    while frontier:
        current, level = frontier.pop()
        candidate = current / tail
        if is_dir(candidate):
            out.append(candidate)
        if level < depth:
            for child in children(current, limit=60):
                frontier.append((child, level + 1))
    return out


def _app_roots():
    """Folders where a Wineskin/Porting Kit .app plausibly sits."""
    return [HOME / "Applications", Path("/Applications"), HOME / "Downloads",
            HOME / "Documents", HOME / "Games", HOME / "Desktop",
            HOME / "Library/Application Support/Porting Kit",
            HOME / "Applications/Wineskin", HOME / "Applications/Porting Kit"]


def _app_bundles(root):
    """.app bundles in `root`, and one folder down (~/Documents/Games/X.app)."""
    out = []
    for entry in listdir(root)[:400]:
        if entry.name.endswith(".app"):
            out.append(entry)
        elif is_dir(entry) and not entry.name.startswith("."):
            out += [child for child in listdir(entry)[:200] if child.name.endswith(".app")]
    return out


def app_prefixes(app):
    """drive_c locations for Wineskin, CrossOver and Whisky style wrappers."""
    return [app / "Contents/SharedSupport/prefix/drive_c",
            app / "Contents/drive_c",
            app / "drive_c"]


def wine_prefixes():
    """Every Wine prefix worth searching, as (drive_c, wrapper, kind).

    `wrapper` is the .app to open when launching, when there is one. `kind`
    names the tool so the install list can say where a copy came from.
    """
    out, seen = [], set()

    def add(drive_c, wrapper, kind):
        if not is_dir(drive_c):
            return
        try:
            resolved = drive_c.resolve()
        except OSError:
            return
        if resolved in seen:
            return
        seen.add(resolved)
        out.append((resolved, wrapper, kind))

    if HOST == MACOS:
        for root in _app_roots():
            for app in _app_bundles(root):
                if _native_mac_app(app):
                    continue
                kind = "wineskin" if is_dir(app / "Contents/Wineskin.app") else "porting-kit"
                for drive_c in app_prefixes(app):
                    add(drive_c, app, kind)
            for entry in listdir(root):
                if is_dir(entry / "drive_c"):
                    add(entry / "drive_c", None, "wine-prefix")
        for bottles in (HOME / "Library/Application Support/CrossOver/Bottles",
                        HOME / "Library/Containers/com.codeweavers.CrossOver"
                               "/Data/Library/Application Support/CrossOver/Bottles"):
            for bottle in children(bottles):
                add(bottle / "drive_c", None, "crossover")
        whisky = HOME / "Library/Containers/com.isaacmarovitz.Whisky/Bottles"
        for bottle in children(whisky):
            add(bottle / "drive_c", None, "whisky")

    elif HOST == LINUX:
        add(HOME / ".wine/drive_c", None, "wine-prefix")
        for root in (HOME / ".local/share/wineprefixes",
                     HOME / "Games",
                     HOME / ".local/share/lutris/runners/winesteam/prefix"):
            for drive_c in _glob_prefixes(root, depth=1):
                add(drive_c, None, "lutris" if "lutris" in str(root) else "wine-prefix")
        # Heroic and Bottles each bury the prefix a level or two down.
        for root in (HOME / "Games/Heroic/Prefixes",
                     HOME / ".var/app/com.heroicgameslauncher.hgl/config/heroic/Prefixes"):
            for drive_c in _glob_prefixes(root, tail="pfx/drive_c", depth=2):
                add(drive_c, None, "heroic")
        for root in (HOME / ".local/share/bottles/bottles",
                     HOME / ".var/app/com.usebottles.bottles/data/bottles/bottles"):
            for drive_c in _glob_prefixes(root, depth=1):
                add(drive_c, None, "bottles")
        for drive_c in proton_prefixes():
            add(drive_c, None, "proton")

    return out


# --------------------------------------------------------------- saves

def save_candidates(game_dir):
    """Places this install's saves could be, best guess first.

    A Windows build keeps them inside whichever prefix runs it, so the prefix
    around the game is checked before anything on the host. The Modding API
    writes ModLog.txt and every mod's settings to the same folder.
    """
    out = []

    drive_c = prefix_of(game_dir)
    prefixes = [drive_c] if drive_c else []
    # A Windows build in a Steam library is Proton's: the game sits in
    # steamapps/common but its saves land in steamapps/compatdata.
    if build_of(game_dir) == WINDOWS and HOST != WINDOWS:
        prefixes += proton_prefixes()
    for prefix in prefixes:
        out += _prefix_saves(prefix)

    if HOST == WINDOWS:
        profile = Path(os.environ.get("USERPROFILE") or HOME)
        out.append(profile / "AppData/LocalLow" / SAVE_FOLDER)
    elif HOST == MACOS:
        support = HOME / "Library/Application Support"
        # Unity has used three spellings over the years: nested company/product
        # folders, unity.<company>.<product>, and the app's bundle identifier.
        out.append(support / "unity.Team Cherry.Hollow Knight")
        out.append(support / SAVE_FOLDER)
        path, build = executable(game_dir)
        if build == MACOS:
            bundle_id = app_info(path).get("CFBundleIdentifier")
            if bundle_id:
                out.append(support / bundle_id)
    else:
        out.append(HOME / ".config/unity3d" / SAVE_FOLDER)
        out.append(HOME / ".var/app/com.valvesoftware.Steam/.config/unity3d" / SAVE_FOLDER)

    unique = []
    for path in out:
        if is_dir(path) and path not in unique:
            unique.append(path)
    # A folder that actually holds save slots beats an empty one the game (or
    # an old install) left behind - stable sort keeps the order otherwise.
    unique.sort(key=lambda path: 0 if has_saves(path) else 1)
    return unique


def has_saves(folder):
    """True if a save folder holds at least one userN.dat."""
    try:
        for _ in Path(folder).glob("user*.dat"):
            return True
    except OSError:
        return False
    return False


def _prefix_saves(drive_c):
    """AppData/LocalLow saves for every user inside a Wine prefix."""
    out = []
    users = drive_c / "users"
    if not is_dir(users):
        return out
    for user in sorted(listdir(users)):
        if user.name in ("Public", "public"):
            continue
        candidate = user / "AppData/LocalLow" / SAVE_FOLDER
        if is_dir(candidate):
            out.append(candidate)
    return out


def player_logs(game_dir):
    """Where Unity writes Player.log for this install, best guess first.

    ModLog.txt only exists once the Modding API runs. When it never does,
    Player.log is the only record of what happened.
    """
    out = []
    for folder in save_candidates(game_dir):
        out.append(folder / "Player.log")
    if HOST == MACOS:
        out.append(HOME / "Library/Logs/Team Cherry/Hollow Knight/Player.log")
        out.append(HOME / "Library/Logs/Unity/Player.log")
    elif HOST == LINUX:
        out.append(HOME / ".config/unity3d" / SAVE_FOLDER / "Player.log")
    return [path for path in out if is_file(path)]


# -------------------------------------------------------- other managers

def manager_dirs():
    """Lumafly and Scarab's settings folder (they share one: HKModInstaller).

    .NET's ApplicationData is %APPDATA% on Windows and ~/.config elsewhere.
    """
    if HOST == WINDOWS:
        appdata = Path(os.environ.get("APPDATA") or (HOME / "AppData/Roaming"))
        return [appdata / "HKModInstaller"]
    return [HOME / ".config/HKModInstaller",
            HOME / "Library/Application Support/HKModInstaller"]


# ------------------------------------------------------------ processes

def game_is_running():
    """True if a Hollow Knight process (or the wrapper running it) is already up.

    Matches the game's own executable name rather than any command line that
    mentions Hollow Knight, so an editor open on a mod folder doesn't count.
    """
    if HOST == WINDOWS:
        command = ["tasklist", "/fo", "csv", "/nh"]
    else:
        command = ["ps", "-A", "-o", "pid=,args="]
    try:
        output = subprocess.run(command, capture_output=True, text=True,
                                timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    own = str(os.getpid())
    for line in output.splitlines():
        lowered = line.lower()
        if "hollow" not in lowered or "knight" not in lowered:
            continue
        if "vengefly" in lowered or line.strip().startswith(own + " "):
            continue
        if "silksong" in lowered:
            continue
        if HOST == WINDOWS:
            if lowered.startswith(('"hollow_knight.exe"', '"hollow knight.exe"')):
                return True
            continue
        if re.search(r"hollow[_ ]knight(\.exe|\.x86_64|\.app/contents/macos/)", lowered):
            return True
        if re.search(r"/hollow[_ ]knight(\s|$)", lowered):
            return True
    return False


def spawn(command, cwd=None, env=None):
    """Start a detached process, letting it outlive this shell."""
    options = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if cwd is not None:
        options["cwd"] = str(cwd)
    if env is not None:
        options["env"] = env
    if HOST == WINDOWS:
        # Without this the game dies with the terminal it was started from.
        options["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        options["start_new_session"] = True
    subprocess.Popen([str(part) for part in command], **options)


def opener():
    """The command that hands a path to the desktop, or None if there isn't one."""
    if HOST == MACOS:
        return ["open"] if shutil.which("open") else None
    if HOST == WINDOWS:
        return ["cmd", "/c", "start", ""]
    for candidate in ("xdg-open", "gio"):
        if shutil.which(candidate):
            return [candidate, "open"] if candidate == "gio" else [candidate]
    return None


def steam_command(app_id=STEAM_APP_ID):
    """How to ask Steam to launch the game, or None if Steam isn't installed."""
    if shutil.which("steam"):
        return ["steam", "-applaunch", app_id]
    if HOST == MACOS:
        for steam_app in (Path("/Applications/Steam.app"), HOME / "Applications/Steam.app"):
            if is_dir(steam_app) and shutil.which("open"):
                return ["open", "steam://rungameid/%s" % app_id]
    if HOST == WINDOWS:
        for root in _steam_roots():
            exe = root / "steam.exe"
            if is_file(exe):
                return [str(exe), "-applaunch", app_id]
    launcher = opener()
    if launcher and HOST == LINUX:
        return launcher + ["steam://rungameid/%s" % app_id]
    return None


def wine_command():
    """The wine binary to run a Windows exe with, if one is on PATH."""
    for candidate in ("wine64", "wine"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def wine_env(prefix_root, base=None):
    """Environment for running the Windows build under Wine."""
    environment = dict(os.environ if base is None else base)
    environment["WINEPREFIX"] = str(prefix_root)
    return environment


# ------------------------------------------------------------- macOS only

def spotlight(query, limit=20):
    """Paths Spotlight knows for a query, or [] when it's off or not a Mac."""
    if HOST != MACOS or not shutil.which("mdfind"):
        return []
    try:
        out = subprocess.run(["mdfind", query], capture_output=True, text=True,
                             timeout=8).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [Path(line) for line in out.splitlines() if line.strip()][:limit]


def writable(path):
    """True if Vengefly can create and delete files in `path`."""
    try:
        return os.access(str(path), os.W_OK | os.X_OK)
    except OSError:
        return False


def make_executable(path):
    """chmod +x, ignoring platforms and filesystems where that means nothing."""
    try:
        mode = path.stat().st_mode
        path.chmod(mode | 0o111)
        return True
    except OSError:
        return False
