"""/doctor: walk the whole chain from "game installed" to "mods loaded".

Modding fails quietly more often than loudly. A Steam update silently puts
the vanilla Assembly-CSharp.dll back; a zip unpacked one folder too deep
leaves a mod the API never sees; two copies of a library make both refuse
to load. Every link that can cause that is checked here, and each problem
Vengefly can fix carries the fix with it.
"""

import shutil

from . import api as api_mod
from . import deps as deps_mod
from . import game as game_mod
from . import mods as mods_mod
from . import platforms as plat
from . import saves as saves_mod

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"


class Check:
    def __init__(self, status, title, detail=(), fix=None, fix_label=""):
        self.status = status
        self.title = title
        self.detail = list(detail)
        # A callable taking no arguments that returns a short result message.
        self.fix = fix
        self.fix_label = fix_label


def run(conf, installed, catalog=None, offer=None):
    """Every check that applies to this install, in the order they matter."""
    checks = []
    if not conf.configured:
        checks.append(Check(FAIL, "No game configured", ["Run /setup to find Hollow Knight."]))
        return checks

    executable, build = plat.executable(conf.game)
    if executable is None:
        checks.append(Check(FAIL, "No Hollow Knight in the configured folder",
                            [str(conf.game), "Run /setup to point Vengefly at the game."]))
        return checks
    state = api_mod.state(conf)
    version = state.game_version or state.vanilla_game
    checks.append(Check(OK, "Game found", [
        "Hollow Knight %s · %s build · %s" % (
            version or "(version unknown)", plat.BUILD_LABEL[build],
            "runs natively" if plat.runs_natively(build) else "via a compatibility layer"),
        str(conf.game)]))

    checks += _api(conf, state, offer)
    if not state.readable:
        return checks
    checks += _writable(conf)
    checks += _last_run(conf, installed, state)
    checks += _layout(conf, installed)
    checks += _duplicates(conf, installed)
    checks.append(_dependencies(conf, installed, catalog))
    checks.append(_saves(conf))
    return checks


# ------------------------------------------------------------------- API

def _api(conf, state, offer):
    checks = []
    if not state.readable:
        checks.append(Check(FAIL, "Assembly-CSharp.dll can't be read",
                            [str(conf.assembly),
                             "Verify the game's files in Steam/GOG, then /api install."]))
        return checks
    if state.status == "vanilla":
        if plat.is_dir(conf.mods_dir) and any(plat.listdir(conf.mods_dir)):
            # Mods are here, so the API was installed once - and is now gone.
            # That is what a game update does: it puts the vanilla file back.
            detail = ["Mods are installed, but the game's own Assembly-CSharp.dll is",
                      "back - a game update or file verification replaces it."]
        else:
            detail = ["Nothing loads without it."]
        detail.append("/api install sets it up.")
        checks.append(Check(FAIL, "The Modding API isn't installed", detail))
        return checks
    if state.status == "off":
        checks.append(Check(WARN, "The Modding API is switched off",
                            ["Vanilla is running; your mods are kept but not loaded.",
                             "/api on brings them back."],
                            fix=lambda: _switch(conf, True), fix_label="switch it on"))
        return checks

    detail = ["v%s for Hollow Knight %s" % (state.api, state.game_version)]
    if offer and offer["version"] > (state.api or 0):
        checks.append(Check(WARN, "Modding API update available",
                            detail + ["v%s is out (%s). /api install updates it."
                                      % (offer["version"], offer["source"])]))
    else:
        checks.append(Check(OK, "Modding API installed", detail))

    if state.vanilla is None:
        lines = ["Without it, /api off and the API's own toggle can't go back to vanilla."]
        if state.stale_vanilla is not None:
            lines.insert(0, "%s is from an older game version." % state.stale_vanilla.name)
        lines.append("Verify the game files in Steam/GOG, then /api install - Vengefly")
        lines.append("keeps the fresh vanilla copy before installing the API over it.")
        checks.append(Check(WARN, "No vanilla backup", lines))
    else:
        checks.append(Check(OK, "Vanilla backup kept", [state.vanilla.name]))
    return checks


def _switch(conf, on):
    api_mod.switch(conf, on)
    return "Modding API switched %s." % ("on" if on else "off")


def _writable(conf):
    if plat.writable(conf.managed):
        return []
    return [Check(FAIL, "Can't write to the Managed folder",
                  [str(conf.managed), api_mod._permission_hint()])]


# -------------------------------------------------------------- last run

def _last_run(conf, installed, state):
    summary = game_mod.log_summary(conf)
    if summary is None:
        player = game_mod.player_log(conf)
        if player is not None and state.installed:
            return [Check(WARN, "No ModLog.txt yet",
                          ["The game has run, but the Modding API hasn't written a log.",
                           "Launch once more; if it still doesn't appear, /api install."])]
        return [Check(INFO, "No ModLog.txt yet", ["Launch the game once with /launch."])]

    checks = []
    when = _ago(summary["age"])
    player = game_mod.player_log(conf)
    try:
        stale = player is not None and player.stat().st_mtime - summary["path"].stat().st_mtime > 120
    except OSError:
        stale = False
    if stale and state.installed:
        checks.append(Check(WARN, "The last run didn't start the Modding API",
                            ["Player.log is newer than ModLog.txt, so the game ran vanilla.",
                             "Run /doctor again after the next launch to confirm."]))
    if summary["failed"]:
        detail = ["%s - %s" % (name, why) for name, why in summary["failed"][:8]]
        detail.append("/logs --errors shows the details.")
        checks.append(Check(FAIL, "%d mod%s failed to load %s" % (
            len(summary["failed"]), "" if len(summary["failed"]) == 1 else "s", when), detail))
    missing = [m for m in summary["missing"] if not m.lower().startswith(("system", "mscorlib"))]
    if missing:
        checks.append(Check(WARN, "The game looked for assemblies that aren't installed",
                            [", ".join(missing[:8]), "See /missing."]))
    if not summary["finished"]:
        checks.append(Check(WARN, "Mod loading didn't finish %s" % when,
                            ["The game probably crashed or was closed while loading.",
                             "/logs --errors shows the last errors."]))
    elif not summary["failed"]:
        loaded = len(summary["loaded"])
        checks.append(Check(OK, "Last run loaded cleanly", [
            "%d mod%s %s · API %s" % (loaded, "" if loaded == 1 else "s", when,
                                      summary["api"] or "?")]))
    return checks


