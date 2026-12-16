"""Reading, installing, enabling and removing mods on disk.

The Modding API loads every DLL sitting directly inside a folder under
Managed/Mods - and skips Mods/Disabled entirely. So a mod *is* a folder:

    Managed/Mods/Benchwarp/Benchwarp.dll           enabled
    Managed/Mods/Disabled/QoL/QoL.dll              disabled

Switching a mod off moves its folder into Disabled/, which is exactly what
Lumafly and Scarab do, so an install can be shared between all three.

The folders are the single source of truth for *what is installed*; a
registry in ~/.vengefly/installed.json remembers *where each came from* and
which version, so updates work for mods added later.
"""

import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field, asdict
from pathlib import Path

from . import archives
from . import config as cfg
from . import netmeta
from . import platforms as plat
from .sources import modlinks

REGISTRY_FILE = cfg.STATE_DIR / "installed.json"
DISABLED = "Disabled"
SKIP_NAMES = {".DS_Store", "__MACOSX", "Thumbs.db", "desktop.ini"}
CODE_SUFFIXES = (".dll", ".pdb", ".mdb")
HOLDING = ".vengefly-replacing"
# Files only the Modding API ships; a zip holding them is the API, not a mod.
API_MARKERS = ("MMHOOK_Assembly-CSharp.dll",)


@dataclass
class Mod:
    id: str                         # the folder name on disk
    name: str = ""                  # display name: the ModLinks name when known
    version: str = ""
    version_source: str = ""        # vengefly | lumafly | modlog | dll
    description: str = ""
    authors: list = field(default_factory=list)
    source: str = "manual"          # modlinks | nexus | url | manual
    source_id: str = ""             # ModLinks name, Nexus id or download URL
    dependencies: list = field(default_factory=list)
    integrations: list = field(default_factory=list)
    tags: list = field(default_factory=list)
    website: str = ""
    enabled: bool = True
    pinned: bool = False
    path: str = ""
    assemblies: list = field(default_factory=list)   # top-level .dll names
    nested: list = field(default_factory=list)       # .dlls the API won't see
    # Set by install when it replaced an existing copy of the mod.
    replaced: bool = False
    was_enabled: bool = True

    def __post_init__(self):
        if not self.name:
            self.name = self.id

    @property
    def folder(self):
        return Path(self.path)

    @property
    def listed(self):
        """True when this mod is (or matched) a ModLinks entry."""
        return self.source == "modlinks" and bool(self.source_id)

    def meta(self):
        keep = ("name", "version", "source", "source_id", "pinned")
        data = {k: v for k, v in asdict(self).items() if k in keep}
        data["updated"] = int(time.time())
        return data


class InstallError(Exception):
    pass


class UnsafePath(Exception):
    pass


# ---------------------------------------------------------------- registry

def _install_key(conf):
    try:
        return str(conf.managed.resolve()) if conf.managed else ""
    except OSError:
        return str(conf.managed)


def load_registry(conf):
    """{mod id: meta} for this install."""
    try:
        data = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    installs = data.get("installs") if isinstance(data, dict) else None
    if not isinstance(installs, dict):
        return {}
    return dict(installs.get(_install_key(conf)) or {})


def save_registry(conf, registry):
    try:
        data = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("installs"), dict):
            raise ValueError
    except (OSError, ValueError):
        data = {"installs": {}}
    data["installs"][_install_key(conf)] = registry
    cfg.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(REGISTRY_FILE)


def migrate_registry(old_managed, conf):
    """Carry the registry across when the game folder moves."""
    if old_managed is None:
        return
    try:
        data = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
        old_key = str(Path(old_managed).resolve())
    except (OSError, ValueError):
        return
    installs = data.get("installs") if isinstance(data, dict) else None
    if not isinstance(installs, dict) or old_key not in installs:
        return
    if not load_registry(conf):
        save_registry(conf, installs[old_key])


def remember(conf, mod):
    registry = load_registry(conf)
    registry[mod.id] = mod.meta()
    save_registry(conf, registry)


def forget(conf, mod_id):
    registry = load_registry(conf)
    if registry.pop(mod_id, None) is not None:
        save_registry(conf, registry)


