"""ModLinks: the Hollow Knight community's mod index.

Every mod the community vouches for is listed in one XML file in the
hk-modding/modlinks repository - name, version, download link, SHA-256 and
dependencies - and the Modding API itself is listed in a second, ApiLinks.xml.
Both are small, so they are fetched whole and cached.

Which copy to read depends on the game. Hollow Knight now has two live
versions (1.5.78 and the 1.5.12620 update) whose mods are not
interchangeable, so the index is chosen to match the installed game, using
the same version map Lumafly publishes. If GitHub can't be reached, the
jsDelivr CDN mirror is tried, then whatever is cached.
"""

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from .. import config as cfg
from ..ui import VERSION

USER_AGENT = "vengefly/%s (+https://github.com/faarisaahmed/Vengefly)" % VERSION
CACHE_TTL = 6 * 3600
MAP_TTL = 24 * 3600

MAIN_BASE = "https://raw.githubusercontent.com/hk-modding/modlinks/main"
# Lumafly's map from game version to the modlinks revision built for it.
# Fetched fresh when possible; this copy is the fallback.
VERSION_MAP_URL = ("https://raw.githubusercontent.com/TheMulhima/Lumafly/"
                   "static-resources/ModLinks.json")
DEFAULT_MAP = {
    "default": MAIN_BASE,
    "1.5.12620.0": MAIN_BASE,
    "1.5.78.11833": ("https://raw.githubusercontent.com/hk-modding/modlinks/"
                     "6f68dbcce825b6b0e5464e36fd5ad10fc9ba72fb"),
    "1.4.3.2": ("https://raw.githubusercontent.com/FrostyTwilight/modlinks-1432/"
                "refs/heads/master"),
}
# New and recently updated mods, from Clazex/HKModLinksHistory.
HISTORY = {
    "new_week": "NewMods-Week", "new_month": "NewMods-Month",
    "updated_week": "UpdatedMods-Week", "updated_month": "UpdatedMods-Month",
}
HISTORY_URL = "https://raw.githubusercontent.com/Clazex/HKModLinksHistory/dist/%s.txt"
API_RELEASES = "https://api.github.com/repos/hk-modding/api/releases?per_page=30"

PLATFORM_KEYS = {"windows": "Windows", "macos": "Mac", "linux": "Linux"}
# Display order when browsing: what most people came for first.
TAG_ORDER = ("Gameplay", "Boss", "Expansion", "Utility", "Cosmetic", "Charm",
             "Accessibility", "Optimization", "Joke", "LLM-Assisted", "Library")


class SourceError(Exception):
    pass


class HashMismatch(SourceError):
    pass


# ------------------------------------------------------------ fetching

def _get(url, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def mirror_of(url):
    """The jsDelivr URL for a raw.githubusercontent.com file, or None.

    jsDelivr serves the same bytes from a CDN that stays reachable where
    GitHub's raw host is slow or blocked.
    """
    match = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/"
                     r"(?:refs/heads/)?([^/]+)/(.+)$", url)
    if not match:
        return None
    owner, repo, ref, path = match.groups()
    return "https://cdn.jsdelivr.net/gh/%s/%s@%s/%s" % (owner, repo, ref, path)


def _fetch_text(url, cache_name, ttl, force=False, timeout=30):
    """Text at `url`, cached as cache_name; mirror, then stale cache, on failure."""
    cache = cfg.CACHE_DIR / cache_name
    if not force and cache.exists() and time.time() - cache.stat().st_mtime < ttl:
        try:
            return cache.read_text(encoding="utf-8")
        except OSError:
            pass
    errors = []
    for candidate in (url, mirror_of(url)):
        if not candidate:
            continue
        try:
            text = _get(candidate, timeout=timeout).decode("utf-8-sig")
        except (urllib.error.URLError, OSError, ValueError) as error:
            errors.append(str(error))
            continue
        try:
            cfg.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            temporary = cache.with_suffix(".tmp")
            temporary.write_text(text, encoding="utf-8")
            os.replace(str(temporary), str(cache))
        except OSError:
            pass
        return text
    if cache.exists():
        try:
            return cache.read_text(encoding="utf-8")
        except OSError:
            pass
    raise SourceError("Could not reach %s (%s)." % (
        urllib.parse.urlparse(url).netloc, errors[0] if errors else "no response"))


def _cached_text(cache_name):
    try:
        return (cfg.CACHE_DIR / cache_name).read_text(encoding="utf-8")
    except OSError:
        return None


def normalise_game_version(version):
    """'1.5.12620' and '1.5.12620.0' are the same game."""
    parts = [p for p in str(version or "").strip().split(".") if p != ""]
    while len(parts) < 4:
        parts.append("0")
    return ".".join(parts[:4])


