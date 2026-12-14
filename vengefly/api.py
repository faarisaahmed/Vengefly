"""The Hollow Knight Modding API: finding it, installing it, switching it off.

Hollow Knight has no plugin loader of its own. The Modding API is a rebuilt
Assembly-CSharp.dll - the game's main code - with hooks added, plus the
libraries those hooks use. Installing it replaces that one file, so the
original has to be kept somewhere or the game can never go back to vanilla.

Vengefly uses the same file names Lumafly and Scarab do, so all three can
manage the same install:

    Assembly-CSharp.dll     whichever version is live
    Assembly-CSharp.dll.v   the vanilla original, while the API is live
    Assembly-CSharp.dll.m   the API, parked while vanilla is live

Every step that moves those files is undone if a later one fails: a
half-swapped Managed folder is a game that won't start.
"""

import os
import shutil
import tempfile
import zipfile
from pathlib import Path

from . import netmeta
from . import platforms as plat
from .sources import modlinks

CURRENT = "Assembly-CSharp.dll"
VANILLA = "Assembly-CSharp.dll.v"
MODDED = "Assembly-CSharp.dll.m"
# Backups other tools and hand-installs leave behind. Accepted when found,
# never created.
OTHER_VANILLA = ("Assembly-CSharp.dll.vanilla", "Assembly-CSharp.dll.orig",
                 "Assembly-CSharp.dll.bak", "Assembly-CSharp.vanilla.dll",
                 "Assembly-CSharp.dll.original")
SKIP_FILES = {"README.md"}


class ApiError(Exception):
    pass


class State:
    """Everything worth knowing about the API in one Managed folder."""

    def __init__(self):
        self.managed = None
        self.game_version = None        # the game the live assembly belongs to
        self.api = None                 # live API version, None when vanilla
        self.parked = None              # API version parked in .m, if any
        self.parked_game = None
        self.vanilla = None             # Path to a usable vanilla backup
        self.vanilla_game = None
        self.stale_vanilla = None       # a backup from a different game version
        self.readable = False

    @property
    def installed(self):
        return self.api is not None

    @property
    def off(self):
        """Vanilla is live and the API is parked, ready to switch back on."""
        return self.api is None and self.parked is not None

    @property
    def status(self):
        if not self.readable:
            return "unreadable"
        if self.installed:
            return "on"
        if self.off:
            return "off"
        return "vanilla"

    def label(self):
        if self.status == "on":
            return "v%s" % self.api if self.api else "installed"
        if self.status == "off":
            return "off (v%s parked)" % self.parked if self.parked else "off"
        if self.status == "vanilla":
            return "not installed"
        return "unreadable"


def state(conf):
    """Read the Managed folder. Never writes."""
    result = State()
    managed = conf.managed
    result.managed = managed
    if managed is None or not plat.is_dir(managed):
        return result
    game, api = netmeta.game_info(managed / CURRENT)
    if game is None and api is None:
        return result
    result.readable = True
    result.game_version = game
    result.api = api

    parked_game, parked = netmeta.game_info(managed / MODDED) \
        if plat.is_file(managed / MODDED) else (None, None)
    if parked is not None:
        result.parked, result.parked_game = parked, parked_game

    for name in (VANILLA,) + OTHER_VANILLA:
        path = managed / name
        if not plat.is_file(path):
            continue
        backup_game, backup_api = netmeta.game_info(path)
        if backup_game is None or backup_api is not None:
            continue                        # unreadable, or not actually vanilla
        if game and not modlinks.same_version(backup_game, game):
            result.stale_vanilla = result.stale_vanilla or path
            continue
        result.vanilla, result.vanilla_game = path, backup_game
        break
    return result


def game_version(conf):
    """The installed game's version string, or None."""
    current = state(conf)
    return current.game_version or current.vanilla_game


# -------------------------------------------------------------- finding

def _tag_of(url):
    """('1.5.78.11833', 77) from a release URL like .../download/1.5.78.11833-77/..."""
    import re
    match = re.search(r"/download/([\d.]+)-(\d+)/", url or "")
    if not match:
        return None, None
    return match.group(1), int(match.group(2))


