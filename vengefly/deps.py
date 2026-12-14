"""Dependencies: what each mod needs, and what's missing.

Two sources, because neither is enough alone:

* ModLinks lists dependencies by mod name ("Custom Knight" needs "Satchel").
  Exact, but only for listed mods.
* Every DLL records the assemblies it was compiled against. Teleport Master
  referencing HKMP.dll is a dependency even if nobody wrote it down - and it
  covers hand-installed mods ModLinks has never seen.

A reference only counts as missing when nothing provides it: not the game's
Managed folder, not the Modding API, not any enabled mod.
"""

from pathlib import Path
from urllib.parse import quote

from . import mods as mods_mod
from . import platforms as plat
from .sources import modlinks

# Assemblies the runtime, Unity and the game always provide.
PROVIDED_PREFIXES = ("system", "mscorlib", "netstandard", "unityengine", "unity.",
                     "mono.", "monomod", "mmhook_", "assembly-csharp", "playmaker",
                     "newtonsoft.json", "microsoft.", "teamcherry", "galaxycsharp",
                     "0harmony", "rewired", "incontrol", "ionic.zip", "uniestate",
                     "dotween", "steamworks", "facepunch", "tk2d", "cinemachine",
                     "textmeshpro", "mscorlib", "conditionalexpression")
# References that mean "this mod targets another loader" rather than "you're
# missing a mod" - worth saying differently.
FOREIGN_LOADERS = ("bepinex", "melonloader")


def installed_index(mods):
    """Every name a mod might be referred to by -> mod."""
    index = {}
    for mod in mods:
        keys = {mod.id, mod.name, mods_mod.strip_version(mod.id), mod.source_id}
        keys.update(Path(name).stem for name in mod.assemblies)
        for key in keys:
            if key:
                index.setdefault(modlinks.fold(key), mod)
    return index


def resolve(name, index):
    return index.get(modlinks.fold(name))


def dependencies_of(mod, catalog=None):
    """Declared dependencies (names), from the scan or the ModLinks entry."""
    if mod.dependencies:
        return list(mod.dependencies)
    if catalog is not None and mod.listed:
        listing = catalog.get(mod.source_id)
        if listing:
            return list(listing.get("dependencies") or [])
    return []


# ------------------------------------------------------------ references

def _provided_by_game(conf):
    """Lowercased assembly names in the Managed folder itself."""
    out = set()
    managed = conf.managed
    if managed is None:
        return out
    for path in plat.listdir(managed):
        if path.suffix.lower() == ".dll":
            out.add(path.stem.lower())
    return out


def _is_system(name):
    lowered = name.lower()
    return lowered.startswith(PROVIDED_PREFIXES)


def references(mod):
    """[(dll name, [referenced assembly names])] for a mod's top-level DLLs."""
    out = []
    for name in mod.assemblies:
        meta = mods_mod.assembly(mod.folder / name)
        if meta is None:
            continue
        out.append((name, [ref for ref, _ in meta.references()]))
    return out


def unresolved(mods, conf):
    """References no enabled mod, nor the game, provides.

    Returns {mod id: [(reference, provider mod or None)]}, where `provider`
    is an installed-but-disabled mod that would satisfy it.
    """
    provided = _provided_by_game(conf)
    enabled_names = set()
    disabled_names = {}
    for mod in mods:
        for name in mod.assemblies:
            stem = Path(name).stem.lower()
            if mod.enabled:
                enabled_names.add(stem)
            else:
                disabled_names.setdefault(stem, mod)
        # Some mods reference a library by its mod name instead of its DLL.
        target = enabled_names if mod.enabled else None
        if target is not None:
            target.add(modlinks.fold(mod.name))
    result = {}
    for mod in mods:
        if not mod.enabled:
            continue
        problems = []
        seen = set()
        for _, refs in references(mod):
            for ref in refs:
                lowered = ref.lower()
                if lowered in seen or _is_system(ref) or lowered in provided:
                    continue
                seen.add(lowered)
                if lowered in enabled_names or modlinks.fold(ref) in enabled_names:
                    continue
                problems.append((ref, disabled_names.get(lowered)))
        if problems:
            result[mod.id] = problems
    return result


def is_foreign(reference):
    return reference.lower().startswith(FOREIGN_LOADERS)


