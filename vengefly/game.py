"""Launching Hollow Knight and reading what the Modding API logged.

Because the Modding API is part of the game's own code, mods load however
the game is started - Steam's Play button, the GOG launcher, a Wineskin
wrapper, double-clicking the exe. There are no launch options to set and no
injector to keep working. So launching is only about finding the right
thing to start; the interesting half of this module is the log.

The API writes ModLog.txt into the save folder every run, recording each
assembly it loads, each mod that fails and why, and a final summary of what
is running. That is enough to say, after a crash, which mod it was.
"""

import re
import time
from pathlib import Path

from . import config as cfg
from . import platforms as plat


class LaunchError(Exception):
    pass


def is_running():
    return plat.game_is_running()


def resolve_wrapper(conf):
    """The .app to open. Falls back to walking up from the game folder."""
    wrapper = conf.wrapper
    if wrapper and wrapper.exists():
        return wrapper
    return cfg.wrapper_for(conf.game)


def from_steam(game_dir):
    """True if this copy sits inside a Steam library, Proton prefix included."""
    if game_dir is None:
        return False
    parts = {part.lower() for part in Path(game_dir).parts}
    return "steamapps" in parts


def launch(conf):
    """Start the game. Returns a short description of how it was started."""
    if not conf.configured:
        raise LaunchError("No game path configured. Run /setup first.")
    executable, build = plat.executable(conf.game)
    if executable is None:
        raise LaunchError("Couldn't find Hollow Knight in %s." % conf.game)
    if conf["launch_via_steam"]:
        described = _try_steam(conf)
        if described:
            return described
    wrapper = resolve_wrapper(conf)
    if conf["launch_via_wrapper"] and wrapper and plat.HOST == plat.MACOS:
        return _open_wrapper(wrapper)
    if build == plat.HOST:
        return _launch_native(conf, executable, build)
    if build == plat.WINDOWS:
        return _launch_windows_build(conf, executable, wrapper)
    raise LaunchError(
        "This is the %s build and you're on %s. Vengefly can manage its mods,\n"
        "  but only %s can run it." % (plat.BUILD_LABEL[build], plat.HOST_LABEL,
                                       plat.BUILD_LABEL[build]))


def _launch_native(conf, executable, build):
    if build == plat.MACOS:
        opener = plat.opener()
        if opener is None:
            raise LaunchError("Couldn't find `open` to start %s." % executable.name)
        try:
            plat.spawn(opener + [str(executable)])
        except OSError as error:
            raise LaunchError("Could not open %s (%s)." % (executable.name, error))
        return executable.name
    if build == plat.LINUX:
        plat.make_executable(executable)
    try:
        plat.spawn([str(executable)], cwd=conf.game)
    except OSError as error:
        raise LaunchError("Could not start the game (%s)." % error)
    return executable.name


def _launch_windows_build(conf, executable, wrapper):
    """A Windows build on a Mac or a Linux box: something has to translate."""
    if wrapper:
        if plat.HOST == plat.MACOS:
            return _open_wrapper(wrapper)
        raise LaunchError("%s is a macOS wrapper and this is %s." % (wrapper.name,
                                                                     plat.HOST_LABEL))
    described = _try_steam(conf) if from_steam(conf.game) else None
    if described:
        return described
    prefix = plat.prefix_of(conf.game)
    wine = plat.wine_command()
    if prefix is not None and wine:
        try:
            plat.spawn([wine, str(executable)], cwd=conf.game,
                       env=plat.wine_env(prefix.parent))
        except OSError as error:
            raise LaunchError("Could not start Wine (%s)." % error)
        return "wine in %s" % prefix.parent.name
    raise LaunchError(
        "This is the Windows build and nothing here can run it directly.\n"
        "  Start it from Steam, Lutris, Heroic or your Wine wrapper -\n"
        "  the mods load however the game is started.")


def _try_steam(conf):
    if not from_steam(conf.game):
        return None
    command = plat.steam_command()
    if command is None:
        return None
    try:
        plat.spawn(command)
    except OSError:
        return None
    return "Steam"


def _open_wrapper(wrapper):
    """Exactly what double-clicking the wrapper in Finder does."""
    opener = plat.opener()
    if opener is None:
        raise LaunchError("Opening a .app wrapper needs macOS.")
    try:
        plat.spawn(opener + [str(wrapper)])
    except OSError as error:
        raise LaunchError("Could not open %s (%s)." % (wrapper.name, error))
    return wrapper.name


# ------------------------------------------------------------------ logs

def log_dir(conf):
    """The folder ModLog.txt is written to: the save folder."""
    candidates = plat.save_candidates(conf.game) if conf.game else []
    for folder in candidates:
        if plat.is_file(folder / "ModLog.txt"):
            return folder
    return candidates[0] if candidates else None


def log_path(conf):
    folder = log_dir(conf)
    if folder is None:
        return None
    path = folder / "ModLog.txt"
    return path if plat.is_file(path) else None


def player_log(conf):
    logs = plat.player_logs(conf.game) if conf.game else []
    if not logs:
        return None
    return max(logs, key=lambda p: p.stat().st_mtime)


def old_logs(conf):
    """Previous runs' ModLogs, newest first. The API keeps a week of them."""
    folder = log_dir(conf)
    if folder is None or not plat.is_dir(folder / "Old ModLogs"):
        return []
    logs = [p for p in plat.listdir(folder / "Old ModLogs") if p.is_file()]
    return sorted(logs, key=lambda p: p.stat().st_mtime, reverse=True)