def rename_record(conf, old, new):
    registry = load_registry(conf)
    if old in registry:
        registry[new] = registry.pop(old)
        save_registry(conf, registry)


def set_pinned(conf, mod, pinned):
    registry = load_registry(conf)
    entry = registry.get(mod.id) or mod.meta()
    entry["pinned"] = bool(pinned)
    registry[mod.id] = entry
    save_registry(conf, registry)
    mod.pinned = bool(pinned)


def other_manager_records(conf):
    """{folded name: {version, pinned}} from Lumafly/Scarab, for this install only."""
    for folder in plat.manager_dirs():
        try:
            settings = json.loads((folder / "HKInstallerSettings.json")
                                  .read_text(encoding="utf-8-sig"))
            installed = json.loads((folder / "InstalledMods.json")
                                   .read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        managed = settings.get("ManagedFolder") if isinstance(settings, dict) else None
        try:
            if not managed or Path(managed).resolve() != conf.managed.resolve():
                continue
        except OSError:
            continue
        out = {}
        for name, entry in (installed.get("Mods") or {}).items():
            if isinstance(entry, dict):
                out[modlinks.fold(name)] = {"version": str(entry.get("Version") or ""),
                                            "pinned": bool(entry.get("Pinned"))}
        return out
    return {}


# ---------------------------------------------------------------- helpers

def within(path, root):
    """True if `path` sits inside `root`. Every delete is gated on this.

    A mis-typed game path must never let a removal escape the Mods folder.
    """
    if root is None:
        return False
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def _norm(text):
    return modlinks.fold(text)


_VERSION_TAIL = re.compile(r"^(?P<name>.*?)[\s_\-.]*v?\d+(?:[._\-]\d+)+$", re.I)


def strip_version(name):
    """'EnemyRandomizer_9_2_3' -> 'EnemyRandomizer'; names without a tail pass through."""
    from .sources import nexus
    parsed = nexus.parse_folder_name(name)
    if parsed:
        return parsed["name"]
    match = _VERSION_TAIL.match(name)
    if match and match.group("name"):
        return match.group("name")
    return name


def _entries(folder):
    try:
        return sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []


def _top_dlls(folder):
    return [p for p in _entries(folder) if p.is_file() and p.suffix.lower() == ".dll"]


def _nested_dlls(folder, limit=20):
    out = []
    try:
        for path in folder.rglob("*.dll"):
            if path.parent != folder:
                out.append(path)
                if len(out) >= limit:
                    break
    except OSError:
        pass
    return out


_dll_cache = {}


def assembly(path):
    """Parsed metadata for a DLL, cached by (path, mtime, size)."""
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime, stat.st_size)
    if key not in _dll_cache:
        _dll_cache[key] = netmeta.load(path)
    return _dll_cache[key]


def main_assembly(mod):
    """The DLL most likely to be the mod itself, rather than a bundled library."""
    dlls = [mod.folder / name for name in mod.assemblies]
    if not dlls:
        return None
    wanted = {_norm(mod.id), _norm(strip_version(mod.id)), _norm(mod.name)}
    for dll in dlls:
        if _norm(dll.stem) in wanted:
            return dll
    try:
        return max(dlls, key=lambda p: p.stat().st_size)
    except OSError:
        return dlls[0]


# ---------------------------------------------------------------- scanning

def scan(conf, index=None, modlog=None):
    """Every installed mod, enabled and disabled. Returns [Mod].

    `index` is the ModLinks index (or None offline) and `modlog` the
    {folded name: version} list from the last run, both used only to name
    mods and date them when Vengefly didn't install them itself.
    """
    mods_dir = conf.mods_dir
    if mods_dir is None or not plat.is_dir(mods_dir):
        return []
    registry = load_registry(conf)
    others = None
    found = {}
    locations = [(mods_dir, True)]
    if plat.is_dir(mods_dir / DISABLED):
        locations.append((mods_dir / DISABLED, False))
    for folder, enabled in locations:
        for entry in _entries(folder):
            if not entry.is_dir() or entry.name in SKIP_NAMES or entry.name.startswith("."):
                continue
            if enabled and entry.name == DISABLED:
                continue
            if entry.name in found:
                # Both Mods/X and Mods/Disabled/X: the enabled copy is the one
                # the game sees. /doctor reports the other.
                continue
            mod = Mod(id=entry.name, enabled=enabled, path=str(entry))
            mod.assemblies = [p.name for p in _top_dlls(entry)]
            if not mod.assemblies:
                mod.nested = [str(p.relative_to(entry)) for p in _nested_dlls(entry)]
            found[entry.name] = mod

    mods = []
    for mod in found.values():
        entry = registry.get(mod.id) or {}
        _apply_registry(mod, entry)
        listing = _match(mod, index, entry)
        if listing is not None:
            _apply_listing(mod, listing)
        if not mod.version:
            if others is None:
                others = other_manager_records(conf)
            _guess_version(mod, others, modlog)
        mods.append(mod)
    mods.sort(key=lambda m: m.name.lower())
    return mods


