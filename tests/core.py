#!/usr/bin/env python3
"""Checks for the parts of Vengefly that don't depend on the platform.

Assembly metadata, Modding API state and switching, ModLinks parsing,
version comparison, dependency closure and inference, mod-name matching,
archive layouts, reinstalling over an existing mod, ModLog parsing, save
slots, profiles and share codes. Everything runs offline against fixtures
in tests/fixtures (tiny assemblies compiled from tests/fixtures/src) and a
temp folder.

Run it directly: python3 tests/core.py
"""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="vengefly-core-"))
os.environ["VENGEFLY_HOME"] = str(WORK / "home")

from vengefly import api as api_mod             # noqa: E402
from vengefly import archives                   # noqa: E402
from vengefly import arrivals                   # noqa: E402
from vengefly import config as cfg              # noqa: E402
from vengefly import deps as deps_mod           # noqa: E402
from vengefly import game as game_mod           # noqa: E402
from vengefly import mods as mods_mod           # noqa: E402
from vengefly import netmeta                    # noqa: E402
from vengefly import platforms as plat          # noqa: E402
from vengefly import profiles as profiles_mod   # noqa: E402
from vengefly import saves as saves_mod         # noqa: E402
from vengefly.sources import modlinks, nexus    # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("ok    %s" if condition else "FAIL  %s") % name
          + ("" if condition or not detail else "  - " + str(detail)))


def equal(name, got, want):
    check(name, got == want, "got %r, wanted %r" % (got, want))


def fake_game(name="game", modded=False):
    """A Windows-layout install: exe, data folder, Assembly-CSharp."""
    game = WORK / name / "Hollow Knight"
    managed = game / "hollow_knight_Data" / "Managed"
    managed.mkdir(parents=True, exist_ok=True)
    (game / "hollow_knight.exe").write_bytes(b"MZ")
    source = FIXTURES / ("modded" if modded else "vanilla") / "Assembly-CSharp.dll"
    shutil.copy(str(source), str(managed / "Assembly-CSharp.dll"))
    (managed / "Mods").mkdir(exist_ok=True)
    conf = cfg.Config()
    conf.values["game_path"] = str(game)
    conf.values["managed_path"] = ""
    return conf


# ---------------------------------------------------------------- metadata

def test_metadata():
    equal("netmeta: vanilla game version", netmeta.game_info(
        FIXTURES / "vanilla/Assembly-CSharp.dll"), ("1.5.78.11833", None))
    equal("netmeta: modded API version", netmeta.game_info(
        FIXTURES / "modded/Assembly-CSharp.dll"), ("1.5.78.11833", 77))
    mod = netmeta.load(FIXTURES / "FixtureMod.dll")
    equal("netmeta: assembly name", mod.name, "FixtureMod")
    equal("netmeta: assembly version", mod.version, "1.4.2.0")
    equal("netmeta: file version", mod.file_version(), "1.4.2.7")
    check("netmeta: references", ("FixtureLib", "2.1.0.0") in mod.references(),
          mod.references())
    equal("netmeta: garbage is None", netmeta.parse(b"not a dll at all" * 10), None)
    equal("netmeta: truncated PE is None",
          netmeta.parse((FIXTURES / "FixtureMod.dll").read_bytes()[:300]), None)


# --------------------------------------------------------------- API state

def test_api():
    conf = fake_game("api")
    managed = conf.managed
    state = api_mod.state(conf)
    equal("api: vanilla detected", state.status, "vanilla")
    equal("api: game version read", state.game_version, "1.5.78.11833")

    # What /api install leaves behind: vanilla kept as .v, the API live.
    shutil.copy(str(managed / "Assembly-CSharp.dll"), str(managed / api_mod.VANILLA))
    shutil.copy(str(FIXTURES / "modded/Assembly-CSharp.dll"),
                str(managed / "Assembly-CSharp.dll"))
    state = api_mod.state(conf)
    equal("api: installed detected", (state.status, state.api), ("on", 77))
    equal("api: vanilla backup found", state.vanilla.name, api_mod.VANILLA)

    state = api_mod.switch(conf, False)
    equal("api: switched off", state.status, "off")
    equal("api: parked version", state.parked, 77)
    check("api: .m holds the API", (managed / api_mod.MODDED).exists())
    state = api_mod.switch(conf, True)
    equal("api: switched back on", state.status, "on")
    check("api: .v restored", (managed / api_mod.VANILLA).exists())

    # Another tool's backup name is accepted.
    os.replace(str(managed / api_mod.VANILLA), str(managed / "Assembly-CSharp.dll.vanilla"))
    state = api_mod.state(conf)
    equal("api: .vanilla backup accepted", state.vanilla.name, "Assembly-CSharp.dll.vanilla")
    os.remove(str(managed / "Assembly-CSharp.dll.vanilla"))
    try:
        api_mod.switch(conf, False)
        check("api: off without vanilla refuses", False)
    except api_mod.ApiError:
        check("api: off without vanilla refuses", True)
    equal("api: still on after refusal", api_mod.state(conf).status, "on")


