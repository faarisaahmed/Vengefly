"""Persistent settings and game-path discovery.

State lives in ~/.vengefly so it survives reinstalling or moving the game.
Nothing here writes into the game folder.

Everything that depends on which operating system, store or compatibility
layer is in play is delegated to `platforms`; this module only decides what
counts as an install and remembers what the user picked.
"""

import json
import os
import re
from pathlib import Path
from urllib.parse import unquote

from . import platforms as plat

HOME = Path.home()
STATE_DIR = Path(os.environ.get("VENGEFLY_HOME", HOME / ".vengefly"))
CONFIG_FILE = STATE_DIR / "config.json"
CACHE_DIR = STATE_DIR / "cache"
BACKUP_DIR = STATE_DIR / "backups"

DEFAULTS = {
    # INSTALLATION
    "auto_install_deps": True,
    "auto_enable_new": True,
    "confirm_remove": True,
    "watch_downloads": True,
    "trust_nexus": True,
    # UPDATES
    "check_updates": True,
    "auto_update": False,
    "update_api": True,
    # PROFILES
    "remember_profile": True,
    # GAME
    "launch_via_wrapper": True,
    "launch_via_steam": False,
    "confirm_launch": False,
    "backup_saves_on_launch": True,
    # DISPLAY
    "show_deps": True,
    "show_update_notifications": True,
    # PATHS
    "game_path": "",        # the folder holding the game's .exe, .app or binary
    "managed_path": "",     # override for <data>/Managed, rarely needed
    "downloads_path": str(HOME / "Downloads"),
    "wrapper_path": "",     # the Wine wrapper .app used to launch, if any
    # SOURCES
    "modlinks_url": "",     # blank: chosen to match the game version
    "github_mirror": "",    # e.g. https://ghproxy.net/ - prefixed to GitHub downloads
    # INTEGRATIONS
    "nexus_api_key": "",
    "nexus_game_slug": "hollowknight",
}

# Keys /settings never shows.
INTERNAL = set()