def available(conf, current=None, force=False):
    """The newest API for this game and build, as {version, url, sha256, game, source}.

    ApiLinks.xml first, since it is what the community has signed off on. If
    it is for a different game version - it lags each game update by a few
    days - the API's GitHub releases are checked for one that matches.
    """
    current = current or state(conf)
    build = conf.build
    game = current.game_version or current.vanilla_game
    candidates = []
    errors = []
    try:
        manifest = modlinks.api_manifest(conf, game, force)
        url, sha = modlinks.link_for(manifest, build)
        if url:
            tag_game, _ = _tag_of(url)
            candidates.append({"version": manifest["version"], "url": url, "sha256": sha,
                               "game": tag_game, "source": "ApiLinks.xml"})
    except modlinks.SourceError as error:
        errors.append(str(error))

    usable = [c for c in candidates
              if c["game"] is None or not game or modlinks.same_version(c["game"], game)]
    if not usable and game:
        release = modlinks.api_release(game, build)
        if release:
            url, sha = release["links"][build]
            usable.append({"version": release["version"], "url": url, "sha256": sha,
                           "game": release["tag"].rpartition("-")[0],
                           "source": "GitHub release " + release["tag"]})
    if usable:
        return max(usable, key=lambda c: c["version"])
    if errors and not candidates:
        raise ApiError(errors[0])
    return None


def needs_update(current, offer):
    if offer is None or not current.installed:
        return False
    return bool(current.api) and offer["version"] > current.api


# ----------------------------------------------------------- installing