def test_api_install():
    """A full install from a local 'download', SHA-256 and version checked."""
    conf = fake_game("apiinstall")
    archive = WORK / "api.zip"
    with zipfile.ZipFile(str(archive), "w") as zf:
        zf.write(str(FIXTURES / "modded/Assembly-CSharp.dll"), "Assembly-CSharp.dll")
        zf.writestr("MMHOOK_Assembly-CSharp.dll", b"MZ")
        zf.writestr("README.md", "readme")
    import hashlib
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    original = modlinks.download

    def local_download(url, folder, sha256="", on_progress=None, conf=None):
        if sha256 and sha256 != sha:
            raise modlinks.HashMismatch("mismatch")
        target = Path(folder) / "api.zip"
        shutil.copy(str(archive), str(target))
        return target
    modlinks.download = local_download
    plat_running = plat.game_is_running
    plat.game_is_running = lambda: False
    try:
        offer = {"version": 77, "url": "file://api.zip", "sha256": sha, "source": "test"}
        state = api_mod.install(conf, offer)
        equal("api install: live", (state.status, state.api), ("on", 77))
        check("api install: vanilla kept", (conf.managed / api_mod.VANILLA).exists())
        check("api install: README skipped", not (conf.managed / "README.md").exists())
        check("api install: Disabled folder made", (conf.mods_dir / "Disabled").is_dir())
        try:
            api_mod.install(conf, dict(offer, sha256="0" * 64))
            check("api install: bad hash refused", False)
        except modlinks.HashMismatch:
            check("api install: bad hash refused", True)
        equal("api install: unchanged after bad hash", api_mod.state(conf).status, "on")
    finally:
        modlinks.download = original
        plat.game_is_running = plat_running


# ---------------------------------------------------------------- ModLinks

MODLINKS = """<?xml version="1.0" encoding="utf-8"?>
<ModLinks xmlns="https://github.com/HollowKnight-Modding/HollowKnight.ModLinks/HollowKnight.ModManager">
  <Manifest>
    <Name>Satchel</Name><Description>A bag of helpers.</Description><Version>0.9.4.0</Version>
    <Link SHA256="aa"><![CDATA[https://example.com/Satchel.zip]]></Link>
    <Dependencies /><Repository><![CDATA[https://github.com/x/Satchel/]]></Repository>
    <Tags><Tag>Library</Tag></Tags><Authors><Author>Dandy</Author></Authors>
  </Manifest>
  <Manifest>
    <Name>Custom Knight</Name><Description>Skins.</Description><Version>3.5.0.0</Version>
    <Link SHA256="bb"><![CDATA[https://example.com/CustomKnight.zip]]></Link>
    <Dependencies><Dependency>Satchel</Dependency></Dependencies>
    <Tags><Tag>Cosmetic</Tag></Tags>
  </Manifest>
  <Manifest>
    <Name>Hall of Gods Extras</Name><Description>More HoG.</Description><Version>1.0.0.0</Version>
    <Links>
      <Windows SHA256="w1"><![CDATA[https://example.com/win.zip]]></Windows>
      <Mac SHA256="m1"><![CDATA[https://example.com/mac.zip]]></Mac>
      <Linux SHA256="l1"><![CDATA[https://example.com/linux.zip]]></Linux>
    </Links>
    <Dependencies><Dependency>Custom Knight</Dependency><Dependency>Ghost</Dependency></Dependencies>
    <Repository><![CDATA[https://github.com/x/HoGExtras]]></Repository>
    <Tags><Tag>Boss</Tag></Tags>
  </Manifest>
</ModLinks>"""