def _apply_registry(mod, entry):
    if not entry:
        return
    mod.version = entry.get("version") or ""
    mod.version_source = "vengefly" if mod.version else ""
    mod.source = entry.get("source") or mod.source
    mod.source_id = entry.get("source_id") or ""
    mod.pinned = bool(entry.get("pinned"))
    if entry.get("name"):
        mod.name = entry["name"]


def _match(mod, index, entry):
    """The ModLinks entry for an installed folder, or None."""
    if index is None:
        return None
    if mod.source == "modlinks" and mod.source_id:
        found = index.get(mod.source_id)
        if found:
            return found
    if mod.source in ("url", "nexus") and mod.source_id:
        return None
    for candidate in (mod.id, strip_version(mod.id)):
        found = index.get(candidate)
        if found:
            return found
    # Last resort: the repository name or main DLL, which is how a folder
    # called 'HoGExtras' turns out to be 'Hall of Gods Extras'.
    stems = {_norm(mod.id), _norm(strip_version(mod.id))}
    stems.update(_norm(Path(a).stem) for a in mod.assemblies[:3])
    for listing in index:
        repo = (listing.get("repository") or "").rstrip("/").rsplit("/", 1)[-1]
        if repo and _norm(repo) in stems:
            return listing
    return None


def _apply_listing(mod, listing):
    mod.source = "modlinks"
    mod.source_id = listing["name"]
    mod.name = listing["name"]
    mod.description = listing.get("description") or ""
    mod.authors = list(listing.get("authors") or [])
    mod.dependencies = list(listing.get("dependencies") or [])
    mod.integrations = list(listing.get("integrations") or [])
    mod.tags = list(listing.get("tags") or [])
    mod.website = listing.get("repository") or ""


def _guess_version(mod, others, modlog):
    """Best available version for a mod Vengefly didn't install.

    Lumafly/Scarab's own record is exact. The last ModLog lists what each mod
    said its version was. The DLL's assembly version comes last: many mods
    never set it (Satchel reports 0.0.0.0).
    """
    keys = {_norm(mod.name), _norm(mod.id), _norm(strip_version(mod.id))}
    for key in keys:
        record = (others or {}).get(key)
        if record and record.get("version"):
            mod.version, mod.version_source = record["version"], "lumafly"
            mod.pinned = mod.pinned or record.get("pinned", False)
            return
    if modlog:
        main = main_assembly(mod)
        if main is not None:
            keys.add(_norm(main.stem))
        for key in keys:
            if modlog.get(key):
                mod.version, mod.version_source = modlog[key], "modlog"
                return
    main = main_assembly(mod)
    meta = assembly(main) if main is not None else None
    if meta is not None:
        for version in (meta.version, meta.file_version()):
            if version and version.strip("0.") != "":
                mod.version, mod.version_source = version, "dll"
                return