def install(conf, offer, on_progress=None):
    """Download and install the API described by `offer`. Returns the new State.

    The download is verified against its SHA-256 and its Assembly-CSharp is
    checked to be for *this* game version before anything is touched.
    """
    managed = conf.managed
    if managed is None or not plat.is_file(managed / CURRENT):
        raise ApiError("Can't find Assembly-CSharp.dll - is the game path right?")
    if not plat.writable(managed):
        raise ApiError("Can't write to %s. %s" % (managed, _permission_hint()))
    if plat.game_is_running():
        raise ApiError("Close Hollow Knight first - its files are in use while it runs.")
    before = state(conf)

    with tempfile.TemporaryDirectory(prefix="vengefly-api-") as scratch:
        archive = modlinks.download(offer["url"], scratch, offer.get("sha256", ""),
                                    on_progress=on_progress, conf=conf)
        if not zipfile.is_zipfile(str(archive)):
            raise ApiError("The API download isn't a zip.")
        with zipfile.ZipFile(str(archive)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            if CURRENT not in names:
                raise ApiError("The API download has no Assembly-CSharp.dll.")
            api_game, api_version = netmeta.game_info_bytes(zf.read(CURRENT))
            game = before.game_version or before.vanilla_game
            if api_game and game and not modlinks.same_version(api_game, game):
                raise ApiError(
                    "This Modding API is for Hollow Knight %s, but the game is %s.\n"
                    "  Installing it would stop the game from starting." % (api_game, game))
            staging = Path(scratch) / "api"
            for name in names:
                if Path(name).name in SKIP_FILES:
                    continue
                target = _safe(staging, name)
                if target is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src, open(str(target), "wb") as dst:
                    shutil.copyfileobj(src, dst)

        undo = _Undo(managed)
        try:
            # Keep the original before it's overwritten: the only copy of
            # vanilla the game will ever have, short of reinstalling it.
            if before.api is None:
                if before.off:
                    undo.remove(MODDED)      # an older parked API: superseded
                undo.copy(CURRENT, VANILLA)
            for path in sorted(staging.rglob("*")):
                if path.is_file():
                    undo.place(path, path.relative_to(staging).as_posix())
        except BaseException:
            undo.rollback()
            raise
        undo.commit()

    mods = managed / "Mods"
    (mods / "Disabled").mkdir(parents=True, exist_ok=True)
    after = state(conf)
    if after.api is None:
        raise ApiError("The API files were copied, but Assembly-CSharp.dll still reads "
                       "as vanilla. Check /doctor.")
    return after


def switch(conf, enable):
    """Put the API back (enable=True) or swap vanilla in (enable=False)."""
    managed = conf.managed
    current = state(conf)
    if plat.game_is_running():
        raise ApiError("Close Hollow Knight first - its files are in use while it runs.")
    if not plat.writable(managed):
        raise ApiError("Can't write to %s. %s" % (managed, _permission_hint()))
    undo = _Undo(managed)
    try:
        if enable:
            if current.installed:
                return current
            if not current.off:
                raise ApiError("The Modding API isn't installed. /api install adds it.")
            if current.parked_game and current.game_version and \
                    not modlinks.same_version(current.parked_game, current.game_version):
                raise ApiError(
                    "The parked API is for Hollow Knight %s but the game is now %s -\n"
                    "  the game has updated. /api install gets the matching API."
                    % (current.parked_game, current.game_version))
            undo.move(CURRENT, VANILLA)
            undo.move(MODDED, CURRENT)
        else:
            if not current.installed:
                return current
            if current.vanilla is None:
                raise ApiError(_no_vanilla(current))
            undo.move(CURRENT, MODDED)
            undo.move(current.vanilla.name, CURRENT)
    except BaseException:
        undo.rollback()
        raise
    undo.commit()
    return state(conf)


def uninstall(conf):
    """Back to vanilla for good: vanilla goes live and the parked API is deleted.

    The API's helper libraries (MMHOOK, MonoMod) stay; vanilla never loads
    them. Mods are left where they are.
    """
    current = state(conf)
    if current.installed:
        current = switch(conf, False)
    if plat.is_file(conf.managed / MODDED):
        os.remove(str(conf.managed / MODDED))
    return state(conf)


def _no_vanilla(current):
    lines = ["There's no vanilla Assembly-CSharp.dll to switch to."]
    if current.stale_vanilla is not None:
        lines.append("  %s is from an older game version, so it can't be used."
                     % current.stale_vanilla.name)
    lines.append("  Steam: Properties → Installed Files → Verify integrity, then /api install.")
    lines.append("  GOG: Manage installation → Verify / Repair, then /api install.")
    return "\n".join(lines)


def _permission_hint():
    if plat.HOST == plat.WINDOWS:
        return "Run the terminal as administrator, or move the game out of Program Files."
    if plat.HOST == plat.MACOS:
        return "If it's in /Applications, give your Terminal Full Disk Access or move it."
    return "Check the folder's permissions."


def _safe(base, name):
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    return base / relative


class _Undo:
    """File moves inside Managed that can be reversed as a unit."""

    def __init__(self, managed):
        self.managed = Path(managed)
        self.holding = Path(tempfile.mkdtemp(prefix=".vengefly-undo-", dir=str(self.managed)))
        self.steps = []

    def _keep(self, name):
        """Stash the current file called `name`, if there is one."""
        path = self.managed / name
        if not path.exists():
            return None
        kept = self.holding / ("%d-%s" % (len(self.steps), Path(name).name))
        shutil.copy2(str(path), str(kept))
        return kept

    def copy(self, source, target):
        kept = self._keep(target)
        shutil.copy2(str(self.managed / source), str(self.managed / target))
        self.steps.append(("restore", target, kept))

    def move(self, source, target):
        kept = self._keep(target)
        os.replace(str(self.managed / source), str(self.managed / target))
        self.steps.append(("unmove", source, target, kept))

    def remove(self, name):
        kept = self._keep(name)
        if kept is not None:
            os.remove(str(self.managed / name))
            self.steps.append(("restore", name, kept))

    def place(self, path, name):
        target = self.managed / name
        target.parent.mkdir(parents=True, exist_ok=True)
        kept = self._keep(name)
        shutil.copy2(str(path), str(target))
        self.steps.append(("restore", name, kept))

    def rollback(self):
        for step in reversed(self.steps):
            try:
                if step[0] == "restore":
                    _, name, kept = step
                    target = self.managed / name
                    if kept is None:
                        if target.exists():
                            os.remove(str(target))
                    else:
                        shutil.copy2(str(kept), str(target))
                else:
                    _, source, target, kept = step
                    os.replace(str(self.managed / target), str(self.managed / source))
                    if kept is not None:
                        shutil.copy2(str(kept), str(self.managed / target))
            except OSError:
                continue
        self.commit()

    def commit(self):
        shutil.rmtree(str(self.holding), ignore_errors=True)