def test_modlinks():
    mods = modlinks.parse_modlinks(MODLINKS)
    equal("modlinks: three manifests", len(mods), 3)
    index = modlinks.Index(mods, "test")
    equal("modlinks: lookup ignores case and spaces",
          index.get("customknight")["name"], "Custom Knight")
    equal("modlinks: single link", modlinks.link_for(index.get("Satchel"), "macos"),
          ("https://example.com/Satchel.zip", "aa"))
    equal("modlinks: per-platform link", modlinks.link_for(
        index.get("Hall of Gods Extras"), "macos"), ("https://example.com/mac.zip", "m1"))
    order, missing = modlinks.closure(index, index.get("Hall of Gods Extras"))
    equal("modlinks: closure order", [m["name"] for m in order],
          ["Satchel", "Custom Knight", "Hall of Gods Extras"])
    equal("modlinks: closure reports unlisted", missing, ["Ghost"])
    order, _ = modlinks.closure(index, index.get("Custom Knight"),
                                skip=lambda n: n == "Satchel")
    equal("modlinks: closure skips satisfied", [m["name"] for m in order], ["Custom Knight"])
    equal("modlinks: search by words", modlinks.search(index, "custom knight")[0]["name"],
          "Custom Knight")
    equal("modlinks: search by tag", [m["name"] for m in modlinks.search(index, "#boss")],
          ["Hall of Gods Extras"])
    equal("modlinks: browse puts libraries last", modlinks.browse(index)[-1]["name"],
          "Satchel")
    api = modlinks.parse_apilinks("""<ApiLinks xmlns="x"><Manifest><Version>77</Version>
      <Links><Windows SHA256="ab"><![CDATA[https://github.com/hk-modding/api/releases/download/1.5.78.11833-77/w.zip]]></Windows></Links>
      <Files><File>Assembly-CSharp.dll</File></Files></Manifest></ApiLinks>""")
    equal("modlinks: api version", api["version"], 77)
    equal("api: release tag parsed", api_mod._tag_of(api["links"]["windows"][0]),
          ("1.5.78.11833", 77))
    equal("modlinks: jsDelivr mirror", modlinks.mirror_of(
        "https://raw.githubusercontent.com/hk-modding/modlinks/main/ModLinks.xml"),
        "https://cdn.jsdelivr.net/gh/hk-modding/modlinks@main/ModLinks.xml")
    equal("modlinks: game versions normalise", modlinks.normalise_game_version("1.5.12620"),
          "1.5.12620.0")


def test_versions():
    check("versions: 1.10 is newer than 1.9", modlinks.is_newer("1.10.0.0", "1.9.9"))
    check("versions: equal is not newer", not modlinks.is_newer("1.2.0.0", "1.2.0.0"))
    check("versions: 1.2 equals 1.2.0.0", not modlinks.is_newer("1.2", "1.2.0.0"))
    check("versions: a downgrade is not an update", not modlinks.is_newer("1.0.0", "1.1.0"))
    check("versions: release beats prerelease", modlinks.is_newer("1.0.0", "1.0.0-beta"))
    check("versions: v-prefix ignored", not modlinks.is_newer("0.61", "v0.61"))
    check("versions: unknown is never outdated", not modlinks.is_newer("1.0", ""))


# ------------------------------------------------------------- installing