def find(mods, query):
    """Match a user-typed name against installed mods, best first.

    Deliberately loose: nobody types 'EnemyRandomizer_9_2_3', so anything that
    identifies the mod will do. Callers disambiguate with a picker.
    """
    query = query.strip()
    lowered = query.lower()
    folded = _norm(query)
    if not folded:
        return []
    scored = []
    for mod in mods:
        aliases = {mod.id, mod.name, strip_version(mod.id), mod.source_id
                   if mod.source == "modlinks" else ""}
        best = None
        for alias in aliases:
            if not alias:
                continue
            alias_folded = _norm(alias)
            if not alias_folded:
                continue
            if alias.lower() == lowered or alias_folded == folded:
                score = 0
            elif alias_folded.startswith(folded):
                score = 1
            elif folded in alias_folded:
                score = 2
            elif len(folded) >= 3 and _subsequence(folded, alias_folded):
                score = 3
            elif len(folded) >= 2 and _initials(alias) == folded:
                score = 3
            else:
                continue
            best = score if best is None else min(best, score)
        if best is not None:
            scored.append((best, len(mod.id), mod))
    scored.sort(key=lambda row: (row[0], row[1]))
    exact = [row for row in scored if row[0] == 0]
    if len(exact) == 1:
        return [exact[0][2]]
    return [row[2] for row in scored]


def _subsequence(needle, haystack):
    position = 0
    for char in needle:
        position = haystack.find(char, position) + 1
        if position == 0:
            return False
    return True


def _initials(text):
    """'Hall of Gods Extras' -> 'hoge', 'EnemyRandomizer' -> 'er'."""
    words = re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", str(text))
    return "".join(w[0] for w in words).lower()


# ---------------------------------------------------------------- toggling

def set_enabled(mod, enabled, conf):
    """Move a mod's folder in or out of Mods/Disabled. Returns True if it moved."""
    if mod.enabled == enabled:
        return False
    mods_dir = conf.mods_dir
    source = mod.folder
    target = (mods_dir / mod.id) if enabled else (mods_dir / DISABLED / mod.id)
    if not within(source, mods_dir) or not within(target, mods_dir):
        raise UnsafePath("%s is outside the Mods folder; refusing to move it." % source)
    if target.exists():
        raise InstallError(
            "Both Mods/%s and Mods/Disabled/%s exist. /doctor can tidy that up."
            % (mod.id, mod.id))
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(str(source), str(target))
    except OSError as error:
        raise InstallError("Couldn't move %s (%s). Is the game running?" % (mod.id, error))
    mod.enabled = enabled
    mod.path = str(target)
    return True


def remove(mod, conf):
    """Delete the mod's folder. Refuses anything outside Managed/Mods."""
    mods_dir = conf.mods_dir
    if mods_dir is None:
        raise UnsafePath("No Mods folder configured; refusing to delete anything.")
    folder = mod.folder
    if not within(folder, mods_dir) or folder.resolve() == mods_dir.resolve():
        raise UnsafePath("%s is outside %s; refusing to delete it." % (folder, mods_dir))
    shutil.rmtree(str(folder))
    forget(conf, mod.id)
    return folder


# ---------------------------------------------------------------- installing

def _safe_member(name, base):
    """Reject absolute paths and traversal before extracting."""
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or (relative.parts and
                                                            ":" in relative.parts[0]):
        return None
    target = (base / relative).resolve()
    try:
        target.relative_to(base.resolve())
    except ValueError:
        return None
    return target


def _clean(names):
    return [n.replace("\\", "/") for n in names
            if not n.endswith("/") and not n.startswith("__MACOSX")
            and Path(n).name not in SKIP_NAMES]


def _strip_prefix(names):
    """Remove an old-style hollow_knight_Data/Managed/Mods/ (or Managed/) prefix."""
    out = []
    for name in names:
        lowered = name.lower()
        for prefix in ("hollow_knight_data/managed/mods/", "hollow knight_data/managed/mods/",
                       "managed/mods/", "mods/"):
            if lowered.startswith(prefix):
                name = name[len(prefix):]
                break
        out.append(name)
    return out