# A line is "[LEVEL]:[Source] - message", optionally prefixed with a time.
_LINE = re.compile(r"^(?:\[[\d:. \-/T]+\]\s*)?\[(?P<level>[A-Za-z]+)\]:(?:\[(?P<src>[^\]]*)\]"
                   r"\s*-?\s*)?(?P<msg>.*)$")
ERROR_LEVELS = ("ERROR", "E", "ERR", "FATAL")
WARN_LEVELS = ("WARN", "W", "WARNING")


def parse_line(line):
    """(level, source, message) for a ModLog line, or (None, None, line)."""
    match = _LINE.match(line)
    if not match:
        return None, None, line
    return match.group("level").upper(), match.group("src") or "", match.group("msg")


def read_log(conf, lines=40, only_errors=False, path=None):
    path = path or log_path(conf)
    if path is None:
        return None, []
    try:
        content = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return path, []
    if only_errors:
        kept, keep_going = [], False
        for line in content:
            level, _, _ = parse_line(line)
            if level is not None:
                keep_going = level in ERROR_LEVELS + WARN_LEVELS or "Exception" in line
            elif not keep_going:
                continue
            if keep_going or "Exception" in line:
                kept.append(line)
        content = kept
    return path, [l.rstrip() for l in content if l.strip()][-lines:]


def log_age(conf, path=None):
    path = path or log_path(conf)
    if path is None:
        return None
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


_SUMMARY_FAIL = re.compile(r"^(?P<name>.+?) : Failed to (?P<what>[^!]+)!(?P<rest>.*)$")
_SUMMARY_OK = re.compile(r"^(?P<name>.+?) : (?P<version>.+)$")
_ASSEMBLY = re.compile(r"^Assembly (?P<name>.+?) \((?P<version>[^)]*)\) loaded with "
                       r"(?P<count>\d+) mods?")
_NOT_LOADING = re.compile(r"^Not loading mod (?P<name>.+?): error state (?P<why>\w+)")
_FAILED_LOAD = re.compile(r"^Failed to (?:load|unload) Mod `(?P<name>[^`]+)`")
_MISSING_ASM = re.compile(r"Could not load (?:file or )?assembly '?(?P<name>[\w.\-]+)")
_API = re.compile(r"^Modding API: (?P<version>\S+)")


def summarise(text):
    """What a ModLog says about one run.

    Returns {"started", "finished", "api", "loaded": [(name, version)],
    "failed": [(name, reason)], "libraries": [(assembly, version)],
    "missing": [assembly], "errors": int, "warnings": int}.
    """
    result = {"started": False, "finished": False, "api": None, "loaded": [],
              "failed": [], "libraries": [], "missing": [], "errors": 0,
              "warnings": 0}
    failed = {}
    in_summary = False
    for raw in text.splitlines():
        level, source, message = parse_line(raw.rstrip())
        message = message.strip()
        if level in ERROR_LEVELS:
            result["errors"] += 1
        elif level in WARN_LEVELS:
            result["warnings"] += 1
        for match in _MISSING_ASM.finditer(raw):
            name = match.group("name")
            if name not in result["missing"]:
                result["missing"].append(name)
        if source != "API":
            if level is not None:
                in_summary = False
            continue
        if message == "Starting mod loading":
            result["started"] = True
            continue
        if message.startswith("Finished loading mods"):
            result["finished"] = True
            in_summary = True
            result["loaded"] = []
            continue
        if in_summary:
            if not message:
                in_summary = False
                continue
            api = _API.match(message)
            if api:
                result["api"] = api.group("version")
                continue
            fail = _SUMMARY_FAIL.match(message)
            if fail:
                failed[fail.group("name")] = _reason(fail.group("what"), fail.group("rest"))
                continue
            ok = _SUMMARY_OK.match(message)
            if ok:
                result["loaded"].append((ok.group("name"), ok.group("version")))
                continue
            in_summary = False
        assembly = _ASSEMBLY.match(message)
        if assembly and assembly.group("count") == "0":
            result["libraries"].append((assembly.group("name"), assembly.group("version")))
            continue
        not_loading = _NOT_LOADING.match(message)
        if not_loading:
            failed.setdefault(not_loading.group("name"),
                              _reason(not_loading.group("why"), ""))
            continue
        failed_load = _FAILED_LOAD.match(message)
        if failed_load:
            failed.setdefault(failed_load.group("name"), "threw an error while loading")
            continue
        if message.startswith("Unable to load assembly"):
            failed.setdefault("(an assembly)", "couldn't be loaded - see /logs --errors")
    result["failed"] = sorted(failed.items())
    if any(name != "(an assembly)" for name in failed):
        result["failed"] = [(n, r) for n, r in result["failed"] if n != "(an assembly)"]
    return result


def _reason(what, rest):
    what = what.strip().lower()
    if "duplicate" in (what + rest).lower():
        return "installed twice (duplicate mod)"
    return {
        "construct": "crashed while being created",
        "call constructor": "crashed while being created",
        "initialize": "crashed while initialising",
        "unload": "failed to unload",
        "load": "failed to load",
    }.get(what, what or "failed")


def log_summary(conf, path=None):
    path = path or log_path(conf)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    result = summarise(text)
    result["path"] = path
    result["age"] = log_age(conf, path)
    return result


def loaded_versions(summary):
    """{folded mod name: version} from a summary, hash suffixes trimmed."""
    from .sources.modlinks import fold
    out = {}
    if not summary:
        return out
    for name, version in summary.get("loaded") or []:
        version = re.sub(r"-[0-9a-f]{6,}$", "", version.strip()).lstrip("vV")
        if version and version != "ERROR":
            out[fold(name)] = version
    return out