class Config:
    def __init__(self):
        self.values = dict(DEFAULTS)
        self.load()

    # ---------- persistence ----------

    def load(self):
        if CONFIG_FILE.exists():
            try:
                stored = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                stored = {}
            for key, value in stored.items():
                if key in DEFAULTS:
                    self.values[key] = value

    def save(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.values, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(CONFIG_FILE)

    def reset(self):
        keep = {"game_path", "managed_path", "wrapper_path", "nexus_api_key",
                "downloads_path"}
        for key, value in DEFAULTS.items():
            if key not in keep:
                self.values[key] = value
        self.save()

    # ---------- access ----------

    def __getitem__(self, key):
        return self.values.get(key, DEFAULTS.get(key))

    def __setitem__(self, key, value):
        self.values[key] = value
        self.save()

    def toggle(self, key):
        self[key] = not bool(self[key])
        return self[key]

    @property
    def configured(self):
        return bool(self["game_path"]) and Path(self["game_path"]).is_dir()

    # ---------- derived paths ----------

    @property
    def game(self):
        return Path(self["game_path"]) if self["game_path"] else None

    @property
    def build(self):
        return plat.build_of(self.game)

    @property
    def managed(self):
        if self["managed_path"]:
            return Path(self["managed_path"])
        return plat.managed_dir(self.game) if self.game else None

    @property
    def mods_dir(self):
        return self.managed / "Mods" if self.managed else None

    @property
    def disabled_dir(self):
        return self.mods_dir / "Disabled" if self.mods_dir else None

    @property
    def assembly(self):
        return self.managed / plat.ASSEMBLY if self.managed else None

    @property
    def downloads(self):
        return Path(self["downloads_path"]).expanduser()

    @property
    def wrapper(self):
        return Path(self["wrapper_path"]) if self["wrapper_path"] else None


# ---------- discovery ----------

_is_dir = plat.is_dir
_listdir = plat.listdir


def _rank(install):
    """Sort key: what the person in front of this machine most likely plays.

    A build that runs natively beats one behind a compatibility layer, a
    modded install beats a vanilla one (it's the one being looked after), and
    a wrapper we know how to launch beats a bare prefix.
    """
    build_rank = 0 if plat.runs_natively(install["build"]) else 1
    modded = install.get("modded")
    wrapper_rank = 0 if install["wrapper"] else 1
    return (build_rank, 0 if modded else 1, wrapper_rank, str(install["game"]))


def find_installs():
    """Locate Hollow Knight installs.

    Returns [{game, wrapper, kind, build, modded}] best-first, covering native
    builds from every store plus Windows builds inside any Wine prefix.
    """
    found = []
    seen = set()

    def add(game_dir, wrapper, kind):
        try:
            game_dir = Path(game_dir).resolve()
        except OSError:
            return
        if game_dir in seen:
            return
        _, build = plat.executable(game_dir)
        if build is None:
            return
        seen.add(game_dir)
        managed = plat.managed_dir(game_dir)
        modded = bool(managed and plat.is_dir(managed / "Mods"))
        found.append({"game": game_dir, "wrapper": wrapper, "kind": kind,
                      "build": build, "modded": modded})

    def scan(root, wrapper, kind):
        """Try `root` itself and the usual folder names underneath it."""
        add(root, wrapper, kind)
        for name in plat.GAME_DIR_NAMES:
            base = root / name
            if not _is_dir(base):
                continue
            add(base, wrapper, kind)
            # Xbox installs nest the real files one level further down, and
            # GOG's Linux installers use a game/ subfolder.
            for nested in ("Content", "game"):
                add(base / nested, wrapper, kind)

    for root, store in plat.native_roots():
        scan(root, None, store)

    for drive_c, wrapper, kind in plat.wine_prefixes():
        for store in plat.WINDOWS_STORE_DIRS:
            store_dir = drive_c / store
            if _is_dir(store_dir):
                scan(store_dir, wrapper, kind)

    # Where Lumafly or Scarab were last pointed - free, and exactly right for
    # anyone switching managers.
    for managed in other_manager_paths():
        game = game_from_managed(managed)
        if game is not None:
            add(game, wrapper_for(game), "lumafly")

    # Anything else Spotlight knows about: an external drive, a folder in
    # Documents, a copy dragged somewhere unusual.
    for app_name in plat.MACOS_APPS:
        for hit in plat.spotlight("kMDItemFSName == '%s'" % app_name):
            if hit.suffix == ".app":
                if plat._native_mac_app(hit):
                    add(hit.parent, None, plat.store_name(hit))
                else:
                    for drive_c in plat.app_prefixes(hit):
                        for store in plat.WINDOWS_STORE_DIRS:
                            if _is_dir(drive_c / store):
                                scan(drive_c / store, hit, "wineskin")
    for exe_name in plat.WINDOWS_EXES:
        for hit in plat.spotlight("kMDItemFSName == '%s'" % exe_name):
            add(hit.parent, wrapper_for(hit), plat.store_name(hit))

    found.sort(key=_rank)
    return found


def other_manager_paths():
    """Managed folders from Lumafly/Scarab's own settings file."""
    out = []
    for folder in plat.manager_dirs():
        settings = folder / "HKInstallerSettings.json"
        try:
            data = json.loads(settings.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        managed = data.get("ManagedFolder") if isinstance(data, dict) else None
        if managed:
            out.append(Path(managed))
    return out


def game_from_managed(managed):
    """The game folder for a Managed folder path, or None."""
    managed = Path(managed)
    parts = managed.parts
    # .../X.app/Contents/Resources/Data/Managed
    for index, part in enumerate(parts):
        if part.endswith(".app") and plat._native_mac_app(Path(*parts[:index + 1])):
            return Path(*parts[:index])
    # .../<exe>_Data/Managed
    if managed.name == "Managed" and managed.parent.name.endswith("_Data"):
        return managed.parent.parent
    return None


def clean_typed_path(typed):
    """A Path from whatever someone typed or dragged into the terminal.

    Dragging a file into macOS Terminal pastes it shell-escaped
    (Hollow\\ Knight.app); other terminals quote it or paste a file:// URL.
    All of those should just work.
    """
    text = (typed or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    if text.startswith("file://"):
        text = unquote(text[len("file://"):])
    if plat.HOST != plat.WINDOWS:
        text = re.sub(r"\\(.)", r"\1", text)
    return Path(text).expanduser()


def locate_game(path):
    """The install a typed path points at, as an install dict, or None.

    Accepts the game folder itself, the .app or .exe inside it, the Managed
    folder or Assembly-CSharp.dll, a Wineskin/Porting Kit wrapper, or a
    folder that holds the game folder (a steamapps/common, say).
    """
    path = Path(path)
    try:
        path = path.resolve()
    except OSError:
        pass

    def install(game_dir, wrapper=None, kind="manual"):
        return {"game": game_dir, "wrapper": wrapper, "kind": kind,
                "build": plat.build_of(game_dir), "modded": False}

    # The game's own bundle, or something inside it.
    for parent in [path] + list(path.parents):
        if parent.suffix == ".app" and plat._native_mac_app(parent):
            return install(parent.parent)

    # The Managed folder, Assembly-CSharp.dll, the _Data folder.
    for candidate in (path, path.parent):
        if candidate.name == "Managed":
            game = game_from_managed(candidate)
            if game is not None and plat.holds_game(game):
                return install(game, wrapper_for(game))
        if candidate.name.endswith("_Data") and plat.holds_game(candidate.parent):
            return install(candidate.parent, wrapper_for(candidate.parent))

    if plat.is_file(path) and plat.holds_game(path.parent):
        return install(path.parent, wrapper_for(path))
    if plat.holds_game(path):
        return install(path, wrapper_for(path))

    # A wrapper .app with a Wine prefix inside it.
    if path.name.endswith(".app"):
        for drive_c in plat.app_prefixes(path):
            for store in plat.WINDOWS_STORE_DIRS:
                for name in plat.GAME_DIR_NAMES:
                    for nested in ("", "Content"):
                        candidate = drive_c / store / name / nested if nested \
                            else drive_c / store / name
                        if plat.holds_game(candidate):
                            return install(candidate, path, "wineskin")

    # One or two levels above the game folder.
    for name in plat.GAME_DIR_NAMES:
        for nested in ("", "Content", "game"):
            for base in (path, path / "common", path / "steamapps/common"):
                candidate = base / name / nested if nested else base / name
                if plat.holds_game(candidate):
                    return install(candidate, wrapper_for(candidate))
    return None


def describe_install(install):
    """A short 'steam · windows build · modded' line for the install picker."""
    build = install.get("build")
    words = [install.get("kind") or "install"]
    if build and not plat.runs_natively(build):
        words.append("%s build" % plat.BUILD_LABEL.get(build, build))
    if install.get("modded"):
        words.append("modded")
    return " · ".join(words)


def wrapper_for(game_path):
    """Walk up from a game folder to the Wine wrapper .app that contains it."""
    if game_path is None:
        return None
    for parent in Path(game_path).parents:
        if parent.name.endswith(".app") and not plat._native_mac_app(parent):
            return parent
    return None