def plan_archive(names):
    """Work out where each file in a mod zip goes.

    Returns [(folder or "", [(member, relative path)])]: one entry per mod.
    "" means "the folder named after the mod". Mod zips are normally flat -
    the API only loads DLLs at the top of a mod's folder - but hand-made zips
    wrap everything in a folder, or bundle several mods side by side, and
    both are untangled here rather than installed so they silently don't load.
    """
    cleaned = _clean(names)
    if not cleaned:
        return []
    stripped = _strip_prefix(cleaned)
    pairs = list(zip(cleaned, stripped))
    top_dlls = [s for _, s in pairs if "/" not in s and s.lower().endswith(".dll")]
    if top_dlls:
        return [("", pairs)]
    folders = {}
    for member, relative in pairs:
        head, _, rest = relative.partition("/")
        if rest:
            folders.setdefault(head, []).append((member, rest))
    with_dlls = [head for head, items in folders.items()
                 if any("/" not in r and r.lower().endswith(".dll") for _, r in items)]
    if len(folders) == 1:
        head = next(iter(folders))
        inner = folders[head]
        # One wrapper folder: strip it, then look again one level down.
        nested = plan_archive([r for _, r in inner])
        if nested and nested[0][0] == "" and len(nested) == 1:
            lookup = dict((r, m) for m, r in inner)
            return [("", [(lookup.get(r, r), r) for _, r in nested[0][1]])]
        if nested:
            lookup = dict((r, m) for m, r in inner)
            return [(name, [(lookup.get(m, m), r) for m, r in items])
                    for name, items in nested]
        return [("", inner)]
    if with_dlls:
        return [(head, folders[head]) for head in sorted(with_dlls)]
    return [("", pairs)]


def install_archive(archive, conf, name=None, source="manual", source_id="",
                    version="", on_progress=None):
    """Install a mod zip, a lone .dll or a folder. Returns [Mod] installed.

    A zip that bundles several mods installs each as its own folder.
    """
    archive = Path(archive)
    if conf.mods_dir is None:
        raise InstallError("No game path configured. Run /setup first.")
    conf.mods_dir.mkdir(parents=True, exist_ok=True)

    if archives.handles(archive) and archive.is_file():
        # Unpack under the archive's own name, then carry on as for a folder.
        with tempfile.TemporaryDirectory(prefix="vengefly-") as scratch:
            folder = Path(scratch) / archive.stem
            if not archives.extract(archive, folder):
                raise InstallError("Nothing on this computer can open %s. Install 7-Zip, or "
                                   "unpack it and /add the folder." % archive.name)
            return install_archive(folder, conf, name=name, source=source,
                                   source_id=source_id, version=version)

    if source == "manual" and not version:
        # A Nexus download keeps its id and version in its name; remember
        # them so /updates can check it later.
        from .sources import nexus
        parsed = nexus.parse_folder_name(archive.name)
        if parsed:
            source, source_id, version = "nexus", str(parsed["mod_id"]), parsed["version"]

    if archive.is_dir():
        files = [(str(p), p.relative_to(archive).as_posix())
                 for p in sorted(archive.rglob("*")) if p.is_file()]
        plan = plan_archive([relative for _, relative in files])
        if not any(relative.lower().endswith(".dll") for _, items in plan
                   for _, relative in items):
            raise InstallError("There's no .dll in %s, so it isn't a mod the API can load."
                               % archive.name)
        lookup = {relative: path for path, relative in files}
        mods = []
        for folder, items in plan:
            mod_name = name if (name and len(plan) == 1) else (
                folder or _name_from_archive(archive))
            pairs = [(lookup.get(member, member), relative) for member, relative in items]
            mods.append(_place(conf, _clean_name(mod_name), pairs, opener=None,
                               source=source, source_id=source_id, version=version))
        return mods

    if archive.suffix.lower() == ".dll":
        # The API doesn't mind what the folder is called, but people do.
        mod_name = _clean_name(name or _name_from_archive(archive))
        return [_place(conf, mod_name, [(str(archive), archive.name)], opener=None,
                       source=source, source_id=source_id, version=version)]

    if not zipfile.is_zipfile(str(archive)):
        raise InstallError("%s isn't a .zip or .dll. Unpack it, then /add the folder."
                           % archive.name)
    try:
        zf = zipfile.ZipFile(str(archive))
    except (zipfile.BadZipFile, OSError) as error:
        raise InstallError("%s can't be opened (%s)." % (archive.name, error))
    with zf:
        names = zf.namelist()
        if any(Path(n).name in API_MARKERS for n in names):
            raise InstallError("%s is the Modding API itself, not a mod. /api install "
                               "sets that up." % archive.name)
        plan = plan_archive(names)
        if not plan or not any(r.lower().endswith(".dll") for _, items in plan
                               for _, r in items):
            raise InstallError("There's no .dll in %s, so it isn't a mod the API can load."
                               % archive.name)
        mods = []
        total = sum(len(items) for _, items in plan)
        done = [0]

        def opener(member):
            done[0] += 1
            if on_progress:
                on_progress(done[0], total)
            return zf.open(member)

        for folder, items in plan:
            if name and len(plan) == 1:
                mod_name = name
            else:
                mod_name = folder or _name_from_archive(archive)
            mods.append(_place(conf, _clean_name(mod_name), items, opener=opener,
                               source=source, source_id=source_id, version=version))
        return mods