def version_map(force=False):
    try:
        text = _fetch_text(VERSION_MAP_URL, "modlinks-map.json", MAP_TTL, force, timeout=10)
        data = json.loads(text)
        if isinstance(data, dict) and data.get("default"):
            return data
    except (SourceError, ValueError):
        pass
    return dict(DEFAULT_MAP)


def links_base(conf, game_version, force=False):
    """The modlinks folder to read for this game version."""
    custom = (conf["modlinks_url"] or "").strip()
    if custom:
        return custom.rsplit("/", 1)[0] if custom.endswith(".xml") else custom.rstrip("/")
    mapping = version_map(force)
    if game_version:
        wanted = normalise_game_version(game_version)
        for key, base in mapping.items():
            if key != "default" and normalise_game_version(key) == wanted:
                return base.rstrip("/")
    return mapping.get("default", MAIN_BASE).rstrip("/")


def _cache_key(base):
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:10]


# ------------------------------------------------------------- parsing

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child(node, name):
    for child in node:
        if _local(child.tag) == name:
            return child
    return None


def _text(node, name):
    child = _child(node, name)
    return (child.text or "").strip() if child is not None and child.text else ""


def _items(node, outer, inner):
    holder = _child(node, outer)
    if holder is None:
        return []
    return [(c.text or "").strip() for c in holder
            if _local(c.tag) == inner and (c.text or "").strip()]


def _links(node):
    """{"all"|"windows"|"macos"|"linux": (url, sha256)} for a manifest."""
    out = {}
    single = _child(node, "Link")
    if single is not None and (single.text or "").strip():
        out["all"] = (single.text.strip(), (single.get("SHA256") or "").lower())
    multiple = _child(node, "Links")
    if multiple is not None:
        for key, tag in PLATFORM_KEYS.items():
            link = _child(multiple, tag)
            if link is not None and (link.text or "").strip():
                out[key] = (link.text.strip(), (link.get("SHA256") or "").lower())
    return out


def parse_modlinks(text):
    """Parse ModLinks.xml into a list of mod dicts."""
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError as error:
        raise SourceError("ModLinks.xml is damaged (%s)." % error)
    mods = []
    for manifest in root:
        if _local(manifest.tag) != "Manifest":
            continue
        name = _text(manifest, "Name")
        if not name:
            continue
        mods.append({
            "name": name,
            "description": " ".join(_text(manifest, "Description").split()),
            "version": _text(manifest, "Version"),
            "links": _links(manifest),
            "dependencies": _items(manifest, "Dependencies", "Dependency"),
            "integrations": _items(manifest, "Integrations", "Integration"),
            "repository": _text(manifest, "Repository"),
            "issues": _text(manifest, "Issues"),
            "tags": _items(manifest, "Tags", "Tag"),
            "authors": _items(manifest, "Authors", "Author"),
        })
    return mods


def parse_apilinks(text):
    """ApiLinks.xml -> {"version": int, "links": {...}, "files": [...]}."""
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError as error:
        raise SourceError("ApiLinks.xml is damaged (%s)." % error)
    manifest = _child(root, "Manifest")
    if manifest is None:
        raise SourceError("ApiLinks.xml has no manifest.")
    try:
        version = int(_text(manifest, "Version") or 0)
    except ValueError:
        version = 0
    return {"version": version, "links": _links(manifest),
            "files": _items(manifest, "Files", "File")}


# ------------------------------------------------------------ the index

class Index:
    """The mod list for one game version, with lookups."""

    def __init__(self, mods, base):
        self.mods = mods
        self.base = base
        self.by_name = {m["name"].lower(): m for m in mods}
        self._folded = {}
        for mod in mods:
            self._folded.setdefault(fold(mod["name"]), mod)

    def get(self, name):
        if not name:
            return None
        return self.by_name.get(name.lower()) or self._folded.get(fold(name))

    def __iter__(self):
        return iter(self.mods)

    def __len__(self):
        return len(self.mods)


_memory = {}


def fetch(conf, game_version=None, force=False):
    """The ModLinks index for this game version. Falls back to cache offline."""
    base = links_base(conf, game_version, force)
    if base in _memory and not force:
        return _memory[base]
    text = _fetch_text(base + "/ModLinks.xml", "modlinks-%s.xml" % _cache_key(base),
                       CACHE_TTL, force)
    index = Index(parse_modlinks(text), base)
    _memory[base] = index
    return index