def listing_for_reference(reference, catalog):
    """The ModLinks mod that most likely ships `reference`.dll, or None."""
    if catalog is None:
        return None
    found = catalog.get(reference)
    if found:
        return found
    key = modlinks.fold(reference)
    for listing in catalog:
        repo = (listing.get("repository") or "").rstrip("/").rsplit("/", 1)[-1]
        if repo and modlinks.fold(repo) in (key, key + "mod"):
            return listing
        link, _ = modlinks.link_for(listing, "windows")
        if link:
            archive = link.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            if modlinks.fold(archive) == key:
                return listing
    return None


# -------------------------------------------------------------- missing

def missing(mods, conf, catalog=None):
    """Everything enabled mods need and don't have.

    Returns [{name, needed_by, listing, disabled}] where `disabled` is an
    installed mod that only needs switching on and `listing` the ModLinks
    entry to install otherwise.
    """
    index = installed_index(mods)
    found = {}

    def note(name, by, disabled=None, listing=None, foreign=False):
        key = modlinks.fold(name)
        entry = found.setdefault(key, {"name": name, "needed_by": [], "listing": listing,
                                       "disabled": disabled, "foreign": foreign})
        if by not in entry["needed_by"]:
            entry["needed_by"].append(by)
        if listing and not entry["listing"]:
            entry["listing"] = listing
            entry["name"] = listing["name"]

    for mod in mods:
        if not mod.enabled:
            continue
        for name in dependencies_of(mod, catalog):
            have = resolve(name, index)
            if have is not None and have.enabled:
                continue
            listing = catalog.get(name) if catalog is not None else None
            note(name, mod.name, disabled=have, listing=listing)

    for mod_id, problems in unresolved(mods, conf).items():
        mod = next((m for m in mods if m.id == mod_id), None)
        by = mod.name if mod else mod_id
        for ref, provider in problems:
            if provider is not None:
                note(provider.name, by, disabled=provider)
                continue
            if is_foreign(ref):
                note(ref, by, foreign=True)
                continue
            listing = listing_for_reference(ref, catalog)
            if listing is not None:
                have = resolve(listing["name"], index)
                if have is not None and have.enabled:
                    continue     # it's installed, just under a different DLL name
                note(listing["name"], by, disabled=have, listing=listing)
            else:
                note(ref, by)
    return sorted(found.values(), key=lambda e: e["name"].lower())


def dependents(mod, mods, catalog=None):
    """Enabled mods that need `mod` - the warning before disabling or removing it."""
    keys = {modlinks.fold(k) for k in (mod.id, mod.name, mod.source_id) if k}
    keys.update(modlinks.fold(Path(a).stem) for a in mod.assemblies)
    out = []
    for other in mods:
        if other is mod or not other.enabled:
            continue
        names = {modlinks.fold(n) for n in dependencies_of(other, catalog)}
        for _, refs in references(other):
            names.update(modlinks.fold(r) for r in refs)
        if names & keys:
            out.append(other)
    return out


# ------------------------------------------------------------------ tree

def tree(mod, mods, conf, catalog=None, max_depth=6):
    """Nested dependency tree: {'label', 'ok', 'note', 'children'}."""
    index = installed_index(mods)

    def build(current_name, current_deps, depth, seen):
        children = []
        if depth >= max_depth:
            return children
        for name in current_deps:
            key = modlinks.fold(name)
            have = resolve(name, index)
            listing = catalog.get(name) if catalog is not None else None
            if have is None:
                note, ok = ("not installed" if listing else "not in ModLinks"), False
            elif not have.enabled:
                note, ok = "installed but off", False
            else:
                note, ok = "", True
            node = {"label": listing["name"] if listing else name, "ok": ok,
                    "note": note, "children": []}
            if key not in seen:
                deps = []
                if have is not None:
                    deps = dependencies_of(have, catalog)
                elif listing:
                    deps = list(listing.get("dependencies") or [])
                node["children"] = build(name, deps, depth + 1, seen | {key})
            children.append(node)
        return children

    return build(mod.name, dependencies_of(mod, catalog), 0, {modlinks.fold(mod.name)})


def search_link(name):
    return "https://github.com/search?q=%s+hollow+knight+mod&type=repositories" % quote(name)