def _name_from_archive(archive):
    from .sources import nexus
    parsed = nexus.parse_folder_name(archive.name)
    if parsed:
        return parsed["name"]
    if archive.is_dir():
        return archive.name
    if archive.suffix.lower() == ".dll":
        return archive.stem
    return strip_version(archive.stem) or archive.stem


def _clean_name(name):
    """A folder name that is valid everywhere the game runs."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name)).strip().strip(".")
    if cleaned.lower() in ("", DISABLED.lower(), "con", "prn", "aux", "nul"):
        raise InstallError("'%s' can't be used as a mod folder name." % name)
    return cleaned


def _place(conf, mod_name, items, opener, source, source_id, version):
    """Write one mod's files into Mods/<mod_name>, replacing any old copy.

    The old copy is moved aside first and put back if anything fails. Files
    the old copy had and the new one doesn't are carried over - except code -
    because some mods keep user data in their own folder (Custom Knight's
    skins live in Mods/Custom Knight/Skins).
    """
    mods_dir = conf.mods_dir
    enabled_path = mods_dir / mod_name
    disabled_path = mods_dir / DISABLED / mod_name
    existing = [p for p in (enabled_path, disabled_path) if p.exists()]
    was_enabled = not existing or existing[0] == enabled_path
    target = enabled_path if was_enabled else disabled_path
    for path in (target,) + tuple(existing):
        if not within(path, mods_dir):
            raise UnsafePath("Refusing to write outside the Mods folder: %s" % path)

    holding = mods_dir / HOLDING / mod_name
    moved = []
    if holding.exists():
        shutil.rmtree(str(holding), ignore_errors=True)
    try:
        for index, path in enumerate(existing):
            aside = holding / str(index)
            aside.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(path), str(aside))
            moved.append((aside, path))
        target.mkdir(parents=True, exist_ok=True)
        written = 0
        for member, relative in items:
            destination = _safe_member(relative, target)
            if destination is None:
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if opener is None:
                shutil.copy2(member, str(destination))
            else:
                with opener(member) as src, open(str(destination), "wb") as dst:
                    shutil.copyfileobj(src, dst)
            written += 1
        if not written:
            raise InstallError("Nothing installable for %s." % mod_name)
        if moved:
            _carry_over(moved[0][0], target)
    except BaseException:
        shutil.rmtree(str(target), ignore_errors=True)
        for aside, original in moved:
            if original.exists():
                shutil.rmtree(str(original), ignore_errors=True)
            try:
                os.replace(str(aside), str(original))
            except OSError:
                pass
        _tidy_holding(mods_dir)
        raise
    shutil.rmtree(str(holding), ignore_errors=True)
    _tidy_holding(mods_dir)

    mod = Mod(id=mod_name, enabled=was_enabled, path=str(target), source=source,
              source_id=source_id, version=version,
              version_source="vengefly" if version else "")
    mod.assemblies = [p.name for p in _top_dlls(target)]
    mod.replaced = bool(existing)
    mod.was_enabled = was_enabled
    if not version:
        _guess_version(mod, {}, None)
        mod.version_source = mod.version_source and "dll"
    if source == "modlinks":
        mod.name = source_id or mod_name
    registry = load_registry(conf)
    old = registry.get(mod_name) or {}
    mod.pinned = bool(old.get("pinned"))
    remember(conf, mod)
    return mod


def _carry_over(old, new):
    for path in sorted(old.rglob("*")):
        if not path.is_file() or path.suffix.lower() in CODE_SUFFIXES:
            continue
        relative = path.relative_to(old)
        destination = new / relative
        if destination.exists():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(path), str(destination))


def _tidy_holding(mods_dir):
    holding = mods_dir / HOLDING
    try:
        if holding.is_dir() and not any(holding.iterdir()):
            holding.rmdir()
    except OSError:
        pass


def rename_folder(mod, new_name, conf):
    """Rename a mod's folder in place (used when adopting a ModLinks name)."""
    new_name = _clean_name(new_name)
    target = mod.folder.parent / new_name
    if target.exists():
        raise InstallError("A folder called %s already exists." % new_name)
    if not within(target, conf.mods_dir):
        raise UnsafePath("Refusing to move %s outside the Mods folder." % mod.id)
    os.replace(str(mod.folder), str(target))
    rename_record(conf, mod.id, new_name)
    old = mod.id
    mod.id, mod.path = new_name, str(target)
    return old