def cached(conf, game_version=None):
    """Whatever index is already on disk, without touching the network.

    Used for keystroke-time completion and startup, where blocking on a
    request is worse than offering nothing.
    """
    custom = (conf["modlinks_url"] or "").strip()
    try:
        mapping = json.loads(_cached_text("modlinks-map.json") or "null") or DEFAULT_MAP
    except ValueError:
        mapping = DEFAULT_MAP
    if custom:
        base = custom.rsplit("/", 1)[0] if custom.endswith(".xml") else custom.rstrip("/")
    else:
        base = mapping.get("default", MAIN_BASE)
        if game_version:
            wanted = normalise_game_version(game_version)
            for key, value in mapping.items():
                if key != "default" and normalise_game_version(key) == wanted:
                    base = value
        base = base.rstrip("/")
    if base in _memory:
        return _memory[base]
    text = _cached_text("modlinks-%s.xml" % _cache_key(base))
    if not text:
        return None
    try:
        index = Index(parse_modlinks(text), base)
    except SourceError:
        return None
    _memory[base] = index
    return index


def api_manifest(conf, game_version=None, force=False):
    base = links_base(conf, game_version, force)
    text = _fetch_text(base + "/ApiLinks.xml", "apilinks-%s.xml" % _cache_key(base),
                       CACHE_TTL, force)
    manifest = parse_apilinks(text)
    manifest["base"] = base
    return manifest