# ---------------------------------------------------------------- layout

def _layout(conf, installed):
    checks = []
    nested = [m for m in installed if not m.assemblies and m.nested]
    if nested:
        def fix(targets=nested):
            moved = sum(mods_mod.flatten(m) for m in targets)
            return "Moved %d file%s up a level." % (moved, "" if moved == 1 else "s")
        checks.append(Check(FAIL, "%d mod%s won't load: DLLs are one folder too deep" % (
            len(nested), "" if len(nested) == 1 else "s"),
            ["%s → %s" % (m.id, m.nested[0]) for m in nested[:6]] +
            ["The API only loads DLLs directly inside each mod's folder."],
            fix=fix, fix_label="move them up"))
    empty = [m for m in installed if not m.assemblies and not m.nested]
    if empty:
        checks.append(Check(WARN, "%d folder%s in Mods with no DLL" % (
            len(empty), "" if len(empty) == 1 else "s"),
            [m.id for m in empty[:8]] + ["Leftovers from an uninstall, or not a mod at all."]))
    loose = mods_mod.loose_files(conf)
    if loose:
        def fix(files=loose):
            for path in files:
                target = conf.mods_dir / path.stem
                target.mkdir(exist_ok=True)
                shutil.move(str(path), str(target / path.name))
            return "Moved %d DLL%s into their own folders." % (len(files),
                                                                "" if len(files) == 1 else "s")
        checks.append(Check(FAIL, "%d DLL%s loose in Mods/" % (len(loose),
                                                               "" if len(loose) == 1 else "s"),
                            [p.name for p in loose[:6]] +
                            ["The API ignores DLLs that aren't in a folder of their own."],
                            fix=fix, fix_label="give each its own folder"))
    holding = conf.mods_dir / mods_mod.HOLDING if conf.mods_dir else None
    if holding is not None and plat.is_dir(holding):
        checks.append(Check(WARN, "An interrupted update left files behind",
                            [str(holding), "Your previous copy of the mod is in there."]))
    return checks


def _duplicates(conf, installed):
    checks = []
    both = mods_mod.duplicate_folders(conf)
    if both:
        def fix(names=both):
            for name in names:
                target = conf.mods_dir / mods_mod.DISABLED / name
                if mods_mod.within(target, conf.mods_dir / mods_mod.DISABLED):
                    shutil.rmtree(str(target))
            return "Removed the disabled copies."
        checks.append(Check(WARN, "%d mod%s both enabled and in Disabled/" % (
            len(both), "" if len(both) == 1 else "s"),
            both[:8] + ["The enabled copy is the one that loads."],
            fix=fix, fix_label="delete the disabled copies"))

    owners = {}
    for mod in installed:
        if not mod.enabled:
            continue
        for name in mod.assemblies:
            owners.setdefault(name.lower(), []).append(mod.id)
    twice = {name: ids for name, ids in owners.items() if len(ids) > 1}
    if twice:
        detail = ["%s in %s" % (name, ", ".join(ids)) for name, ids in sorted(twice.items())[:8]]
        detail.append("A library bundled inside a mod's folder can clash with the real one.")
        checks.append(Check(WARN, "%d DLL%s installed more than once" % (
            len(twice), "" if len(twice) == 1 else "s"), detail))
    return checks


def _dependencies(conf, installed, catalog):
    gaps = deps_mod.missing(installed, conf, catalog)
    real = [g for g in gaps if not g["foreign"]]
    foreign = [g for g in gaps if g["foreign"]]
    if not gaps:
        return Check(OK, "Every mod has what it needs")
    if not real:
        return Check(INFO, "Some mods were built for another loader",
                     ["%s references %s" % (", ".join(g["needed_by"]), g["name"])
                      for g in foreign[:4]] +
                     ["They load under the Modding API but may do nothing."])
    detail = []
    for gap in real[:8]:
        how = "switch it on" if gap["disabled"] else (
            "installable" if gap["listing"] else "not in ModLinks")
        detail.append("%s (%s) - needed by %s" % (gap["name"], how,
                                                  ", ".join(gap["needed_by"][:3])))
    detail.append("/missing fixes these.")
    return Check(FAIL, "%d missing dependenc%s" % (len(real), "y" if len(real) == 1 else "ies"),
                 detail)


def _saves(conf):
    folder = saves_mod.find_save_dir(conf)
    if folder is None:
        return Check(INFO, "No save folder yet", ["It appears after the first save in game."])
    return Check(OK, "Save folder found", [str(folder)])


def _ago(seconds):
    if seconds is None:
        return "last run"
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return "%d min ago" % (seconds // 60)
    if seconds < 86400:
        return "%d h ago" % (seconds // 3600)
    return "%d days ago" % (seconds // 86400)