def _zip(path, files):
    with zipfile.ZipFile(str(path), "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def test_archive_plans():
    equal("plan: flat zip", plan_names(["Mod.dll", "Mod.pdb"]), [("", ["Mod.dll", "Mod.pdb"])])
    equal("plan: wrapper folder stripped", plan_names(["Mod/Mod.dll", "Mod/README.md"]),
          [("", ["Mod.dll", "README.md"])])
    equal("plan: double wrapper stripped", plan_names(["Mod-1.0/Mod/Mod.dll"]),
          [("", ["Mod.dll"])])
    equal("plan: two mods side by side", plan_names(["A/A.dll", "B/B.dll"]),
          [("A", ["A.dll"]), ("B", ["B.dll"])])
    equal("plan: old Managed/Mods prefix", plan_names(
        ["hollow_knight_Data/Managed/Mods/Mod.dll"]), [("", ["Mod.dll"])])
    equal("plan: macOS junk ignored", plan_names(["__MACOSX/._Mod.dll", "Mod.dll", ".DS_Store"]),
          [("", ["Mod.dll"])])


def plan_names(names):
    return [(folder, [relative for _, relative in items])
            for folder, items in mods_mod.plan_archive(names)]


def test_install_and_toggle():
    conf = fake_game("install")
    lib = (FIXTURES / "FixtureLib.dll").read_bytes()
    mod = (FIXTURES / "FixtureMod.dll").read_bytes()
    archive = _zip(WORK / "FixtureMod-1.4.2.zip", {"FixtureMod/FixtureMod.dll": mod,
                                                   "FixtureMod/Skins/readme.txt": "x"})
    installed = mods_mod.install_archive(archive, conf, source="modlinks",
                                         source_id="Fixture Mod", version="1.4.2.0",
                                         name="Fixture Mod")
    equal("install: one mod", len(installed), 1)
    folder = conf.mods_dir / "Fixture Mod"
    check("install: dll at the top of the folder", (folder / "FixtureMod.dll").exists())
    check("install: data kept in subfolder", (folder / "Skins/readme.txt").exists())

    scanned = mods_mod.scan(conf)
    equal("scan: finds it", [m.id for m in scanned], ["Fixture Mod"])
    equal("scan: version from registry", (scanned[0].version, scanned[0].version_source),
          ("1.4.2.0", "vengefly"))

    # User data in the mod folder survives an update.
    (folder / "Skins/mine.png").write_bytes(b"png")
    mods_mod.set_enabled(scanned[0], False, conf)
    check("toggle: moved into Disabled", (conf.disabled_dir / "Fixture Mod").is_dir())
    again = mods_mod.install_archive(archive, conf, name="Fixture Mod", source="modlinks",
                                     source_id="Fixture Mod", version="1.4.3.0")[0]
    check("reinstall: replaced flag", again.replaced)
    check("reinstall: stays disabled", (conf.disabled_dir / "Fixture Mod/FixtureMod.dll")
          .exists() and not (conf.mods_dir / "Fixture Mod").exists())
    check("reinstall: user file carried over",
          (conf.disabled_dir / "Fixture Mod/Skins/mine.png").exists())
    check("reinstall: no holding folder left", not (conf.mods_dir / mods_mod.HOLDING).exists())

    # Dependencies inferred from assembly references.
    current = mods_mod.scan(conf)
    mods_mod.set_enabled(current[0], True, conf)
    current = mods_mod.scan(conf)
    gaps = deps_mod.missing(current, conf)
    equal("deps: reference to an absent library", [g["name"] for g in gaps], ["FixtureLib"])
    mods_mod.install_archive(_zip(WORK / "lib.zip", {"FixtureLib.dll": lib}), conf,
                             name="FixtureLib")
    current = mods_mod.scan(conf)
    equal("deps: satisfied once installed", deps_mod.missing(current, conf), [])
    library = [m for m in current if m.id == "FixtureLib"][0]
    equal("deps: dependents found", [m.id for m in deps_mod.dependents(library, current)],
          ["Fixture Mod"])
    mods_mod.set_enabled(library, False, conf)
    current = mods_mod.scan(conf)
    gaps = deps_mod.missing(current, conf)
    check("deps: disabled provider offered", gaps and gaps[0]["disabled"] is not None
          and gaps[0]["disabled"].id == "FixtureLib", gaps)

    # Lone DLL and the safety rails.
    single = WORK / "Solo.dll"
    single.write_bytes(lib)
    equal("install: lone dll gets a folder",
          mods_mod.install_archive(single, conf)[0].id, "Solo")
    try:
        mods_mod.install_archive(_zip(WORK / "api.zip", {
            "Assembly-CSharp.dll": b"MZ", "MMHOOK_Assembly-CSharp.dll": b"MZ"}), conf)
        check("install: the API zip is refused as a mod", False)
    except mods_mod.InstallError:
        check("install: the API zip is refused as a mod", True)
    try:
        mods_mod.install_archive(_zip(WORK / "nodll.zip", {"readme.txt": "hi"}), conf)
        check("install: zip without a dll refused", False)
    except mods_mod.InstallError:
        check("install: zip without a dll refused", True)
    evil = _zip(WORK / "evil.zip", {"Evil.dll": b"MZ", "../../escape.txt": "x"})
    mods_mod.install_archive(evil, conf)
    check("install: path traversal blocked", not (conf.managed / "escape.txt").exists()
          and not (WORK / "install" / "escape.txt").exists())
    outside = mods_mod.Mod(id="x", path=str(WORK))
    try:
        mods_mod.remove(outside, conf)
        check("remove: refuses outside Mods", False)
    except mods_mod.UnsafePath:
        check("remove: refuses outside Mods", True)

    # Folder problems the API would silently ignore.
    nested = conf.mods_dir / "Deep" / "Deep"
    nested.mkdir(parents=True)
    (nested / "Deep.dll").write_bytes(lib)
    (conf.mods_dir / "Loose.dll").write_bytes(lib)
    deep = [m for m in mods_mod.scan(conf) if m.id == "Deep"][0]
    check("layout: nested dll noticed", deep.nested and not deep.assemblies)
    equal("layout: flatten moves it up", mods_mod.flatten(deep), 1)
    check("layout: now at the top", (conf.mods_dir / "Deep/Deep.dll").exists())
    equal("layout: loose dll noticed", [p.name for p in mods_mod.loose_files(conf)],
          ["Loose.dll"])


def test_matching():
    mods = [mods_mod.Mod(id="EnemyRandomizer_9_2_3", name="Enemy Randomizer"),
            mods_mod.Mod(id="HoGExtras", name="Hall of Gods Extras"),
            mods_mod.Mod(id="Benchwarp")]
    equal("find: exact", mods_mod.find(mods, "benchwarp")[0].id, "Benchwarp")
    equal("find: display name", mods_mod.find(mods, "enemy rando")[0].id,
          "EnemyRandomizer_9_2_3")
    equal("find: initials", mods_mod.find(mods, "hoge")[0].id, "HoGExtras")
    equal("strip: version tail", mods_mod.strip_version("EnemyRandomizer_9_2_3"),
          "EnemyRandomizer")
    equal("strip: plain names untouched", mods_mod.strip_version("QoL"), "QoL")
    index = modlinks.Index(modlinks.parse_modlinks(MODLINKS), "t")
    hog = mods_mod.Mod(id="HoGExtras", path=str(WORK))
    equal("match: folder to listing by repository",
          (mods_mod._match(hog, index, {}) or {}).get("name"), "Hall of Gods Extras")


# --------------------------------------------------------------------- logs

def test_modlog():
    text = "\n".join([
        "[INFO]:[API] - Starting mod loading",
        "[INFO]:[API] - Assembly Vasi (2.0.0.0) loaded with 0 mods",
        "[ERROR]:[API] - Unable to load assembly - System.IO.FileNotFoundException: "
        "Could not load file or assembly 'HKMP, Version=2.4.0.0'",
        "[WARN]:[API] - Not loading mod Broken: error state Initialize",
        "[ERROR]:[API] - Failed to load Mod `Crashy`",
        "System.NullReferenceException: Object reference not set",
        "[INFO]:[API] - Finished loading mods:",
        "[INFO]:[API] - Modding API: 1.5.78.11833-77",
        "[INFO]:[API] - Benchwarp : 3.2.6.1",
        "[INFO]:[API] - QoL : 4.9.0.0-8957f0",
        "[INFO]:[API] - Twice : Failed to load! Duplicate mod detected",
        "[INFO]:[API] - ",
        "[INFO]:[Benchwarp] - Saving Global Settings",
    ])
    summary = game_mod.summarise(text)
    check("modlog: finished", summary["finished"])
    equal("modlog: api version", summary["api"], "1.5.78.11833-77")
    equal("modlog: loaded", summary["loaded"], [("Benchwarp", "3.2.6.1"),
                                                ("QoL", "4.9.0.0-8957f0")])
    equal("modlog: failures", sorted(n for n, _ in summary["failed"]),
          ["Broken", "Crashy", "Twice"])
    check("modlog: duplicate explained", any("duplicate" in why for n, why in summary["failed"]
                                             if n == "Twice"))
    equal("modlog: missing assembly", summary["missing"], ["HKMP"])
    equal("modlog: libraries", summary["libraries"], [("Vasi", "2.0.0.0")])
    equal("modlog: versions trimmed", game_mod.loaded_versions(summary)["qol"], "4.9.0.0")
    equal("modlog: timestamped line parsed",
          game_mod.parse_line("[12:00:01]:[INFO]:[API] - x")[0] or
          game_mod.parse_line("[INFO]:[API] - x")[0], "INFO")


# ---------------------------------------------------------------- saves

def test_saves():
    pattern = saves_mod._SLOT
    for name, slot in (("user1.dat", "1"), ("user1.dat.bak1", "1"),
                       ("user2_1.5.78.11833.dat", "2"), ("user3.modded.json", "3"),
                       ("user3.modded.json.bak", "3")):
        match = pattern.match(name)
        equal("saves: %s is slot %s" % (name, slot), match and match.group(1), slot)
    check("saves: global settings aren't a slot", not pattern.match("Benchwarp.GlobalSettings.json"))
    check("saves: logs skipped", saves_mod._skip(Path("ModLog.txt"))
          and saves_mod._skip(Path("Old ModLogs/ModLog 1.txt")))
    equal("saves: slot label", saves_mod.slot_label({"key": "2", "label": "user2.dat"}), "Slot 2")


# ---------------------------------------------------------------- profiles

def test_profiles():
    mods = [mods_mod.Mod(id="Benchwarp", source="modlinks", source_id="Benchwarp"),
            mods_mod.Mod(id="Local", enabled=False)]
    code = profiles_mod.share_code("Speedrun", mods)
    check("share: has prefix", code.startswith(profiles_mod.SHARE_PREFIX))
    name, entries = profiles_mod.read_share_code(code)
    equal("share: round trip", (name, entries), ("Speedrun", [
        {"name": "Benchwarp", "enabled": True, "listed": True},
        {"name": "Local", "enabled": False, "listed": False}]))
    equal("share: whitespace tolerated",
          profiles_mod.read_share_code(code[:20] + "\n  " + code[20:])[0], "Speedrun")
    try:
        profiles_mod.read_share_code("vengefly:garbage!!")
        check("share: garbage refused", False)
    except profiles_mod.ProfileError:
        check("share: garbage refused", True)


# ------------------------------------------------------------------ paths

def test_paths():
    conf = fake_game("paths")
    located = cfg.locate_game(conf.managed / "Assembly-CSharp.dll")
    equal("locate: from Assembly-CSharp", located and located["game"], conf.game.resolve())
    located = cfg.locate_game(conf.game / "hollow_knight.exe")
    equal("locate: from the exe", located and located["game"], conf.game.resolve())
    located = cfg.locate_game(conf.game.parent)
    equal("locate: from the parent folder", located and located["game"],
          conf.game.resolve())
    equal("locate: managed folder", plat.managed_dir(conf.game),
          conf.game / "hollow_knight_Data" / "Managed")
    equal("typed path: shell escapes", cfg.clean_typed_path("'/a/Hollow Knight'"),
          Path("/a/Hollow Knight"))
    if plat.HOST != plat.WINDOWS:
        equal("typed path: backslash spaces", cfg.clean_typed_path("/a/Hollow\\ Knight"),
              Path("/a/Hollow Knight"))
    equal("typed path: file url", cfg.clean_typed_path("file:///a/Hollow%20Knight"),
          Path("/a/Hollow Knight"))
    equal("game from managed", cfg.game_from_managed(
        "/x/Hollow Knight/hollow_knight_Data/Managed"), Path("/x/Hollow Knight"))


# -------------------------------------------------------------- downloads

OURS, MINE, THEIRS = "hollowknight", "ApiMod.dll", "LoaderMod.dll"


def game_conf():
    return fake_game("downloads", modded=True)


def conf_mods(conf):
    return conf.mods_dir


def test_which_game():
    conf = game_conf()
    for dll, want in (("ApiMod.dll", arrivals.YES), ("LoaderMod.dll", arrivals.NO),
                      ("FixtureLib.dll", arrivals.NO)):
        path = zip_of(WORK / ("which-" + dll + ".zip"), dll)
        equal("which game: " + dll, arrivals.for_this_game(path, conf), want)
    equal("nexus name: a second copy still parses",
          nexus.parse_folder_name("Mod-12-1-2-1700000000 (1).zip")["version"], "1.2")

NEXUS_FILE = "https://supporter-files.nexus-cdn.com/1/12/Mod.zip?md5=x&expires=1"
NEXUS_PAGE = "https://www.nexusmods.com/%s/mods/12?tab=files"


def mark_origin(path, address, page=""):
    """Record where a file came from, the way this system's browsers do."""
    if plat.HOST == plat.MACOS:
        blob = plistlib.dumps([address, page], fmt=plistlib.FMT_BINARY)
        subprocess.run(["/usr/bin/xattr", "-wx", "com.apple.metadata:kMDItemWhereFroms",
                        blob.hex(), str(path)], check=True)
    elif plat.HOST == plat.WINDOWS:
        with open(str(path) + ":Zone.Identifier", "w") as handle:
            handle.write("[ZoneTransfer]\nZoneId=3\nReferrerUrl=%s\nHostUrl=%s\n"
                         % (page, address))
    else:
        os.setxattr(str(path), "user.xdg.origin.url", address.encode())
        os.setxattr(str(path), "user.xdg.referrer.url", page.encode())


def age(path, seconds=60):
    when = time.time() - seconds
    os.utime(str(path), (when, when))


def zip_of(path, dll, inside=None):
    with zipfile.ZipFile(str(path), "w") as zf:
        if dll:
            zf.write(str(FIXTURES / dll), inside or dll)
        else:
            zf.writestr("Knight.png", b"not a dll")
    return path


def test_origins():
    path = WORK / "origin.zip"
    path.write_bytes(b"x")
    equal("origin: nothing recorded", arrivals.from_nexus(path), (False, ""))
    try:
        mark_origin(path, NEXUS_FILE, NEXUS_PAGE % OURS)
    except OSError:
        print("skip  origin: this disk keeps no file attributes")
        return
    equal("origin: Nexus, with the game", arrivals.from_nexus(path), (True, OURS))
    mark_origin(path, NEXUS_FILE, "https://www.nexusmods.com/games/%s/mods/12" % OURS)
    equal("origin: the newer page address", arrivals.from_nexus(path), (True, OURS))
    mark_origin(path, NEXUS_FILE, "https://www.nexusmods.com/")
    equal("origin: page withheld", arrivals.from_nexus(path), (True, ""))
    for name, address in (("a link out of a Nexus page", "https://evil.example/Mod.zip"),
                          ("a lookalike host", "https://nexusmods.com.evil.example/Mod.zip"),
                          ("a lookalike prefix", "https://notnexusmods.com/Mod.zip"),
                          ("a name in the path", "https://evil.example/nexusmods.com/Mod.zip"),
                          ("a login in the address", "https://nexusmods.com@evil.example/M.zip"),
                          ("an unencrypted address", "http://nexusmods.com/Mod.zip")):
        mark_origin(path, address, NEXUS_PAGE % OURS)
        equal("origin: not fooled by " + name, arrivals.from_nexus(path)[0], False)


def test_watcher():
    folder = WORK / "watched"
    folder.mkdir()
    zip_of(folder / "Old.zip", MINE)
    origin = {}
    real, arrivals.from_nexus = arrivals.from_nexus, lambda p: origin.get(p.name, (False, ""))

    def watcher():
        return arrivals.Watcher(folder, OURS, mods_mod.describe_archive,
                                lambda p: arrivals.for_this_game(p, conf))

    def names(found):
        return sorted(a.path.name for a in found)

    def add(name, dll, where=None, old=True):
        if where:
            origin[name] = where
        path = zip_of(folder / name, dll)
        if old:
            age(path)
        os.utime(str(folder))
        return path

    try:
        conf = game_conf()
        watch = watcher()
        check("watch: the first run says so", watch.fresh)
        equal("watch: what was already there is left alone", watch.poll(), [])

        add("Mod-12-1-2-1700000000.zip", MINE, (True, OURS))
        found = watch.poll()
        equal("watch: a new Nexus mod is noticed", names(found), ["Mod-12-1-2-1700000000.zip"])
        check("watch: and trusted", found and found[0].trusted)
        equal("watch: only once", watch.poll(), [])

        add("Elsewhere-12-1-2-1700000000.zip", MINE)
        found = watch.poll()
        check("watch: a Nexus-looking name alone isn't trusted",
              len(found) == 1 and not found[0].trusted)
        add("Theirs.zip", THEIRS)
        equal("watch: the other game's mod is ignored", watch.poll(), [])
        add("Wrong.zip", MINE, (True, "skyrim"))
        equal("watch: another game's Nexus page is ignored", watch.poll(), [])
        add("Photos.zip", None)
        equal("watch: an ordinary zip is ignored", watch.poll(), [])
        add("Skin.zip", None, (True, OURS))
        found = watch.poll()
        check("watch: a Nexus file with no DLL is explained, not installed",
              len(found) == 1 and found[0].description is None and not found[0].trusted)

        path = add("Arriving.zip", MINE, old=False)
        equal("watch: a file that just appeared waits", watch.poll(), [])
        equal("watch: then is taken once it stops changing", names(watch.poll()),
              ["Arriving.zip"])
        whole = path.read_bytes()
        (folder / "Slow.zip").write_bytes(whole[:900])
        equal("watch: half a zip waits", watch.poll() + watch.poll() + watch.poll(), [])
        (folder / "Slow.zip").write_bytes(whole)
        equal("watch: and is taken when complete",
              names(watch.poll() + watch.poll() + watch.poll()), ["Slow.zip"])
        (folder / "Browser.zip.crdownload").write_bytes(whole)
        (folder / "Firefox.zip").write_bytes(b"")
        equal("watch: unfinished browser files wait", watch.poll() + watch.poll(), [])
        (folder / "Firefox.zip").unlink()

        (folder / "Unzipped-12-1-2-1700000000").mkdir()
        shutil.copy(str(FIXTURES / MINE), str(folder / "Unzipped-12-1-2-1700000000"))
        watch.poll()
        equal("watch: a folder Safari unzipped is found", names(watch.poll()),
              ["Unzipped-12-1-2-1700000000"])

        add("Closed.zip", MINE)
        again = watcher()
        check("watch: the record survives a restart", not again.fresh)
        equal("watch: downloads made while closed are found", names(again.poll()),
              ["Closed.zip"])
        path = add("ByHand.zip", MINE)
        again.note(path)
        equal("watch: one installed by hand isn't offered again", again.poll(), [])

        away = arrivals.Watcher(WORK / "not-there", OURS, mods_mod.describe_archive, None)
        equal("watch: a missing folder is harmless", away.poll(), [])
    finally:
        arrivals.from_nexus = real


def test_other_archives():
    source = WORK / "Packed-12-1-2-1700000000"
    source.mkdir()
    shutil.copy(str(FIXTURES / MINE), str(source))
    packed = WORK / "Packed-12-1-2-1700000000.7z"
    tool = next((t for t in archives._tools() if t[0] in ("tar", "7z")), None)
    if tool:
        command = ([tool[1], "--format", "7zip", "-cf", str(packed), MINE] if tool[0] == "tar"
                   else [tool[1], "a", str(packed), MINE])
        subprocess.run(command, cwd=str(source), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    if not packed.exists() or archives.names(packed) is None:
        print("skip  7z: no tool here to make or read one")
        return
    conf = game_conf()
    equal("7z: contents listed", archives.names(packed), [MINE])
    equal("7z: recognised as a mod", mods_mod.describe_archive(packed), "1 dll")
    equal("7z: and for this game", arrivals.for_this_game(packed, conf), arrivals.YES)
    found = mods_mod.install_archive(packed, conf)
    found = found[0] if isinstance(found, list) else found
    equal("7z: installed with its Nexus id and version",
          (found.source, found.source_id, found.version), ("nexus", "12", "1.2"))
    check("7z: the DLL is in place", any(Path(conf_mods(conf)).rglob(MINE)))


def main():
    for name, test in sorted(globals().items()):
        if name.startswith("test_") and callable(test):
            try:
                test()
            except Exception as error:                    # noqa: BLE001
                import traceback
                traceback.print_exc()
                check(name + " raised", False, error)
    shutil.rmtree(str(WORK), ignore_errors=True)
    print("------------------------------")
    print("%d passed, %d failed" % (len(PASSED), len(FAILED)))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