def api_release(game_version, build, timeout=15):
    """The newest Modding API release on GitHub built for this game version.

    ApiLinks.xml can lag a game update by days; the API's own releases are
    tagged '<game version>-<api version>', and GitHub publishes a SHA-256 for
    every asset, so the download is still verified. Returns a manifest like
    api_manifest's, or None.
    """
    if not game_version:
        return None
    wanted = normalise_game_version(game_version)
    try:
        request = urllib.request.Request(API_RELEASES, headers={
            "User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            releases = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    words = {"windows": ("windows", "win"), "macos": ("macos", "mac"),
             "linux": ("linux",)}.get(build, ())
    best = None
    for release in releases if isinstance(releases, list) else []:
        tag = release.get("tag_name") or ""
        if release.get("draft") or "-" not in tag:
            continue
        game, _, api = tag.rpartition("-")
        if normalise_game_version(game) != wanted or not api.isdigit():
            continue
        for asset in release.get("assets") or []:
            name = (asset.get("name") or "").lower()
            if not name.endswith(".zip") or not any(w in name for w in words):
                continue
            digest = asset.get("digest") or ""
            sha = digest.split(":", 1)[1] if digest.startswith("sha256:") else ""
            candidate = {"version": int(api), "links": {build: (
                asset.get("browser_download_url"), sha.lower())}, "files": [],
                "base": "github releases", "tag": tag}
            if best is None or candidate["version"] > best["version"]:
                best = candidate
    return best


# ------------------------------------------------------------ helpers

def fold(text):
    """Comparable form: lowercase letters and digits only."""
    return "".join(c for c in str(text).lower() if c.isalnum())


def link_for(mod, build):
    """(url, sha256) for the build the game is, or (None, None)."""
    links = mod.get("links") or {}
    if build in links:
        return links[build]
    if "all" in links:
        return links["all"]
    return None, None


def version_key(version):
    """'1.10.2' -> (1, 10, 2), so versions compare as numbers, not strings.

    Anything non-numeric after the numbers (a '-beta' tail, say) sorts below
    the same release.
    """
    text = str(version or "").strip().lstrip("vV")
    head = re.split(r"[-+ ]", text, 1)[0]
    numbers = [int(n) for n in re.findall(r"\d+", head)]
    while numbers and numbers[-1] == 0:
        numbers.pop()                       # 1.2 == 1.2.0.0
    pre = 0 if re.search(r"-(alpha|beta|rc|pre|preview)", text, re.I) else 1
    return tuple(numbers), pre


def is_newer(candidate, current):
    """True only if `candidate` is a strictly later version than `current`."""
    if not candidate or not current:
        return False
    return version_key(candidate) > version_key(current)


def same_version(a, b):
    return bool(a and b) and version_key(a)[0] == version_key(b)[0]


def closure(index, mod, skip=None):
    """Every mod `mod` needs, dependencies first, itself last.

    `skip(name)` returns True for dependencies already satisfied, which stops
    the walk there. Returns (ordered mods, [names not in ModLinks]).
    """
    ordered, missing, seen = [], [], set()

    def visit(current, depth):
        key = current["name"].lower()
        if key in seen or depth > 16:
            return
        seen.add(key)
        for name in current.get("dependencies") or []:
            if skip and skip(name):
                continue
            found = index.get(name)
            if found is None:
                if name not in missing:
                    missing.append(name)
                continue
            visit(found, depth + 1)
        ordered.append(current)

    visit(mod, 0)
    return ordered, missing


def dependents(index, name):
    """ModLinks mods that list `name` as a dependency - a popularity signal
    for libraries, and the warning before removing one."""
    target = name.lower()
    return [m for m in index if any(d.lower() == target for d in m.get("dependencies") or [])]


def search(index, query, limit=40):
    """Rank mods by how well they match a free-text query.

    Word-aware ("damage numbers" finds ShowDamageNumbers), and `#tag` or
    `tag:boss` filters by ModLinks tag.
    """
    query = query.strip().lower()
    tags = set(re.findall(r"(?:#|tag:)([\w-]+)", query))
    query = re.sub(r"(?:#|tag:)[\w-]+", " ", query).strip()
    words = [w for w in re.split(r"[\s_\-]+", query) if w]
    folded = "".join(words)
    scored = []
    for mod in index:
        mod_tags = {t.lower() for t in mod.get("tags") or []}
        if tags and not tags & mod_tags:
            continue
        if not words:
            scored.append((0, mod["name"].lower(), mod))
            continue
        compact = fold(mod["name"])
        authors = " ".join(mod.get("authors") or []).lower()
        description = (mod.get("description") or "").lower()
        if folded == compact:
            score = 0
        elif compact.startswith(folded):
            score = 1
        elif folded in compact:
            score = 2
        elif all(w in compact for w in words):
            score = 3
        elif folded in fold(authors):
            score = 4
        elif all(w in description or w in " ".join(mod_tags) or w in compact
                 for w in words):
            score = 5
        else:
            continue
        scored.append((score, mod["name"].lower(), mod))
    scored.sort(key=lambda row: row[:2])
    return [row[2] for row in scored[:limit]]


def primary_tag(mod):
    tags = mod.get("tags") or []
    for tag in TAG_ORDER:
        if tag in tags and tag not in ("LLM-Assisted",):
            return tag
    return tags[0] if tags else "Other"


def browse(index):
    """Every mod, grouped by its main tag, libraries last."""
    def order(mod):
        tag = primary_tag(mod)
        rank = TAG_ORDER.index(tag) if tag in TAG_ORDER else len(TAG_ORDER) - 1
        return (rank, mod["name"].lower())
    return sorted(index, key=order)


# ------------------------------------------------------------ history

def history(force=False):
    """{"new_week": set(names), ...} of recent ModLinks changes; {} offline."""
    out = {}
    for key, name in HISTORY.items():
        try:
            text = _fetch_text(HISTORY_URL % name, "history-%s.txt" % name,
                               CACHE_TTL, force, timeout=8)
        except SourceError:
            continue
        out[key] = {line.strip().lower() for line in text.splitlines() if line.strip()}
    return out


def cached_history():
    out = {}
    for key, name in HISTORY.items():
        text = _cached_text("history-%s.txt" % name)
        if text:
            out[key] = {line.strip().lower() for line in text.splitlines() if line.strip()}
    return out


# ----------------------------------------------------------- downloads

def mirrored(url, conf):
    """Route GitHub downloads through the configured mirror, if any.

    Safe because every download is checked against ModLinks' SHA-256.
    """
    prefix = (conf["github_mirror"] or "").strip() if conf is not None else ""
    if prefix and re.match(r"https://(github\.com|raw\.githubusercontent\.com)/", url):
        if "{url}" in prefix:
            return prefix.replace("{url}", url)
        return prefix.rstrip("/") + "/" + url
    return url


def _filename(response, url):
    disposition = response.headers.get("Content-Disposition") or ""
    match = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", disposition, re.I)
    if match:
        return os.path.basename(urllib.parse.unquote(match.group(1)))
    return os.path.basename(urllib.parse.urlparse(response.geturl() or url).path) or "download"


def download(url, folder, sha256="", on_progress=None, conf=None):
    """Stream `url` into `folder`, verify it, and return the file's path.

    Written to a .part file first and only renamed once complete and - when
    ModLinks gave a hash - matching it, so a dropped connection or a swapped
    file can never be mistaken for a mod.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(mirrored(url, conf), headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    partial = folder / ".download.part"
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            name = _filename(response, url)
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            with open(partial, "wb") as handle:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    handle.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    if on_progress:
                        on_progress(done, total)
        if total and done < total:
            raise SourceError("The download stopped early (%d of %d bytes)." % (done, total))
        if sha256 and digest.hexdigest().lower() != sha256.lower():
            raise HashMismatch(
                "The download doesn't match the SHA-256 in ModLinks, so it was thrown "
                "away. The mod's author may have replaced the file; try again later.")
        target = folder / name
        os.replace(str(partial), str(target))
        return target
    except urllib.error.HTTPError as error:
        raise SourceError("Download failed: HTTP %s from %s." % (
            error.code, urllib.parse.urlparse(url).netloc))
    except (urllib.error.URLError, OSError) as error:
        raise SourceError("Download failed: %s" % getattr(error, "reason", error))
    finally:
        if partial.exists():
            try:
                partial.unlink()
            except OSError:
                pass


def is_archive(path):
    return Path(path).suffix.lower() == ".zip" and zipfile.is_zipfile(str(path))