# ---------------------------------------------------------------- problems

def loose_files(conf):
    """DLLs dropped straight into Mods/. The 1.5 API never loads these."""
    mods_dir = conf.mods_dir
    if mods_dir is None:
        return []
    return [p for p in _entries(mods_dir) if p.is_file() and p.suffix.lower() == ".dll"]


def duplicate_folders(conf):
    """Mods that exist both enabled and in Disabled/."""
    mods_dir = conf.mods_dir
    if mods_dir is None or not plat.is_dir(mods_dir / DISABLED):
        return []
    enabled = {p.name for p in _entries(mods_dir) if p.is_dir()}
    return sorted(p.name for p in _entries(mods_dir / DISABLED)
                  if p.is_dir() and p.name in enabled)


def flatten(mod):
    """Move DLLs up out of a nested folder so the API can see them.

    'Mods/MyMod/MyMod/MyMod.dll' - a zip unpacked one level too deep - is the
    most common reason a hand-installed mod does nothing. Returns the number
    of files moved.
    """
    folder = mod.folder
    if _top_dlls(folder):
        return 0
    inner = [p for p in _entries(folder) if p.is_dir()]
    candidates = [p for p in inner if _top_dlls(p)]
    if len(candidates) != 1:
        return 0
    source = candidates[0]
    moved = 0
    for path in _entries(source):
        destination = folder / path.name
        if destination.exists():
            continue
        os.replace(str(path), str(destination))
        moved += 1
    try:
        source.rmdir()
    except OSError:
        pass
    return moved


# ---------------------------------------------------- recognising downloads

_probe_cache = {}

BUNDLE_SUFFIXES = (".app", ".framework", ".bundle", ".plugin", ".kext", ".pkg",
                   ".dsym", ".photoslibrary")


def describe_archive(path):
    """What kind of mod content `path` holds, or None if it isn't a mod."""
    path = Path(path)
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime, stat.st_size)
    if key not in _probe_cache:
        _probe_cache[key] = _describe(path)
    return _probe_cache[key]


def _dll_summary(count, prefix=""):
    if not count:
        return None
    return prefix + "%d dll%s" % (count, "" if count == 1 else "s")


def _describe(path):
    name = path.name
    if name in SKIP_NAMES or name.startswith("."):
        return None
    if path.is_file():
        lowered = name.lower()
        if lowered.endswith(".dll"):
            if lowered.startswith(("assembly-csharp", "mmhook_", "unityengine")):
                return None
            return "1 dll"
        if archives.handles(path):
            names = archives.names(path) or []
        elif not lowered.endswith(".zip") or not zipfile.is_zipfile(str(path)):
            return None
        else:
            try:
                with zipfile.ZipFile(str(path)) as zf:
                    names = zf.namelist()
            except (zipfile.BadZipFile, OSError):
                return None
        if any(Path(n).name in API_MARKERS for n in names):
            return None
        return _dll_summary(sum(1 for n in names if n.lower().endswith(".dll")
                                and not n.startswith("__MACOSX")))
    if path.is_dir():
        if path.suffix.lower() in BUNDLE_SUFFIXES:
            return None
        count = 0
        try:
            for entry in path.rglob("*.dll"):
                count += 1
                if count > 40:
                    break
        except OSError:
            return None
        if (path / "Assembly-CSharp.dll").exists():
            return None
        return _dll_summary(count, prefix="folder, ")
    return None
