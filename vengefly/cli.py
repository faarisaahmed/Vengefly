"""The Vengefly command loop: dispatch, rendering, and every command."""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

from . import api as api_mod
from . import arrivals as arrivals_mod
from . import archives
from . import config as cfg
from . import deps as deps_mod
from . import doctor as doctor_mod
from . import game as game_mod
from . import keys
from . import mods as mods_mod
from . import picker
from . import platforms as plat
from . import prompt as prompt_mod
from . import saves as saves_mod
from . import selfupdate
from . import ui
from .config import Config, find_installs
from .profiles import Profiles, ProfileError, share_code, read_share_code
from .sources import modlinks, nexus
from .ui import ago as _ago, size as _bytes

PROMPT = "vengefly> "


class App:
    def __init__(self):
        self.conf = Config()
        self.profiles = Profiles()
        self._mods = None
        self._scanned_with = None
        self._state = None
        self._summary = False
        self.running = True
        # Set once the Modding API has been offered, so a "no" isn't re-asked
        # on every command for the rest of the session.
        self.asked_api = False
        self._watcher = None
        self.in_repl = False

    # ------------------------------------------------------------ state

    def api_state(self, refresh=False):
        if self._state is None or refresh:
            self._state = api_mod.state(self.conf)
        return self._state

    @property
    def game_version(self):
        state = self.api_state()
        return state.game_version or state.vanilla_game

    def catalog(self, force=False):
        """The ModLinks index for this game version. May hit the network."""
        return modlinks.fetch(self.conf, self.game_version, force=force)

    def cached_catalog(self):
        """The ModLinks index if it's on disk already; None otherwise."""
        return modlinks.cached(self.conf, self.game_version)

    def catalog_or_cache(self, quiet=False):
        """Fetch if possible, fall back to the cache, and say so."""
        try:
            return self.catalog()
        except modlinks.SourceError as error:
            cached = self.cached_catalog()
            if not quiet:
                ui.note(str(error) + (" Using the cached list." if cached else ""))
            return cached

    def last_run(self):
        if self._summary is False:
            self._summary = game_mod.log_summary(self.conf) if self.conf.configured else None
        return self._summary

    def mods(self, refresh=False):
        # Rescan when ModLinks arrives after the last scan, so mods that were
        # nameless offline get matched to their listings.
        catalog = self.cached_catalog()
        if self._mods is None or refresh or catalog is not self._scanned_with:
            self._mods = mods_mod.scan(self.conf, catalog,
                                       game_mod.loaded_versions(self.last_run()))
            self._scanned_with = catalog
        return self._mods

    def invalidate(self):
        self._mods = None
        self._state = None

    def require_game(self, api=True):
        if not self.conf.configured:
            if self.conf["game_path"] and relocate(self):
                if api:
                    ensure_api(self)
                return True
            ui.fail("No game path configured yet. Run " + ui.accent("/setup") + ".")
            return False
        if self.conf.managed is None or not plat.is_dir(self.conf.managed):
            ui.fail("Can't find the game's Managed folder. Run /setup again.")
            return False
        if api:
            ensure_api(self)
        return True

    def pick_mod(self, query, action="use"):
        """Resolve a user-typed name to one installed mod, asking if ambiguous."""
        matches = mods_mod.find(self.mods(), query)
        if not matches:
            ui.fail("No installed mod matching " + ui.bold(query) + ".")
            ui.info("/ls lists what's installed.")
            return None
        if len(matches) == 1:
            return matches[0]
        return ui.choose(
            "Which mod to %s?" % action,
            matches[:12],
            lambda m: ("%s %s" % (ui.state(m.enabled), m.name),
                       " ".join(x for x in (m.version, m.id) if x)),
        )

    def pending_updates(self, catalog=None):
        """{mod id: newer version} from the ModLinks index (cached by default).

        Pinned mods are left out. A version read from the DLL itself is only
        trusted to say "older" when ModLinks is strictly newer, which is the
        same rule Lumafly applies.
        """
        catalog = catalog if catalog is not None else self.cached_catalog()
        if catalog is None:
            return {}
        out = {}
        for mod in self.mods():
            if not mod.listed or not mod.version or mod.pinned:
                continue
            listing = catalog.get(mod.source_id)
            if listing and modlinks.is_newer(listing["version"], mod.version):
                out[mod.id] = listing["version"]
        return out

    # ------------------------------------------------------------ dispatch

    def dispatch(self, line):
        line = line.strip()
        if not line:
            return
        line = line.lstrip("/").strip()
        if not line:
            return
        parts = line.split()
        name, args = parts[0].lower(), parts[1:]

        handler = COMMANDS.get(name)
        if handler is None:
            suggestions = [c for c in COMMANDS if c.startswith(name)]
            ui.fail("Unknown command " + ui.bold("/" + name) + ".")
            if suggestions:
                ui.info("Did you mean: " + ", ".join("/" + s for s in sorted(suggestions)))
            else:
                ui.info("/help lists everything.")
            return
        self.guard(name, handler[0], self, args)

    @staticmethod
    def guard(name, action, *args):
        """Run one command, turning whatever goes wrong into a message."""
        try:
            action(*args)
        except (ProfileError, mods_mod.InstallError, mods_mod.UnsafePath,
                game_mod.LaunchError, modlinks.SourceError, api_mod.ApiError,
                nexus.NexusError) as error:
            ui.progress_done()
            ui.fail(str(error))
        except KeyboardInterrupt:
            ui.progress_done()
            print()
            ui.info("Cancelled.")
        except Exception as error:                    # noqa: BLE001 - see below
            # A bug in one command must not take down the session. Show enough
            # to report it, then carry on.
            print()
            ui.fail("%s: %s" % (type(error).__name__, error))
            ui.info("That's a bug in Vengefly, not your setup.")
            ui.info("Details: VENGEFLY_DEBUG=1 vengefly %s" % name)
            if os.environ.get("VENGEFLY_DEBUG"):
                import traceback
                traceback.print_exc()

    # ------------------------------------------------------------ downloads

    def watcher(self):
        """Keeps an eye on Downloads; None while that's off or has no point."""
        if not self.conf["watch_downloads"] or not self.conf.configured:
            return None
        folder = self.conf.downloads
        if self._watcher is None or self._watcher.folder != Path(folder):
            self._watcher = arrivals_mod.Watcher(
                folder, self.conf["nexus_game_slug"], mods_mod.describe_archive,
                lambda path: arrivals_mod.for_this_game(path, self.conf))
        return self._watcher

    def new_downloads(self):
        watcher = self.watcher()
        return watcher.poll() if watcher else []

    def repl(self):
        print()
        print(ui.title())
        self.in_repl = prompt_mod.interactive()
        self.startup_report()
        entries = menu_entries()
        provider = arg_provider(self)
        history = []
        interrupts = 0
        while self.running:
            try:
                line = prompt_mod.read_line(ui.accent(PROMPT), entries, history,
                                            provider, watch=self.new_downloads)
            except prompt_mod.Interrupted as found:
                self.guard("add", _take_in, self, found.payload)
                continue
            except EOFError:
                print()
                cmd_exit(self, [])
                break
            except KeyboardInterrupt:
                print()
                interrupts += 1
                if interrupts >= 2:
                    cmd_exit(self, [])
                    break
                ui.info("Press Ctrl-C again to exit, or /exit.")
                continue
            interrupts = 0
            if line.strip() and (not history or history[-1] != line.strip()):
                history.append(line.strip())
            self.dispatch(line)

    def startup_report(self):
        print()
        if (self.conf["check_updates"] and self.conf["show_update_notifications"]
                and not os.environ.get("VENGEFLY_NO_SELF_UPDATE")):
            newer = selfupdate.cached_newer()
            if newer:
                ui.note("Vengefly %s is out - %s to get it." % (
                    newer, ui.accent(selfupdate.managed_elsewhere() or "type /updates")))
            selfupdate.refresh_in_background()
        if not self.conf.configured:
            ui.note("No game set up yet. Type " + ui.accent("/setup") + " to find Hollow Knight.")
            print()
            return
        installed = self.mods()
        enabled = sum(1 for m in installed if m.enabled)
        drifted = ui.warn(" *") if self.profiles.modified(installed) else ""
        state = self.api_state()
        build = self.conf.build
        where = plat.BUILD_LABEL.get(build, "unknown")
        if build and not plat.runs_natively(build):
            where += " build via " + (self.conf.wrapper.name if self.conf.wrapper else "Wine")
        if state.status == "on":
            loader = ui.ok("API %s" % state.label())
        elif state.status == "off":
            loader = ui.warn("API off")
        else:
            loader = ui.bad("API missing")
        version = self.game_version
        print("  " + ui.accent(ui.ACTIVE) + " " + ui.bold(ui.white(self.profiles.active))
              + drifted + ui.grey("  ·  %d of %s on  ·  " % (
                  enabled, ui.plural(len(installed), "mod")))
              + loader + ui.grey("  ·  HK %s · %s" % (version or "?", where)))
        if state.status == "vanilla":
            print()
            ensure_api(self)
        elif state.status == "off":
            ui.note("The Modding API is switched off - " + ui.accent("/api on")
                    + " brings your mods back.")
        summary = self.last_run()
        if summary and summary["failed"] and summary.get("age", 0) < 3 * 86400:
            ui.note("%s failed to load last run - %s." % (
                ui.plural(len(summary["failed"]), "mod"), ui.accent("/doctor")))
        if self.conf["show_update_notifications"] and self.conf["check_updates"]:
            pending = self.pending_updates()
            if pending:
                ui.note("%s available - %s." % (ui.plural(len(pending), "update"),
                                                ui.accent("/updates")))
        if sys.stdin.isatty():
            ui.info("Type " + ui.accent("/") + ui.grey(" for commands, ")
                    + ui.accent("/doctor") + ui.grey(" if mods aren't loading."))
            watcher = self.watcher() if self.in_repl else None
            if watcher and watcher.fresh:
                ui.info("Download a mod from Nexus and it installs itself from now on.")
        print()


# ==================================================================== MODS

def cmd_ls(app, args):
    if not app.require_game(api=False):
        return
    installed = app.mods(refresh=True)
    updates = app.pending_updates()
    if "--json" in args:
        out = []
        for mod in installed:
            out.append({"id": mod.id, "name": mod.name, "version": mod.version,
                        "version_source": mod.version_source, "enabled": mod.enabled,
                        "pinned": mod.pinned, "source": mod.source,
                        "source_id": mod.source_id, "update": updates.get(mod.id, ""),
                        "path": mod.path, "assemblies": mod.assemblies})
        print(json.dumps(out, indent=2))
        return
    if not installed:
        print()
        ui.info("No mods installed. /search browses ModLinks, /add installs.")
        print()
        return

    show_disabled_only = "--disabled" in args
    show_enabled_only = "--enabled" in args
    listing = [m for m in installed
               if not (show_disabled_only and m.enabled)
               and not (show_enabled_only and not m.enabled)]

    enabled = sum(1 for m in installed if m.enabled)
    print()
    print(ui.header("Mods  " + ui.grey("· profile " + app.profiles.active)))
    print()
    rows = []
    for mod in listing:
        label = ui.state(mod.enabled) + " " + (
            ui.white(mod.name) if mod.enabled else ui.grey(mod.name))
        if mod.pinned:
            label += ui.grey(" " + ui.PIN)
        version = mod.version or ui.grey("—")
        if mod.id in updates:
            version = mod.version + ui.warn(" " + ui.UPDATE + " " + updates[mod.id])
        rows.append([label, version, ui.grey(_source_label(mod)),
                     ui.grey(ui.truncate(mod.description or "", 56))])
    for line in ui.table(rows):
        print(line)

    print()
    summary = "%s · %d on · %d off" % (ui.plural(len(installed), "mod"), enabled,
                                       len(installed) - enabled)
    if updates:
        summary += " · " + ui.warn("%s available" % ui.plural(len(updates), "update"))
    ui.info(summary)
    print()


def _source_label(mod):
    if mod.listed:
        return "modlinks"
    return {"nexus": "nexus", "url": "url"}.get(mod.source, "manual")


def _mod_row(mod, label, updates):
    """A picker row for an installed mod, with its description as the detail."""
    meta = " ".join(x for x in (mod.version, _source_label(mod)) if x)
    badge = ""
    if mod.id in updates:
        badge = ui.warn(ui.UPDATE)
        meta += "  " + ui.warn("→ " + updates[mod.id])
    elif mod.pinned:
        badge = ui.grey(ui.PIN)
    detail = mod.description or ""
    if mod.dependencies:
        detail = (detail + "  ·  " if detail else "") + "needs " + ", ".join(mod.dependencies)
    return picker.Row(label, meta, checked=mod.enabled, payload=mod, detail=detail,
                      badge=badge)


def cmd_toggle(app, args):
    """Turn mods on and off. A name flips that mod; no name opens the list."""
    if not app.require_game():
        return
    if args:
        mod = app.pick_mod(" ".join(args), "toggle")
        if mod is None:
            return
        return _toggle(app, [mod.id], not mod.enabled)

    installed = app.mods(refresh=True)
    if not installed:
        ui.info("No mods installed. /search browses ModLinks, /add installs.")
        return
    if not picker.available():
        return cmd_ls(app, [])

    labels = _label_for(installed)
    updates = app.pending_updates()
    libraries = [m for m in installed if "Library" in m.tags]
    rows = [_mod_row(m, labels[m.id], updates) for m in installed if m not in libraries]
    if libraries and rows:
        rows.append(picker.Row.section("Libraries"))
    rows += [_mod_row(m, labels[m.id], updates) for m in libraries]
    header = (ui.bold(ui.white("Mods")) + ui.grey("  ·  profile ")
              + ui.white(app.profiles.active) + ui.grey("  ·  %s installed"
                                                       % ui.plural(len(installed), "mod")))

    result = picker.checklist(header, rows, footer=(
        "↑↓ move   space toggle   a all   n none   / filter   enter save   q cancel"))
    if result is None:
        ui.info("No changes.")
        return
    _note_if_running(app)

    changed = []
    for row in result:
        if row.heading:
            continue
        mod = row.payload
        if row.checked != mod.enabled:
            if mods_mod.set_enabled(mod, row.checked, app.conf):
                changed.append((mod, row.checked))

    if not changed:
        ui.info("No changes.")
        return
    for mod, enabled in changed:
        print("  " + ui.state(enabled) + " " + mod.name
              + ui.grey("  " + ("on" if enabled else "off")))

    app.invalidate()
    if app.conf["remember_profile"]:
        app.profiles.store(app.profiles.active, app.mods(refresh=True))
        ui.good("%s · saved to %s." % (ui.plural(len(changed), "change"),
                                       app.profiles.active))
    else:
        ui.good("%s updated." % ui.plural(len(changed), "mod"))
        _drift_hint(app)
    _warn_new_gaps(app, [mod for mod, enabled in changed if enabled])
    _warn_orphans(app, [mod for mod, enabled in changed if not enabled])


def _warn_new_gaps(app, switched_on):
    """After switching mods on, say if any of them now lack something."""
    if not switched_on:
        return
    names = {m.name for m in switched_on}
    gaps = [g for g in deps_mod.missing(app.mods(refresh=True), app.conf,
                                        app.cached_catalog())
            if set(g["needed_by"]) & names and not g["foreign"]]
    if not gaps:
        return
    print()
    for gap in gaps:
        how = "switched off" if gap["disabled"] else "not installed"
        ui.note("%s needs %s (%s)" % (", ".join(sorted(set(gap["needed_by"]) & names)),
                                      gap["name"], how))
    ui.info("/missing fixes these.")


def _warn_orphans(app, switched_off):
    """After switching mods off, say if something still on needed them."""
    for mod in switched_off:
        needing = deps_mod.dependents(mod, app.mods(), app.cached_catalog())
        if needing:
            ui.note("%s is needed by %s, which won't load without it." % (
                mod.name, ", ".join(m.name for m in needing[:4])))


def cmd_info(app, args):
    if not args:
        return usage("/info <mod>")
    if not app.require_game(api=False):
        return
    mod = app.pick_mod(" ".join(args), "inspect")
    if mod is None:
        return
    catalog = app.cached_catalog()
    listing = catalog.get(mod.source_id) if (catalog is not None and mod.listed) else None

    print()
    print(ui.header(mod.name))
    print()
    version = mod.version or ui.grey("unknown")
    if mod.version and mod.version_source and mod.version_source != "vengefly":
        version += ui.grey("  (from %s)" % {"lumafly": "Lumafly/Scarab",
                                             "modlog": "the last ModLog",
                                             "dll": "the DLL"}.get(mod.version_source,
                                                                   mod.version_source))
    rows = [("Folder", "Mods/" + ("Disabled/" if not mod.enabled else "") + mod.id),
            ("Version", version)]
    if listing:
        latest = listing["version"]
        if modlinks.is_newer(latest, mod.version):
            rows.append(("ModLinks", ui.warn(latest + "  " + ui.UPDATE + " update available")))
        else:
            rows.append(("ModLinks", latest))
    if mod.authors:
        rows.append(("Authors", ", ".join(mod.authors)))
    rows.append(("Source", {"modlinks": "ModLinks", "nexus": "Nexus Mods",
                            "url": "Direct download"}.get(mod.source, "Manual install")))
    rows.append(("Status", (ui.ok("enabled") if mod.enabled else ui.bad("disabled"))
                 + (ui.grey("  · pinned") if mod.pinned else "")))
    if mod.tags:
        rows.append(("Tags", ", ".join(t for t in mod.tags)))
    if mod.source == "nexus" and mod.source_id:
        rows.append(("Nexus page", nexus.page_url(app.conf, mod.source_id)))
    elif mod.source == "url" and mod.source_id:
        rows.append(("Downloaded", mod.source_id))
    elif mod.website:
        rows.append(("Website", mod.website))
    for label, value in rows:
        print(ui.field(label, value, 14))

    if mod.description:
        print()
        print(ui.field("About", "", 14).rstrip())
        for line in ui.wrap(mod.description, ui.width() - 20):
            print("      " + ui.grey(line))

    print()
    print("  " + ui.white("Files"))
    if mod.assemblies:
        for name in mod.assemblies:
            meta = mods_mod.assembly(mod.folder / name)
            extra = ""
            if meta is not None and meta.version:
                extra = ui.grey("  " + meta.version)
            print("      " + name + extra)
    elif mod.nested:
        print("      " + ui.bad("No DLL at the top of the folder - the API won't load it."))
        for name in mod.nested[:4]:
            print("      " + ui.grey(name))
        ui.info("      /doctor can move it up a level.")
    else:
        print("      " + ui.grey("none"))

    if app.conf["show_deps"]:
        print()
        print("  " + ui.white("Dependencies"))
        tree = deps_mod.tree(mod, app.mods(), app.conf, catalog)
        if not tree:
            print("      " + ui.grey("none declared"))
        else:
            _print_branches(tree, "      ")
        unresolved = deps_mod.unresolved([mod] + [m for m in app.mods() if m.id != mod.id],
                                         app.conf).get(mod.id) if mod.enabled else None
        if unresolved:
            print()
            ui.note("Its DLLs reference assemblies nothing installed provides:")
            for ref, provider in unresolved:
                print("      " + ui.bad(ui.OFF) + " " + ref
                      + (ui.grey("  in %s (off)" % provider.name) if provider else ""))
            ui.info("/missing sorts these out.")
        needing = deps_mod.dependents(mod, app.mods(), catalog)
        if needing:
            print()
            print("  " + ui.white("Needed by"))
            print("      " + ui.grey(", ".join(m.name for m in needing)))
    print()


def _print_branches(children, prefix):
    for index, node in enumerate(children):
        last = index == len(children) - 1
        elbow = "└── " if last else "├── "
        note = ui.grey("  " + node["note"]) if node["note"] else ""
        mark = ui.ok(ui.ON) if node["ok"] else ui.bad(ui.OFF)
        print(ui.grey(prefix + elbow) + node["label"] + " " + mark + note)
        if node["children"]:
            _print_branches(node["children"], prefix + ("    " if last else "│   "))


def cmd_enable(app, args):
    _toggle(app, args, True)


def cmd_disable(app, args):
    _toggle(app, args, False)


def _toggle(app, args, enabled):
    verb = "enable" if enabled else "disable"
    if not args:
        if picker.available():
            return cmd_toggle(app, [])
        return usage("/%s <mod>" % verb)
    if not app.require_game(api=False):
        return

    if args[0] in ("--all", "all"):
        targets = [m for m in app.mods() if m.enabled != enabled]
        if not targets:
            ui.info("Nothing to %s." % verb)
            return
        if not ui.confirm("%s %s?" % (verb.capitalize(), ui.plural(len(targets), "mod")), True):
            return
        for mod in targets:
            mods_mod.set_enabled(mod, enabled, app.conf)
        ui.good("%sd %s." % (verb.capitalize(), ui.plural(len(targets), "mod")))
        app.invalidate()
        _drift_hint(app)
        return

    mod = app.pick_mod(" ".join(args), verb)
    if mod is None:
        return
    if mod.enabled == enabled:
        ui.info("%s is already %sd." % (mod.name, verb))
        return

    _note_if_running(app)
    mods_mod.set_enabled(mod, enabled, app.conf)
    ui.good("%s %s." % (mod.name, verb + "d"))
    app.invalidate()
    if enabled:
        _warn_new_gaps(app, [mod])
    else:
        _warn_orphans(app, [mod])
    _drift_hint(app)


def cmd_remove(app, args):
    if not args:
        return usage("/remove <mod>")
    if not app.require_game(api=False):
        return
    mod = app.pick_mod(" ".join(args), "remove")
    if mod is None:
        return

    needing = deps_mod.dependents(mod, app.mods(), app.cached_catalog())
    if needing:
        ui.note("%s is needed by: %s" % (mod.name, ", ".join(d.name for d in needing)))

    if app.conf["confirm_remove"]:
        print()
        print("  " + ui.grey("delete " + str(mod.folder)))
        print()
        if not ui.confirm("Remove %s?" % ui.bold(mod.name), False):
            ui.info("Kept.")
            return

    _note_if_running(app)
    mods_mod.remove(mod, app.conf)
    app.profiles.drop_mod(mod.id)
    app.invalidate()
    ui.good("Removed %s." % mod.name)


_running_warned = []


def _note_if_running(app):
    """Say so once per session: a running game won't pick up changes."""
    if _running_warned:
        return
    if game_mod.is_running():
        _running_warned.append(True)
        ui.note("Hollow Knight is running - changes take effect next launch.")


def _drift_hint(app):
    """Nudge towards /profiles save once the live set leaves the saved snapshot."""
    if not app.profiles.modified(app.mods(refresh=True)):
        return
    ui.info("Unsaved changes to profile %s - /profiles save to keep them."
            % app.profiles.active)


# ------------------------------------------------------------------ search

def _installed_by_listing(app):
    """{lowercased ModLinks name: installed mod}."""
    out = {}
    if app.conf.configured:
        for mod in app.mods():
            if mod.listed:
                out[mod.source_id.lower()] = mod
    return out


def _listing_detail(listing):
    detail = listing.get("description") or ""
    if listing.get("authors"):
        detail += "  ·  by " + ", ".join(listing["authors"][:3])
    if listing.get("dependencies"):
        detail += "  ·  needs " + ", ".join(listing["dependencies"])
    return detail


def cmd_search(app, args):
    """Browse or search ModLinks, and install straight from the list."""
    query = " ".join(args).strip()
    with ui.spinner("Loading ModLinks..."):
        catalog = app.catalog_or_cache(quiet=True)
        history = modlinks.history() if catalog is not None else {}
    if catalog is None:
        raise modlinks.SourceError("Couldn't load ModLinks, and nothing is cached yet.")
    results = modlinks.search(catalog, query, limit=200) if query else modlinks.browse(catalog)
    if not results:
        ui.fail("Nothing in ModLinks matches " + ui.bold(query) + ".")
        ui.info("Try fewer words, or #tag (#boss, #cosmetic, #utility...).")
        return

    installed = _installed_by_listing(app)
    dependents = {}
    for listing in catalog:
        for name in listing.get("dependencies") or []:
            dependents[name.lower()] = dependents.get(name.lower(), 0) + 1
    new = history.get("new_month", set())
    updated = history.get("updated_week", set())

    title = ("ModLinks  " + ui.grey("· " + query) if query
             else "ModLinks  " + ui.grey("· %s mods for HK %s" % (len(catalog),
                                                                  app.game_version or "?")))
    if not picker.available() or not app.conf.configured:
        _search_listing(title, results, installed, new)
        return

    rows = []
    section = None
    for listing in results:
        if not query:
            tag = modlinks.primary_tag(listing)
            if tag != section:
                section = tag
                rows.append(picker.Row.section(tag))
        have = installed.get(listing["name"].lower())
        meta = listing["version"]
        users = dependents.get(listing["name"].lower())
        if users:
            meta += "  used by %d" % users
        badge = ""
        if have is not None:
            newer = modlinks.is_newer(listing["version"], have.version)
            badge = ui.warn(ui.UPDATE) if newer else ui.ok(ui.ON)
        elif listing["name"].lower() in new:
            badge = ui.accent(ui.NEW)
        elif listing["name"].lower() in updated:
            meta += "  updated"
        rows.append(picker.Row(listing["name"], meta, payload=listing,
                               detail=_listing_detail(listing), badge=badge))

    header = ui.bold(ui.white(title)) + ui.grey("  ·  %s installed  %s update  %s new"
                                                % (ui.ON, ui.UPDATE, ui.NEW))
    result = picker.checklist(header, rows, footer=(
        "↑↓ move   space mark   / filter   enter install marked   q cancel"))
    if result is None:
        ui.info("Nothing installed.")
        return
    chosen = [row.payload for row in result if row.checked and not row.heading]
    if not chosen:
        ui.info("Nothing marked - press space on a mod to mark it.")
        return
    if not app.require_game():
        return
    for listing in chosen:
        try:
            _install_listing(app, listing)
        except (modlinks.SourceError, mods_mod.InstallError) as error:
            ui.progress_done()
            ui.fail("%s: %s" % (listing["name"], error))
    app.invalidate()


def _search_listing(title, results, installed, new=()):
    """Plain-text results, for pipes and for before /setup."""
    print()
    print(ui.header(title))
    print()
    rows = []
    for listing in results[:30]:
        if listing["name"].lower() in installed:
            mark = ui.ok(ui.ON)
        elif listing["name"].lower() in new:
            mark = ui.accent(ui.NEW)
        else:
            mark = " "
        rows.append([mark + " " + ui.white(listing["name"]),
                     ui.grey(listing["version"]),
                     ui.grey(modlinks.primary_tag(listing)),
                     ui.grey(ui.truncate(listing.get("description", ""), 60))])
    for line in ui.table(rows):
        print(line)
    print()
    shown = min(len(results), 30)
    ui.info("%s%s. Install with /add <name>." % (
        ui.plural(len(results), "result"),
        "" if shown == len(results) else " (first %d shown)" % shown))
    print()


# --------------------------------------------------------------------- add

def cmd_add(app, args):
    if not app.require_game():
        return
    words = [a for a in args if not a.startswith("--")]

    if not words:
        return _add_from_downloads(app, preselect=False)
    if words[0].lower() == "all" and len(words) == 1:
        return _add_from_downloads(app, preselect=True)

    query = " ".join(words)
    prefer_local = "--local" in args
    prefer_remote = "--remote" in args or "--modlinks" in args

    # A link: download it and install whatever it is.
    if query.startswith(("http://", "https://")):
        return _install_url(app, query)

    # A path dragged into the terminal: install exactly that.
    typed = cfg.clean_typed_path(query)
    if not prefer_remote and typed.is_absolute() and typed.exists():
        _install_local(app, typed)
        app.invalidate()
        return

    candidates = []
    if not prefer_remote:
        candidates += [("local", path) for path in _local_candidates(app, query)]
    if not prefer_local:
        try:
            with ui.spinner("Searching ModLinks..."):
                catalog = app.catalog()
            exact = catalog.get(query)
            if exact is not None and not candidates:
                _install_listing(app, exact)
                app.invalidate()
                return
            for listing in modlinks.search(catalog, query, limit=8):
                candidates.append(("modlinks", listing))
        except modlinks.SourceError as error:
            if not candidates:
                raise
            ui.note(str(error))

    if not candidates:
        ui.fail("Nothing matching " + ui.bold(query) + ".")
        ui.info("Looked in %s and in ModLinks." % app.conf.downloads)
        return

    def render(item):
        kind, value = item
        if kind == "local":
            size = _human_size(value)
            return (ui.white(value.name), "Downloads" + (" · " + size if size else ""))
        return (ui.white(value["name"]),
                "ModLinks · %s · %s" % (value["version"],
                                        ui.truncate(value.get("description", ""), 50)))

    chosen = ui.choose("Install which?", candidates[:12], render, always=True)
    if chosen is None:
        ui.info("Cancelled.")
        return

    kind, value = chosen
    if kind == "local":
        _install_local(app, value)
    else:
        _install_listing(app, value)
    app.invalidate()


def _add_from_downloads(app, preselect):
    """Install several mods from the Downloads folder in one pass."""
    found = _installable_downloads(app)
    if not found:
        ui.fail("Nothing installable in %s." % app.conf.downloads)
        ui.info("Vengefly looks for .zip, .7z, .rar and .dll files, and mod folders.")
        ui.info("/search installs straight from ModLinks instead.")
        return

    known = {modlinks.fold(m.id) for m in app.mods()}
    rows = []
    for path, description in found:
        meta = description
        size = _human_size(path)
        if size:
            meta += "  " + size
        stem = modlinks.fold(mods_mod.strip_version(path.stem))
        rows.append(picker.Row(path.name, meta, checked=preselect or stem not in known,
                               payload=path))

    if preselect:
        chosen = [row.payload for row in rows]
        print()
        for path in chosen:
            print("  " + ui.grey(path.name))
        print()
        if not ui.confirm("Install %s into profile %s?"
                          % (ui.plural(len(chosen), "item"), app.profiles.active), True):
            return
    elif picker.available():
        header = (ui.bold(ui.white("Install from Downloads")) + ui.grey("  ·  ")
                  + ui.grey("into profile " + app.profiles.active))
        result = picker.checklist(header, rows)
        if result is None:
            ui.info("Nothing installed.")
            return
        chosen = [row.payload for row in result if row.checked]
    else:
        ui.info("Interactive mode needs a terminal; use /add all or /add <name>.")
        return

    if not chosen:
        ui.info("Nothing selected.")
        return

    count = 0
    for path in chosen:
        try:
            count += _install_local(app, path)
        except (mods_mod.InstallError, OSError) as error:
            ui.progress_done()
            ui.fail("%s: %s" % (path.name, error))
    app.invalidate()
    print()
    ui.good("Installed %s into profile %s." % (ui.plural(count, "mod"), app.profiles.active))


def _local_candidates(app, query):
    """Installable things in the Downloads folder matching the query."""
    downloads = app.conf.downloads
    if not downloads.is_dir():
        return []
    folded = modlinks.fold(query)
    hits = []
    try:
        entries = list(downloads.iterdir())
    except OSError:
        return []
    for entry in entries:
        if folded not in modlinks.fold(entry.name):
            continue
        if mods_mod.describe_archive(entry) is None:
            continue
        hits.append(entry)
    hits.sort(key=lambda p: -p.stat().st_mtime)
    return hits[:9]


def _watching(app):
    """True when a finished download will be noticed: an open, watched prompt."""
    return app.in_repl and bool(app.conf["watch_downloads"])


def _take_in(app, arrivals):
    """Deal with mods that have just turned up in the Downloads folder.

    From Nexus and built for this game: installed on the spot, which is what
    downloading it was for. Anything else is asked about, because a mod is
    code and a website can drop a file in Downloads without being invited.
    """
    asking = []
    count = 0
    for arrival in arrivals:
        if arrival.description is None:
            _explain_no_dll(arrival)
        elif arrival.trusted and app.conf["trust_nexus"] and not _older_than_installed(
                app, arrival):
            count += _take_in_one(app, arrival)
        else:
            asking.append(arrival)

    if len(asking) > 3:
        ui.note("%d new downloads look like mods - %s to pick from them." % (
            len(asking), ui.accent("/add")))
    else:
        for arrival in asking:
            likely = arrival.verdict == arrivals_mod.YES and (
                arrival.nexus or bool(arrival.parsed))
            size = _human_size(arrival.path)
            print("  " + ui.accent("+") + " "
                  + ui.bold(ui.white(arrival.path.name))
                  + ui.grey("  " + arrival.description + (" · " + size if size else "")))
            newer = _older_than_installed(app, arrival)
            if newer:
                ui.info("You have %s %s, which is newer." % (newer.name, newer.version))
            elif arrival.verdict != arrivals_mod.YES:
                ui.info("It doesn't use the Modding API itself, so it may not load.")
            elif not arrival.nexus:
                ui.info("Couldn't confirm it came from Nexus, so only say yes if you "
                        "trust it.")
            keys.discard()
            if ui.confirm("Install it?", likely and not newer):
                count += _take_in_one(app, arrival)
            else:
                ui.info("Left alone. /add installs it if you change your mind.")
    if count:
        _note_if_running(app)
    print()


def _take_in_one(app, arrival):
    """Install one arrival. A failure is reported here so the rest still go."""
    if arrival.nexus:
        print("  " + ui.grey("New from Nexus: " + arrival.path.name))
    try:
        twin = _nexus_twin(app, arrival)
        return _install_local(app, arrival.path, name=twin.id if twin else None)
    except (mods_mod.InstallError, mods_mod.UnsafePath, OSError) as error:
        ui.progress_done()
        ui.fail("%s: %s" % (arrival.path.name, error))
        return 0
    finally:
        app.invalidate()


def _explain_no_dll(arrival):
    name = arrival.path.name
    if archives.handles(arrival.path) and archives.names(arrival.path) is None:
        ui.note("%s is here, but nothing on this computer can open it." % name)
        ui.info("Install 7-Zip, or unpack it and /add the folder.")
    else:
        ui.note("%s from Nexus has no mod DLL in it, so it's still in Downloads." % name)
        ui.info("It may be a skin or texture pack - its Nexus page says where it goes.")


def _nexus_twin(app, arrival):
    """The installed mod this is another version of, if there is exactly one.

    A Nexus page can offer several files, and authors rename them between
    versions, so the page's id and a shared DLL have to agree.
    """
    if not arrival.parsed:
        return None
    number = str(arrival.parsed["mod_id"])
    candidates = [m for m in app.mods() if m.source == "nexus" and m.source_id == number]
    if not candidates:
        return None
    inside = {a.name.lower() for a in arrivals_mod.assemblies_in(arrival.path)}
    twins = [m for m in candidates
             if inside & {Path(d).stem.lower() for d in m.assemblies}]
    return twins[0] if len(twins) == 1 else None


def _older_than_installed(app, arrival):
    """The installed copy, when it is newer than what was just downloaded."""
    twin = _nexus_twin(app, arrival)
    if twin and twin.version and modlinks.is_newer(twin.version, arrival.parsed["version"]):
        return twin
    return None


def _adopt_listing(app, mod):
    """Name a freshly installed file after its ModLinks entry, when it has one."""
    catalog = app.cached_catalog()
    if catalog is None or mod.source != "manual":
        return
    listing = catalog.get(mod.id) or catalog.get(mods_mod.strip_version(mod.id))
    if listing is None:
        return
    mod.source, mod.source_id, mod.name = "modlinks", listing["name"], listing["name"]
    mods_mod.remember(app.conf, mod)


def _install_local(app, path, source="manual", source_id="", version="", name=None):
    label = ui.truncate(path.name, 24)
    watcher = app.watcher()
    if watcher:
        watcher.note(path)                           # no need to bring it up again
    try:
        installed = mods_mod.install_archive(
            path, app.conf, name=name, source=source, source_id=source_id, version=version,
            on_progress=lambda done, total: ui.progress(label, done, total))
    finally:
        ui.progress_done()
    for mod in installed:
        _adopt_listing(app, mod)
        _post_install(app, mod)
    return len(installed)


def _install_url(app, url):
    """Download a zip or dll from a link and install it."""
    with tempfile.TemporaryDirectory(prefix="vengefly-") as scratch:
        label = ui.truncate(url.rsplit("/", 1)[-1] or "download", 24)
        try:
            archive = modlinks.download(url, scratch, on_progress=lambda d, t: ui.progress(
                label, d, t), conf=app.conf)
        finally:
            ui.progress_done()
        _install_local(app, archive, source="url", source_id=url)
    app.invalidate()


def _download_listing(app, listing):
    """Fetch one ModLinks mod (verified) and install it as Mods/<Name>."""
    url, sha = modlinks.link_for(listing, app.conf.build)
    if not url:
        raise modlinks.SourceError("%s has no download for the %s build." % (
            listing["name"], plat.BUILD_LABEL.get(app.conf.build, "?")))
    with tempfile.TemporaryDirectory(prefix="vengefly-") as scratch:
        label = ui.truncate(listing["name"], 24)
        try:
            archive = modlinks.download(url, scratch, sha,
                                        on_progress=lambda d, t: ui.progress(label, d, t),
                                        conf=app.conf)
        finally:
            ui.progress_done()
        installed = mods_mod.install_archive(
            archive, app.conf, name=listing["name"], source="modlinks",
            source_id=listing["name"], version=listing["version"])
    return installed[0]


def _install_listing(app, listing, as_dependency=False):
    """Install a ModLinks mod and, unless turned off, everything it needs."""
    installed = app.mods(refresh=True)
    index = deps_mod.installed_index(installed)
    by_listing = _installed_by_listing(app)

    def satisfied(name):
        have = deps_mod.resolve(name, index)
        return have is not None

    catalog = app.cached_catalog() or app.catalog()
    if app.conf["auto_install_deps"]:
        order, unavailable = modlinks.closure(catalog, listing, skip=satisfied)
    else:
        order, unavailable = [listing], []
    needed = order[:-1]
    if needed:
        ui.info("%s also needs %s: %s" % (
            listing["name"], ui.plural(len(needed), "dependency", "dependencies"),
            ", ".join(p["name"] for p in needed)))

    result = None
    for current in order:
        is_target = current is listing
        previous = by_listing.get(current["name"].lower())
        try:
            fresh = _download_listing(app, current)
        except (modlinks.SourceError, mods_mod.InstallError) as error:
            if is_target:
                raise
            ui.fail("Dependency %s failed: %s" % (current["name"], error))
            continue
        _retire(app, previous, fresh)
        _settle(app, fresh, dependency=as_dependency or not is_target)
        if is_target:
            result = fresh
        else:
            ui.good("%s %s" % (fresh.name, ui.grey(fresh.version + "  dependency")))
    if result is not None:
        verb = "Reinstalled" if result.replaced else "Installed"
        ui.good("%s %s %s" % (verb, ui.bold(result.name), ui.grey(result.version)))
        if not result.enabled:
            ui.info("Left switched off (it was off before, or auto-enable is off).")
    for name in unavailable:
        ui.note("%s needs %s, which isn't in ModLinks." % (listing["name"], name))
        ui.info("    " + deps_mod.search_link(name))
    _note_missing_api(app)
    return result


def _retire(app, previous, fresh):
    """Remove an older copy of a mod that lived under a different folder name.

    A mod installed by hand as 'HoGExtras' and updated from ModLinks lands in
    'Hall of Gods Extras'; leaving both would make the API refuse to load
    either ("duplicate mod detected").
    """
    if previous is None or previous.id == fresh.id:
        return
    if not previous.enabled and fresh.enabled and not fresh.replaced:
        mods_mod.set_enabled(fresh, False, app.conf)
    try:
        mods_mod.remove(previous, app.conf)
    except (mods_mod.UnsafePath, OSError) as error:
        ui.note("Couldn't remove the old copy in %s (%s)." % (previous.id, error))
        return
    app.profiles.rename_mod(previous.id, fresh.id)
    fresh.replaced = True


def _settle(app, mod, dependency=False):
    """Put a freshly unpacked mod into the right enabled state and profiles.

    A reinstall keeps whatever state the old copy was in. A new mod follows
    the auto-enable setting and belongs to the active profile only - except a
    dependency, which stays on everywhere, because a shared library switched
    off in one profile would quietly break whatever needed it there.
    """
    app.invalidate()
    if mod.replaced:
        return
    enabled = True if dependency else app.conf["auto_enable_new"]
    if not enabled and mod.enabled:
        mods_mod.set_enabled(mod, False, app.conf)
    if not dependency:
        app.profiles.scope_to_active(mod.id, enabled)


def _post_install(app, mod):
    """After installing from a file: settle state, then chase its dependencies."""
    _settle(app, mod)
    verb = "Reinstalled" if mod.replaced else "Installed"
    ui.good("%s %s %s" % (verb, ui.bold(mod.name), ui.grey(mod.version or "")))
    if not mod.assemblies:
        ui.note("No DLL ended up at the top of Mods/%s - the API won't load it." % mod.id)
    if not mod.enabled and not mod.replaced:
        ui.info("Left disabled (auto-enable is off).")
    installed = app.mods(refresh=True)
    gaps = [g for g in deps_mod.missing(installed, app.conf, app.cached_catalog())
            if mod.name in g["needed_by"] and not g["foreign"]]
    if not gaps:
        return
    installable = [g for g in gaps if g["listing"] and not g["disabled"]]
    if installable and app.conf["auto_install_deps"]:
        for gap in installable:
            try:
                _install_listing(app, gap["listing"], as_dependency=True)
            except (modlinks.SourceError, mods_mod.InstallError) as error:
                ui.fail("Dependency %s failed: %s" % (gap["name"], error))
        gaps = [g for g in gaps if g not in installable]
    for gap in gaps:
        how = "switched off - /missing turns it on" if gap["disabled"] else (
            "in ModLinks - /missing installs it" if gap["listing"] else "not in ModLinks")
        ui.note("%s needs %s (%s)." % (mod.name, gap["name"], how))


def _note_missing_api(app):
    state = app.api_state(refresh=True)
    if state.status == "vanilla":
        ui.note("The Modding API isn't installed, so nothing will load yet. /api install.")
    elif state.status == "off":
        ui.note("The Modding API is switched off - /api on to load mods.")


# ----------------------------------------------------------------- missing

def cmd_missing(app, args):
    if not app.require_game():
        return
    installed = app.mods(refresh=True)
    with ui.spinner("Checking dependencies..."):
        catalog = app.catalog_or_cache(quiet=True)
        gaps = deps_mod.missing(installed, app.conf, catalog)

    print()
    print(ui.header("Dependencies"))
    print()
    if not gaps:
        ui.good("Every enabled mod has what it needs.")
        print()
        return

    to_enable, installable, foreign, unknown = {}, {}, [], []
    for gap in gaps:
        if gap["foreign"]:
            foreign.append(gap)
            where = ui.grey("  built for another loader")
        elif gap["disabled"]:
            to_enable[gap["disabled"].id] = gap["disabled"]
            where = ui.warn("  installed but switched off")
        elif gap["listing"]:
            installable[gap["listing"]["name"]] = gap["listing"]
            where = ui.grey("  in ModLinks " + gap["listing"]["version"])
        else:
            unknown.append(gap)
            where = ui.grey("  not in ModLinks")
        print("  " + ui.bad(ui.OFF) + " " + ui.white(gap["name"]) + where)
        print("      " + ui.grey("needed by " + ", ".join(gap["needed_by"])))
        if gap in unknown:
            print("      " + ui.grey(deps_mod.search_link(gap["name"])))
    print()
    if foreign:
        ui.info("%s reference%s %s - %s for BepInEx, not the Modding API." % (
            ", ".join(sorted({n for g in foreign for n in g["needed_by"]})),
            "s" if len(foreign) == 1 else "",
            ", ".join(g["name"] for g in foreign),
            "it was built" if len(foreign) == 1 else "they were built"))

    if to_enable:
        print()
        if ui.confirm("Switch on %s (%s)?" % (
                ui.plural(len(to_enable), "disabled dependency", "disabled dependencies"),
                ", ".join(m.name for m in to_enable.values())), True):
            for mod in to_enable.values():
                mods_mod.set_enabled(mod, True, app.conf)
            app.invalidate()
            ui.good("Enabled %s." % ui.plural(len(to_enable), "mod"))

    if installable:
        print()
        if ui.confirm("Install %s from ModLinks (%s)?" % (
                ui.plural(len(installable), "dependency", "dependencies"),
                ", ".join(installable)), True):
            for listing in installable.values():
                try:
                    _install_listing(app, listing, as_dependency=True)
                except (modlinks.SourceError, mods_mod.InstallError) as error:
                    ui.fail("%s: %s" % (listing["name"], error))
            app.invalidate()

    remaining = [g for g in deps_mod.missing(app.mods(refresh=True), app.conf, catalog)
                 if not g["foreign"]]
    print()
    if remaining:
        ui.note("%s still unresolved - see above." % ui.plural(len(remaining), "dependency",
                                                                "dependencies"))
    else:
        ui.good("All dependencies satisfied.")
    print()


# ----------------------------------------------------------------- updates

def _restart():
    """Start the freshly installed Vengefly in place of this one."""
    folder = str(selfupdate.install_dir())
    env = dict(os.environ)
    env["PYTHONPATH"] = folder + (os.pathsep + env["PYTHONPATH"]
                                  if env.get("PYTHONPATH") else "")
    command = [sys.executable, "-m", "vengefly"] + sys.argv[1:]
    sys.stdout.flush()
    if os.name == "nt":
        import subprocess
        raise SystemExit(subprocess.call(command, env=env))
    os.execve(sys.executable, command, env)


def _offer_self_update(app):
    """Update Vengefly itself if there's a newer release. True if it did."""
    with ui.spinner("Checking for a new version of Vengefly..."):
        version = selfupdate.newer(force=True)
    if not version:
        return False
    print()
    ui.note("Vengefly %s is out (you have %s)." % (ui.bold(version), ui.VERSION))
    other = selfupdate.managed_elsewhere()
    if other:
        how = "Homebrew" if selfupdate.is_homebrew() else "git"
        ui.info("This copy is managed by %s. Update it with: %s" % (how, ui.accent(other)))
        print()
        return False
    if not ui.confirm("Update Vengefly now?", True):
        print()
        return False
    try:
        with ui.spinner("Downloading Vengefly %s..." % version):
            selfupdate.update(version)
    except selfupdate.UpdateError as error:
        ui.fail(str(error))
        ui.info("Nothing was changed.")
        print()
        return False
    ui.good("Updated to Vengefly %s. Restarting..." % version)
    print()
    _restart()
    return True


def cmd_updates(app, args):
    if app.conf["check_updates"] and not os.environ.get("VENGEFLY_NO_SELF_UPDATE"):
        _offer_self_update(app)
    if not app.require_game(api=False):
        return
    force = "--refresh" in args or "-r" in args
    with ui.spinner("Loading ModLinks..."):
        try:
            app.catalog(force=force)
        except modlinks.SourceError:
            pass
    installed = app.mods(refresh=True)
    nexus_mods = [m for m in installed if m.source == "nexus" and m.source_id]
    blocked = [m for m in nexus_mods if not nexus.configured(app.conf)]
    manual = [m for m in installed if not m.listed and m.source != "nexus"]
    pinned = [m for m in installed if m.listed and m.pinned]

    print()
    print(ui.header("Updates"))
    print()

    outdated, nexus_outdated, errors = [], [], []
    api_offer = None
    state = app.api_state(refresh=True)
    with ui.spinner("Checking %s..." % ui.plural(len(installed), "mod")):
        try:
            catalog = app.catalog(force=force)
        except modlinks.SourceError as error:
            catalog = app.cached_catalog()
            errors.append((None, str(error)))
        if catalog is not None:
            for mod in installed:
                if not mod.listed or mod.pinned:
                    continue
                listing = catalog.get(mod.source_id)
                if listing and modlinks.is_newer(listing["version"], mod.version):
                    outdated.append((mod, mod.version or "?", listing))
                elif listing and not mod.version:
                    outdated.append((mod, "?", listing))
        for mod in nexus_mods:
            if mod in blocked:
                continue
            try:
                latest = nexus.latest_version(app.conf, mod.source_id)
            except nexus.NexusError as error:
                errors.append((mod, str(error)))
                continue
            if modlinks.is_newer(latest, mod.version):
                nexus_outdated.append((mod, mod.version, latest))
        if app.conf["update_api"] and state.installed:
            try:
                api_offer = api_mod.available(app.conf, state, force=force)
            except api_mod.ApiError as error:
                errors.append((None, str(error)))
    api_update = api_offer if api_mod.needs_update(state, api_offer) else None

    if not outdated and not nexus_outdated and not api_update:
        ui.good("Everything is up to date.")
    rows = []
    if api_update:
        rows.append([ui.warn(ui.UPDATE) + " " + ui.white("Modding API"),
                     ui.grey("v%s →" % state.api), ui.warn("v%s" % api_update["version"]),
                     ui.grey("api")])
    for mod, current, listing in outdated:
        rows.append([ui.warn(ui.UPDATE) + " " + ui.white(mod.name),
                     ui.grey(current + " →"), ui.warn(listing["version"]),
                     ui.grey("modlinks")])
    for mod, current, latest in nexus_outdated:
        rows.append([ui.warn(ui.UPDATE) + " " + ui.white(mod.name),
                     ui.grey((current or "?") + " →"), ui.warn(latest), ui.grey("nexus")])
    for line in ui.table(rows):
        print(line)
    for mod, message in errors:
        print("  " + ui.bad(ui.OFF) + " " + (ui.white(mod.name) + "  " if mod else "")
              + ui.grey(message))

    print()
    if pinned:
        ui.info("%s pinned and skipped: %s" % (ui.plural(len(pinned), "mod"),
                                                ", ".join(m.name for m in pinned)))
    if blocked:
        ui.info("%s skipped - add a Nexus API key in /settings to check them."
                % ui.plural(len(blocked), "Nexus mod"))
    if manual:
        ui.info("%s can't be version-checked (not in ModLinks): %s" % (
            ui.plural(len(manual), "mod"), ", ".join(m.name for m in manual[:6])
            + ("..." if len(manual) > 6 else "")))
    if not outdated and not nexus_outdated and not api_update:
        print()
        return

    if api_update:
        print()
        if ui.confirm("Update the Modding API to v%s?" % api_update["version"], True):
            _install_api(app, api_update)
    if outdated:
        print()
        if app.conf["auto_update"] or ui.confirm("Update %s from ModLinks?" % ui.plural(
                len(outdated), "mod"), True):
            for mod, current, listing in outdated:
                try:
                    fresh = _download_listing(app, listing)
                    _retire(app, mod, fresh)
                    app.invalidate()
                    ui.good("%s %s" % (fresh.name, ui.grey(current + " → ")
                                       + ui.ok(fresh.version)))
                except (modlinks.SourceError, mods_mod.InstallError,
                        mods_mod.UnsafePath, OSError) as error:
                    ui.progress_done()
                    ui.fail("%s: %s - the old version is still installed." % (mod.name, error))
            app.invalidate()
            # New versions can bring new dependencies.
            gaps = [g for g in deps_mod.missing(app.mods(refresh=True), app.conf, catalog)
                    if not g["foreign"]]
            if gaps:
                ui.note("Updated mods now need %s - /missing installs them." % ", ".join(
                    g["name"] for g in gaps))
    for mod, current, latest in nexus_outdated:
        print()
        print("  " + ui.warn(ui.UPDATE) + " " + ui.white(mod.name)
              + ui.grey("  %s → " % (current or "?")) + ui.warn(latest) + ui.grey("  nexus"))
        ui.info("    " + ("Download it here and Vengefly installs it:" if _watching(app)
                          else "Nexus blocks API downloads. Grab it here, then /add it:"))
        ui.info("    " + nexus.page_url(app.conf, mod.source_id))
    print()


def cmd_pin(app, args):
    """Pin a mod to its current version, so /updates leaves it alone."""
    if not app.require_game(api=False):
        return
    if not args:
        pinned = [m for m in app.mods(refresh=True) if m.pinned]
        if not pinned:
            ui.info("No pinned mods. /pin <mod> keeps one at its current version.")
            return
        ui.info("Pinned: " + ", ".join("%s %s" % (m.name, m.version) for m in pinned))
        return
    mod = app.pick_mod(" ".join(args), "pin")
    if mod is None:
        return
    mods_mod.set_pinned(app.conf, mod, not mod.pinned)
    app.invalidate()
    if mod.pinned:
        ui.good("Pinned %s at %s - /updates will skip it." % (mod.name, mod.version or "?"))
    else:
        ui.good("Unpinned %s." % mod.name)


# ================================================================ PROFILES

def cmd_profiles(app, args):
    """Switch, create, rename, delete, save and share profiles - one screen."""
    if not app.require_game(api=False):
        return

    if args:
        return _profile_words(app, args)
    if not picker.available():
        return _profile_listing(app)

    actions = {"n": "new", "r": "rename", "d": "delete", "s": "save", "c": "share"}
    footer = ("↑↓ move   enter switch   n new   r rename   s save here   "
              "c share   d delete   q quit")

    while True:
        installed = app.mods(refresh=True)
        dirty = app.profiles.modified(installed)
        rows = []
        for name in app.profiles.names:
            disabled = app.profiles.disabled(name)
            on = sum(1 for m in installed if m.id not in disabled)
            meta = "%d of %d on" % (on, len(installed))
            if name == app.profiles.active and dirty:
                meta += "   unsaved changes"
            rows.append(picker.Row(name, meta,
                                   checked=name == app.profiles.active, payload=name))

        header = (ui.bold(ui.white("Profiles")) + ui.grey("  ·  ")
                  + ui.grey("active: " + app.profiles.active))
        result = picker.manage(header, rows, actions, footer)
        if result is None:
            return

        kind = result[0]
        row = result[-1]
        if kind == "select":
            if row.payload == app.profiles.active and not dirty:
                ui.info("Already on %s." % row.payload)
                return
            return _switch_to(app, row.payload)

        key = result[1]
        try:
            if key == "n":
                name = ui.ask("Name for the new profile (from the current mods)")
                if name:
                    created = app.profiles.create(name, app.mods())
                    ui.good("Created %s and switched to it." % created)
            elif key == "r":
                name = ui.ask("New name for %s" % row.payload, row.payload)
                if name and name != row.payload:
                    ui.good("Renamed to %s." % app.profiles.rename(row.payload, name))
            elif key == "s":
                if ui.confirm("Save the current mods into %s?" % ui.bold(row.payload), True):
                    app.profiles.store(row.payload, app.mods(refresh=True))
                    ui.good("Saved into %s." % row.payload)
            elif key == "c":
                return _share(app, row.payload)
            elif key == "d":
                if ui.confirm("Delete profile %s?" % ui.bold(row.payload), False):
                    app.profiles.delete(row.payload)
                    ui.good("Deleted %s. Active is %s."
                            % (row.payload, app.profiles.active))
        except ProfileError as error:
            ui.fail(str(error))


def _switch_to(app, name):
    installed = app.mods(refresh=True)
    if app.profiles.modified(installed):
        off, on = app.profiles.drift(installed)
        ui.note("Profile %s has unsaved changes (%d off, %d on)."
                % (app.profiles.active, len(off), len(on)))
        question = ("Revert %s to its saved state?" % ui.bold(name)
                    if name == app.profiles.active
                    else "Discard them and switch to %s?" % ui.bold(name))
        if not ui.confirm(question, False):
            ui.info("Staying on %s." % app.profiles.active)
            return
    _note_if_running(app)
    resolved, changed = app.profiles.switch(name, app.mods(refresh=True), app.conf)
    app.invalidate()
    if not changed:
        ui.good("Switched to %s (already matching)." % resolved)
        return
    ui.good("Switched to %s." % resolved)
    for mod, enabled in changed:
        print("    " + ui.state(enabled) + " " + ui.grey(mod.name))


def _share(app, name):
    """Print a code that recreates profile `name` on someone else's machine."""
    resolved = app.profiles.resolve(name) or app.profiles.active
    disabled = app.profiles.disabled(resolved)
    installed = app.mods(refresh=True)
    snapshot = []
    for mod in installed:
        copy = mods_mod.Mod(**{k: getattr(mod, k) for k in ("id", "name", "source",
                                                             "source_id")})
        copy.enabled = mod.id not in disabled
        snapshot.append(copy)
    code = share_code(resolved, snapshot)
    print()
    ui.info("Share code for %s (%s, %d on):" % (
        ui.bold(resolved), ui.plural(len(snapshot), "mod"),
        sum(1 for m in snapshot if m.enabled)))
    print()
    print("  " + code)
    print()
    unlisted = [m.name for m in snapshot if not m.listed]
    if unlisted:
        ui.note("Not in ModLinks, so they travel by name only: " + ", ".join(unlisted))
    ui.info("Anyone can paste it into: /profiles import <code>")
    print()


def _import(app, code):
    """Create a profile from a share code, installing what's missing."""
    name, wanted = read_share_code(code)
    with ui.spinner("Loading ModLinks..."):
        catalog = app.catalog_or_cache(quiet=True)
    installed = app.mods(refresh=True)
    index = deps_mod.installed_index(installed)
    to_install, unavailable = [], []
    for entry in wanted:
        if deps_mod.resolve(entry["name"], index) is not None:
            continue
        listing = catalog.get(entry["name"]) if catalog is not None else None
        if listing is not None and entry["listed"]:
            to_install.append(listing)
        else:
            unavailable.append(entry["name"])
    while app.profiles.exists(name):
        name = name + " (shared)" if not name.endswith(")") else name + "+"
    print()
    ui.info("Profile %s: %s, %d on." % (ui.bold(name), ui.plural(len(wanted), "mod"),
                                        sum(1 for e in wanted if e["enabled"])))
    if to_install:
        ui.info("To install from ModLinks: " + ", ".join(l["name"] for l in to_install))
    if unavailable:
        ui.note("Not installable here (install by hand): " + ", ".join(unavailable))
    if not ui.confirm("Create %s%s?" % (ui.bold(name), " and install %s" % ui.plural(
            len(to_install), "mod") if to_install else ""), True):
        return
    for listing in to_install:
        try:
            fresh = _download_listing(app, listing)
            app.profiles.scope_to_active(fresh.id, True)
            ui.good("%s %s" % (fresh.name, ui.grey(fresh.version)))
        except (modlinks.SourceError, mods_mod.InstallError) as error:
            ui.progress_done()
            ui.fail("%s: %s" % (listing["name"], error))
    app.invalidate()
    installed = app.mods(refresh=True)
    index = deps_mod.installed_index(installed)
    enabled = set()
    for entry in wanted:
        mod = deps_mod.resolve(entry["name"], index)
        if mod is not None and entry["enabled"]:
            enabled.add(mod.id)
    # Dependencies of what's on stay on, even if the sharer had them off.
    for gap in deps_mod.missing([m for m in installed if m.id in enabled], app.conf, catalog):
        if gap["disabled"] is not None:
            enabled.add(gap["disabled"].id)
    app.profiles.data[name] = {"disabled": sorted(m.id for m in installed
                                                  if m.id not in enabled),
                               "created": time.time()}
    app.profiles.save()
    _switch_to(app, name)


def _profile_words(app, args):
    """Typed forms: /profiles [create|delete|save|rename|share|import] ..."""
    action = args[0].lower()
    rest = args[1:]

    if action == "create":
        if not rest:
            return usage("/profiles create <name>")
        created = app.profiles.create(" ".join(rest), app.mods())
        ui.good("Created %s and switched to it." % created)
        return
    if action == "delete":
        if not rest:
            return usage("/profiles delete <name>")
        name = " ".join(rest)
        resolved = app.profiles.resolve(name)
        if resolved is None:
            raise ProfileError("No profile called '%s'." % name)
        if ui.confirm("Delete profile %s?" % ui.bold(resolved), False):
            app.profiles.delete(resolved)
            ui.good("Deleted %s. Active is %s." % (resolved, app.profiles.active))
        return
    if action == "save":
        saved = app.profiles.store(" ".join(rest) or app.profiles.active,
                                   app.mods(refresh=True))
        ui.good("Saved current mods into %s." % saved)
        return
    if action == "rename":
        if len(rest) < 2:
            return usage("/profiles rename <old> <new>")
        ui.good("Renamed to %s." % app.profiles.rename(rest[0], " ".join(rest[1:])))
        return
    if action in ("share", "export"):
        name = " ".join(rest) or app.profiles.active
        if app.profiles.resolve(name) is None:
            raise ProfileError("No profile called '%s'." % name)
        return _share(app, name)
    if action == "import":
        if not rest:
            return usage("/profiles import <code>")
        return _import(app, "".join(rest))

    name = " ".join(args)
    if app.profiles.resolve(name) is None:
        raise ProfileError("No profile called '%s'." % name)
    return _switch_to(app, name)


def _profile_listing(app):
    """Text fallback when there's no terminal to draw a picker on."""
    installed = app.mods(refresh=True)
    dirty = app.profiles.modified(installed)
    print()
    print(ui.header("Profiles"))
    print()
    for name in app.profiles.names:
        active = name == app.profiles.active
        marker = ui.accent(ui.ACTIVE) if active else " "
        suffix = ui.warn("  (unsaved changes)") if active and dirty else ""
        print("%s %s%s" % (marker, ui.bold(ui.white(name)) if active
                           else ui.white(name), suffix))
        disabled = app.profiles.disabled(name)
        for mod in installed:
            enabled = mod.id not in disabled
            label = ui.truncate(mod.name, 40)
            print("  " + ui.state(enabled) + " "
                  + (ui.white(label) if enabled else ui.grey(label)))
        print()
    print(ui.grey("%s = active profile   %s = enabled   %s = disabled"
                  % (ui.ACTIVE, ui.ON, ui.OFF)))
    print()


# ===================================================================== API

def cmd_api(app, args):
    """Install, update, switch on/off or remove the Modding API."""
    if not app.require_game(api=False):
        return
    action = args[0].lower() if args else "status"
    state = app.api_state(refresh=True)

    if action in ("install", "update", "reinstall", "repair"):
        with ui.spinner("Finding the Modding API for this game..."):
            offer = api_mod.available(app.conf, state, force=True)
        if offer is None:
            ui.fail("No Modding API build for Hollow Knight %s on the %s build yet." % (
                app.game_version or "?", plat.BUILD_LABEL.get(app.conf.build, "?")))
            ui.info("New game updates take a few days to get an API.")
            return
        if state.installed and offer["version"] <= (state.api or 0) and action == "install":
            ui.good("Modding API v%s is already installed and current." % state.api)
            ui.info("/api reinstall puts a fresh copy over it.")
            return
        return _install_api(app, offer)
    if action in ("on", "enable"):
        if state.installed:
            ui.info("The Modding API is already on.")
            return
        api_mod.switch(app.conf, True)
        app.invalidate()
        ui.good("Modding API switched on - mods load next launch.")
        return
    if action in ("off", "disable", "vanilla"):
        if not state.installed:
            ui.info("The Modding API is already off.")
            return
        api_mod.switch(app.conf, False)
        app.invalidate()
        ui.good("Switched to vanilla. Mods stay installed - /api on brings them back.")
        return
    if action in ("uninstall", "remove"):
        if not ui.confirm("Put the vanilla game back and delete the parked API? "
                          "Your mods stay in Mods/.", False):
            return
        api_mod.uninstall(app.conf)
        app.invalidate()
        ui.good("Modding API removed. /api install puts it back.")
        return
    if action not in ("status", "info"):
        return usage("/api [install|on|off|uninstall]")

    print()
    print(ui.header("Modding API"))
    print()
    status = {"on": ui.ok("installed, on"), "off": ui.warn("installed, switched off"),
              "vanilla": ui.bad("not installed"), "unreadable": ui.bad("unreadable")}
    print(ui.field("Status", status[state.status], 14))
    if state.api:
        print(ui.field("Version", "v%s" % state.api, 14))
    elif state.parked:
        print(ui.field("Parked", "v%s" % state.parked, 14))
    print(ui.field("Game", "Hollow Knight %s · %s build" % (
        app.game_version or "?", plat.BUILD_LABEL.get(app.conf.build, "?")), 14))
    if state.off:
        vanilla = "live now (the API is parked as %s)" % api_mod.MODDED
    else:
        vanilla = state.vanilla.name if state.vanilla else ui.warn("none kept")
    print(ui.field("Vanilla copy", vanilla, 14))
    try:
        with ui.spinner("Checking for updates..."):
            offer = api_mod.available(app.conf, state)
    except api_mod.ApiError as error:
        offer = None
        ui.note(str(error))
    if offer:
        newest = "v%s  %s" % (offer["version"], ui.grey(offer["source"]))
        if api_mod.needs_update(state, offer):
            newest = ui.warn(newest + "  " + ui.UPDATE)
        print(ui.field("Latest", newest, 14))
    print()
    if state.status == "vanilla":
        ui.info("/api install sets it up.")
    elif state.status == "off":
        ui.info("/api on switches it back on.")
    elif api_mod.needs_update(state, offer):
        ui.info("/api update installs v%s." % offer["version"])
    else:
        ui.info("/api off plays vanilla without uninstalling anything.")
    print()


def _install_api(app, offer):
    state = app.api_state(refresh=True)
    ui.info("Modding API v%s for Hollow Knight %s (%s)" % (
        offer["version"], offer.get("game") or app.game_version or "?", offer["source"]))
    try:
        after = api_mod.install(app.conf, offer,
                                on_progress=lambda d, t: ui.progress("Modding API", d, t))
    finally:
        ui.progress_done()
    app.invalidate()
    verb = "Updated" if state.installed else "Installed"
    ui.good("%s the Modding API (v%s)." % (verb, after.api))
    if state.status == "vanilla":
        ui.info("The game's original Assembly-CSharp.dll is kept as %s." % api_mod.VANILLA)
    return True


def ensure_api(app):
    """Make sure the Modding API is in place, offering to install it if not.

    Without it the game boots vanilla and every mod just sits in its folder.
    The commonest cause is a game update, which silently restores the
    vanilla Assembly-CSharp.dll - so this is worth catching wherever the
    user lands, not only inside /setup.
    """
    state = app.api_state()
    if state.status != "vanilla" or not state.readable:
        return state.installed
    if app.asked_api:
        return False
    app.asked_api = True
    had_mods = plat.is_dir(app.conf.mods_dir) and any(
        p for p in plat.listdir(app.conf.mods_dir) if p.name != "Disabled")
    if had_mods:
        ui.note("The Modding API is gone - a game update or file check usually does that.")
        ui.info("Your mods are still installed; they just can't load until it's back.")
    else:
        ui.note("The Modding API isn't installed - it's what loads every mod.")
    if not sys.stdin.isatty():
        ui.info("Run /api install to install it.")
        return False
    if not ui.confirm("Install the Modding API now?", True):
        ui.info("No problem - /api install whenever you want it.")
        return False
    try:
        with ui.spinner("Finding the Modding API for this game..."):
            offer = api_mod.available(app.conf, state, force=True)
        if offer is None:
            ui.fail("There's no Modding API for Hollow Knight %s yet." % (
                app.game_version or "this version"))
            return False
        return _install_api(app, offer)
    except (api_mod.ApiError, modlinks.SourceError) as error:
        ui.progress_done()
        ui.fail(str(error))
        ui.info("Nothing was changed.")
        return False


# ==================================================================== GAME

def cmd_launch(app, args):
    if not app.require_game():
        return
    if game_mod.is_running():
        ui.note("Hollow Knight already looks like it's running.")
        if not ui.confirm("Launch anyway?", False):
            return

    installed = app.mods(refresh=True)
    enabled = [m for m in installed if m.enabled]

    if app.conf["confirm_launch"]:
        print()
        ui.info("Profile %s with %s:" % (ui.bold(app.profiles.active),
                                         ui.plural(len(enabled), "mod")))
        for mod in enabled:
            print("    " + ui.ok(ui.ON) + " " + ui.grey(mod.name))
        print()
        if not ui.confirm("Launch Hollow Knight?", True):
            return

    gaps = [g for g in deps_mod.missing(installed, app.conf, app.cached_catalog())
            if not g["foreign"]]
    if gaps:
        for gap in gaps:
            ui.note("%s %s %s" % (", ".join(gap["needed_by"][:3]),
                                  "needs" if len(gap["needed_by"]) == 1 else "need",
                                  gap["name"]))
        ui.info("Run /missing to install or enable them.")
        if not ui.confirm("Launch anyway?", True):
            return
    if not app.api_state(refresh=True).installed:
        ui.note("The Modding API isn't on, so the game will start vanilla.")

    if app.conf["backup_saves_on_launch"]:
        try:
            path, count = saves_mod.create(app.conf, app.profiles.active)
            ui.info("Saves backed up (%s) → %s" % (ui.plural(count, "file"), path.name))
        except OSError as error:
            ui.note("Couldn't back up saves: %s" % error)

    how = game_mod.launch(app.conf)
    ui.good("Launching Hollow Knight with %s  %s"
            % (ui.plural(len(enabled), "mod"), ui.grey("via " + how)))
    ui.info("Mods missing in game? /doctor checks everything, /logs shows ModLog.txt.")


def cmd_backup(app, args):
    """Snapshot save files, list snapshots, or restore one."""
    if not app.require_game(api=False):
        return
    action = args[0].lower() if args else "pick"

    if action in ("ls", "list"):
        return _backup_list(app)
    if action == "restore":
        return _backup_restore(app)
    if action == "all":
        return _make_backup(app, None, app.profiles.active)

    _note_extra_save_dirs(app)

    slots, other = saves_mod.slots(app.conf)
    if not slots or not picker.available():
        return _make_backup(app, None, app.profiles.active)

    rows = []
    for slot in slots:
        rows.append(picker.Row(
            saves_mod.slot_label(slot),
            "%s · %s · %s" % (_bytes(slot["size"]),
                              ui.plural(len(slot["files"]), "file"),
                              _ago(time.time() - slot["mtime"])),
            checked=True, payload=slot["files"]))
    if other:
        rows.append(picker.Row("Settings and mod data", ui.plural(len(other), "file"),
                               checked=True, payload=other))

    header = (ui.bold(ui.white("Back up which saves?")) + ui.grey("  ·  newest first"))
    result = picker.checklist(header, rows)
    if result is None:
        ui.info("Nothing backed up.")
        return
    selected = [f for row in result if row.checked for f in row.payload]
    if not selected:
        ui.info("Nothing selected.")
        return
    label = app.profiles.active
    checked = [r for r in result if r.checked]
    if len(checked) == 1:
        label = checked[0].label.replace(" ", "")
    _make_backup(app, selected, label)


def _note_extra_save_dirs(app):
    folders = saves_mod.save_dirs(app.conf)
    if len(folders) < 2:
        return
    ui.note("Found %s for Hollow Knight. Backing up the first:"
            % ui.plural(len(folders), "save folder"))
    for index, folder in enumerate(folders):
        mark = ui.ok(ui.ACTIVE) if index == 0 else " "
        print("    " + mark + " " + ui.grey(str(folder)))
    print()


def _make_backup(app, only, label):
    try:
        path, count = saves_mod.create(app.conf, label, only)
    except OSError as error:
        ui.fail(str(error))
        return
    ui.good("Backed up %s to %s." % (ui.plural(count, "save file"), path.name))


def _backup_list(app):
    existing = saves_mod.snapshots()
    print()
    print(ui.header("Save backups"))
    print()
    if not existing:
        ui.info("No backups yet. /backup makes one.")
    for path, when, size in existing:
        print("  " + ui.white(ui.pad(path.stem.replace("saves_", ""), 34))
              + ui.grey(ui.pad(_bytes(size), 10) + _ago(time.time() - when)))
    print()
    ui.info(str(saves_mod.backup_dir()))
    print()


def _backup_restore(app):
    existing = saves_mod.snapshots()
    if not existing:
        ui.fail("No backups to restore.")
        return

    print()
    ui.note(ui.bold("Restoring saves is experimental."))
    ui.info("It copies the backed-up files back over your save folder - the .dat")
    ui.info("save, its .bak1 copy and the Modding API's userN.modded.json together.")
    ui.info("It does not understand the save format itself, so a game version")
    ui.info("change since the backup makes it less likely to work. Close the game first.")
    print()

    if picker.available():
        rows = [picker.Row(path.stem.replace("saves_", ""),
                           "%s · %s" % (_bytes(size), _ago(time.time() - when)),
                           payload=path)
                for path, when, size in existing]
        chosen = picker.choose(ui.bold(ui.white("Restore which backup?")), rows)
        if chosen is None:
            ui.info("Nothing restored.")
            return
        snapshot = chosen.payload
    else:
        snapshot = existing[0][0]
        ui.info("Newest backup: " + snapshot.name)

    only = None
    slots, other = saves_mod.contents(snapshot)
    if picker.available() and slots:
        rows = [picker.Row(saves_mod.slot_label(slot), ui.plural(len(slot["files"]), "file"),
                           checked=True, payload=slot["files"])
                for slot in slots]
        if other:
            rows.append(picker.Row("Settings and mod data", ui.plural(len(other), "file"),
                                   checked=True, payload=other))
        result = picker.checklist(
            ui.bold(ui.white("Restore which slots?"))
            + ui.grey("  ·  from " + snapshot.stem.replace("saves_", "")), rows)
        if result is None:
            ui.info("Nothing restored.")
            return
        only = [f for row in result if row.checked for f in row.payload]
        if not only:
            ui.info("Nothing selected.")
            return

    if game_mod.is_running():
        ui.note("Hollow Knight is running. It will overwrite these on exit.")
        if not ui.confirm("Restore anyway?", False):
            return

    scope = "everything in it" if only is None else ui.plural(len(only), "file")
    if not ui.confirm("Overwrite your current saves with %s?" % scope, False):
        ui.info("Nothing restored.")
        return

    safety = saves_mod.restore(app.conf, snapshot, only)
    ui.good("Restored from %s." % snapshot.stem.replace("saves_", ""))
    ui.info("Your saves from a moment ago were kept as %s"
            % safety.stem.replace("saves_", ""))
    ui.info("If the result looks wrong, /backup restore that one to undo.")


def cmd_path(app, args):
    print()
    print(ui.header("Paths"))
    print()
    saves = saves_mod.find_save_dir(app.conf)
    modlog = game_mod.log_path(app.conf) if app.conf.configured else None
    rows = [
        ("Game", app.conf["game_path"]),
        ("Managed", str(app.conf.managed) if app.conf.managed else ""),
        ("Mods", str(app.conf.mods_dir) if app.conf.mods_dir else ""),
        ("Saves", str(saves) if saves else ""),
        ("ModLog", str(modlog) if modlog else ""),
        ("Downloads", app.conf["downloads_path"]),
        ("Wrapper", app.conf["wrapper_path"]),
        ("State", str(cfg.STATE_DIR)),
    ]
    for label, value in rows:
        if not value:
            print("    " + ui.pad(ui.white(label), 13) + ui.grey("not set"))
            continue
        mark = ui.ok(ui.ON) if Path(value).exists() else ui.bad(ui.OFF)
        print("  " + mark + " " + ui.pad(ui.white(label), 13) + ui.grey(value))
    print()
    print("    " + ui.pad(ui.white("Running on"), 13) + ui.grey(plat.HOST_LABEL + (
        (" · Apple Silicon" if plat.apple_silicon() else " · Intel")
        if plat.HOST == plat.MACOS else "")))
    build = app.conf.build
    if build:
        note = "runs natively" if build == plat.HOST else "needs a compatibility layer"
        print("    " + ui.pad(ui.white("Build"), 13)
              + ui.grey("%s · %s" % (plat.BUILD_LABEL[build], note)))
        state = app.api_state(refresh=True)
        print("    " + ui.pad(ui.white("Game"), 13) + ui.grey(
            "Hollow Knight %s" % (app.game_version or "?")))
        print("    " + ui.pad(ui.white("Modding API"), 13) + (
            ui.ok(state.label()) if state.installed else ui.warn(state.label())))
    age = game_mod.log_age(app.conf) if app.conf.configured else None
    if age is not None:
        print("    " + ui.pad(ui.white("Last run"), 13) + ui.grey(_ago(age)))
    print()
    ui.info("Change these with /settings.")
    print()


def cmd_logs(app, args):
    if not app.require_game(api=False):
        return
    lines = 40
    only_errors = "--errors" in args or "-e" in args or "errors" in args
    for arg in args:
        if arg.isdigit():
            lines = int(arg)

    path = None
    label = "ModLog.txt"
    if "player" in args or "unity" in args:
        path = game_mod.player_log(app.conf)
        label = "Unity Player.log"
        if path is None:
            ui.fail("No Player.log found for this install yet.")
            return
    elif "old" in args or "previous" in args:
        old = game_mod.old_logs(app.conf)
        if not old:
            ui.fail("No older ModLogs kept.")
            return
        if picker.available() and len(old) > 1:
            rows = [picker.Row(p.name, _ago(time.time() - p.stat().st_mtime), payload=p)
                    for p in old[:30]]
            chosen = picker.choose(ui.bold(ui.white("Which run?")), rows)
            if chosen is None:
                return
            path = chosen.payload
        else:
            path = old[0]
        label = "ModLog · " + path.name
    elif "summary" in args or not args:
        if not args and game_mod.log_path(app.conf) is not None:
            _log_summary(app)
            ui.info("/logs 100 · /logs --errors · /logs old · /logs player")
            print()
            return
        if "summary" in args:
            return _log_summary(app)

    path, content = game_mod.read_log(app.conf, lines, only_errors, path=path)
    if path is None:
        ui.fail("No ModLog.txt yet.")
        player = game_mod.player_log(app.conf)
        if player is not None:
            ui.info("The game has run (Unity wrote Player.log), but the Modding API never")
            ui.info("did. /doctor works out why. /logs player shows Unity's own log.")
        else:
            ui.info("Launch the game once with /launch.")
        return
    print()
    print(ui.header(label + "  " + ui.grey("· " + _ago(game_mod.log_age(app.conf, path) or 0))))
    print()
    if not content:
        ui.info("Nothing to show." + (" (no errors logged)" if only_errors else ""))
    for line in content:
        level, source, _ = game_mod.parse_line(line)
        colour = ui.grey
        if level in game_mod.ERROR_LEVELS or "Exception" in line:
            colour = ui.bad
        elif level in game_mod.WARN_LEVELS:
            colour = ui.warn
        elif source == "API":
            colour = ui.white
        print("  " + colour(ui.truncate(line.rstrip(), ui.width() - 4)))
    print()
    ui.info(str(path))
    print()


def _log_summary(app):
    summary = game_mod.log_summary(app.conf)
    if summary is None:
        ui.fail("No ModLog.txt yet. Launch the game once with /launch.")
        return
    print()
    print(ui.header("Last run  " + ui.grey("· " + _ago(summary["age"] or 0))))
    print()
    if summary["api"]:
        print(ui.field("Modding API", summary["api"], 13))
    print(ui.field("Mod loading", ui.ok("finished") if summary["finished"]
                   else ui.bad("didn't finish - crashed or closed early"), 13))
    print()
    rows = [[ui.ok(ui.ON) + " " + ui.white(name), ui.grey(version)]
            for name, version in summary["loaded"]]
    rows += [[ui.bad(ui.OFF) + " " + ui.white(name), ui.bad(ui.truncate(why, 70))]
             for name, why in summary["failed"]]
    for line in ui.table(rows):
        print(line)
    if summary["libraries"]:
        print()
        ui.info("Libraries (no mod of their own): " + ", ".join(
            name for name, _ in summary["libraries"]))
    print()
    ui.info("%d loaded, %d failed · %s, %s." % (
        len(summary["loaded"]), len(summary["failed"]),
        ui.plural(summary["errors"], "error"), ui.plural(summary["warnings"], "warning")))
    print()


# =================================================================== SETUP

def cmd_setup(app, args):
    print()
    print(ui.header("Setup"))
    print()

    # ---- game path
    if app.conf.configured and not ui.confirm(
            "Game already set to %s. Change it?" % ui.grey(app.conf["game_path"]), False):
        pass
    else:
        with ui.spinner("Looking for Hollow Knight..."):
            installs = find_installs()
        chosen = None
        if installs:
            ui.good("Found %s." % ui.plural(len(installs), "install"))
            chosen = ui.choose("Use which install?", installs,
                               lambda i: (ui.white(str(i["game"])),
                                          cfg.describe_install(i)), always=True)
        else:
            ui.note("Couldn't find Hollow Knight in the usual places.")
        while chosen is None:
            ui.info("Drag the game's folder, its .app or .exe, or its Managed folder")
            ui.info("into this window, or type the path. Blank to cancel.")
            typed = ui.ask("Hollow Knight location", app.conf["game_path"])
            if not typed:
                ui.fail("Setup cancelled - no game path.")
                return
            candidate = cfg.clean_typed_path(typed)
            chosen = cfg.locate_game(candidate)
            if chosen is None:
                ui.fail("No Hollow Knight in %s." % candidate)
                ui.info("Looking for %s, %s, or the Linux binary." % (
                    " / ".join(plat.MACOS_APPS), " / ".join(plat.WINDOWS_EXES)))

        app.conf["game_path"] = str(chosen["game"])
        app.conf["managed_path"] = ""
        app.conf["wrapper_path"] = str(chosen["wrapper"]) if chosen.get("wrapper") else ""
        app.invalidate()
        app._summary = False
        ui.good("Game path: " + str(chosen["game"]))
        _describe_build(app, chosen)

    if not plat.is_file(app.conf.assembly):
        ui.fail("No Assembly-CSharp.dll in %s." % app.conf.managed)
        ui.info("Verify the game's files in Steam or GOG, then run /setup again.")
        return

    # ---- downloads path
    if not Path(app.conf["downloads_path"]).is_dir():
        typed = ui.ask("Downloads folder", app.conf["downloads_path"])
        if typed:
            app.conf["downloads_path"] = str(Path(typed).expanduser())

    # ---- Modding API
    print()
    state = app.api_state(refresh=True)
    ui.good("Hollow Knight %s" % (app.game_version or "(version unknown)"))
    if state.installed:
        ui.good("Modding API v%s installed." % state.api)
    elif state.off:
        ui.note("The Modding API is installed but switched off.")
        if ui.confirm("Switch it on?", True):
            api_mod.switch(app.conf, True)
            app.invalidate()
            ui.good("Switched on.")
    else:
        app.asked_api = False
        ensure_api(app)

    # ---- adopt existing mods
    print()
    with ui.spinner("Reading ModLinks..."):
        app.catalog_or_cache(quiet=True)
    installed = app.mods(refresh=True)
    if installed:
        ui.good("Found %s already installed." % ui.plural(len(installed), "mod"))
        known = mods_mod.load_registry(app.conf)
        adopted = [m for m in installed if m.id not in known]
        for mod in adopted:
            if mod.version_source == "dll":
                mod.version = ""      # a DLL's own version is too often wrong to record
            mods_mod.remember(app.conf, mod)
        if adopted:
            listed = sum(1 for m in adopted if m.listed)
            ui.good("Adopted %s (%d matched to ModLinks, kept exactly as they are)."
                    % (ui.plural(len(adopted), "existing mod"), listed))
        app.invalidate()
        app.profiles.store(app.profiles.active, app.mods(refresh=True))
        ui.good("Saved the current state as profile %s." % app.profiles.active)

    # ---- nexus
    if installed and not nexus.configured(app.conf):
        nexus_like = [m for m in installed if m.source == "nexus"]
        if nexus_like:
            print()
            ui.info("%s look like Nexus downloads." % ui.plural(len(nexus_like),
                                                                "installed mod"))
            if ui.confirm("Add a Nexus Mods API key now? (optional, enables update checks)",
                          False):
                _set_nexus_key(app)

    # ---- health
    if app.api_state(refresh=True).installed:
        problems = [c for c in doctor_mod.run(app.conf, app.mods(refresh=True),
                                              app.cached_catalog())
                    if c.status == doctor_mod.FAIL]
        if problems:
            print()
            ui.note("%s to sort out:" % ui.plural(len(problems), "thing"))
            for check in problems:
                print("      " + ui.bad(ui.OFF) + " " + check.title)
            ui.info("Run /doctor to see the details and fix them.")

    print()
    ui.good("Setup done.")
    ui.info("/search finds mods · /toggle turns them on and off · /launch plays.")
    print()


def _describe_build(app, chosen):
    """Say which build this is and how it will be started, while setup runs."""
    build = chosen.get("build") or plat.build_of(chosen["game"])
    if build is None:
        return
    name = plat.BUILD_LABEL[build]
    if chosen.get("wrapper"):
        ui.good("%s build, launched through %s." % (name, Path(chosen["wrapper"]).name))
    elif build == plat.HOST:
        ui.good("%s build - runs natively here." % name)
    elif build == plat.WINDOWS and plat.wine_command():
        ui.good("Windows build - Vengefly will run it with Wine.")
    elif build == plat.WINDOWS:
        ui.note("Windows build on %s. Mods install fine; start the game from "
                "Steam, Lutris or your wrapper." % plat.HOST_LABEL)
    else:
        ui.note("%s build on %s - mods install fine, but you'll need a %s "
                "machine to play." % (name, plat.HOST_LABEL, name))


def relocate(app):
    """The configured game folder is gone: find where Hollow Knight went."""
    if getattr(app, "relocated", False):
        return False
    app.relocated = True
    old = app.conf["game_path"]
    ui.note("Hollow Knight isn't at its old location any more:")
    ui.info("  " + old)
    with ui.spinner("Looking for where it went..."):
        installs = find_installs()
    if not installs:
        ui.info("Couldn't find it anywhere else. /setup to point Vengefly at it.")
        return False
    if len(installs) == 1:
        found = installs[0]
        ui.good("Found it at " + ui.white(str(found["game"])))
        if not ui.confirm("Use this one?", True):
            return False
        chosen = found
    else:
        chosen = ui.choose("Found %d installs - use which?" % len(installs), installs,
                           lambda i: (ui.white(str(i["game"])), cfg.describe_install(i)),
                           always=True)
        if chosen is None:
            return False
    old_managed = app.conf.managed
    app.conf["game_path"] = str(chosen["game"])
    app.conf["wrapper_path"] = str(chosen["wrapper"]) if chosen.get("wrapper") else ""
    app.conf["managed_path"] = ""
    mods_mod.migrate_registry(old_managed, app.conf)
    app.invalidate()
    ui.good("Updated. Your mods came along with the game folder.")
    return True


# ================================================================ SETTINGS

TOGGLES = [
    ("INSTALLATION", [
        ("auto_install_deps", "Auto-install dependencies"),
        ("auto_enable_new", "Auto-enable new mods"),
        ("confirm_remove", "Confirm before removing"),
        ("watch_downloads", "Pick up new downloads"),
        ("trust_nexus", "Install Nexus downloads unasked"),
    ]),
    ("UPDATES", [
        ("check_updates", "Check for updates"),
        ("auto_update", "Auto-update mods"),
        ("update_api", "Check for Modding API updates"),
    ]),
    ("PROFILES", [
        ("remember_profile", "Remember active profile"),
    ]),
    ("GAME", [
        ("launch_via_wrapper", "Launch through Wine wrapper"),
        ("launch_via_steam", "Launch through Steam"),
        ("confirm_launch", "Confirm before launching"),
        ("backup_saves_on_launch", "Back up saves before launching"),
    ]),
    ("DISPLAY", [
        ("show_deps", "Show dependency information"),
        ("show_update_notifications", "Show update notifications"),
    ]),
]

PATH_ITEMS = [
    ("game_path", "Hollow Knight path"),
    ("managed_path", "Managed folder override"),
    ("downloads_path", "Downloads path"),
]

INTEGRATION_ITEMS = [
    ("modlinks_url", "Custom ModLinks URL"),
    ("github_mirror", "GitHub download mirror"),
    ("nexus_api_key", "Nexus Mods API key"),
]

SETTING_HELP = {
    "auto_install_deps": "Fetch a mod's dependencies from ModLinks when installing it.",
    "auto_enable_new": "Switch newly installed mods on straight away.",
    "confirm_remove": "Ask before deleting a mod's files.",
    "watch_downloads": "Notice mods that land in your Downloads folder and install them.",
    "trust_nexus": "Skip the question for files your browser got from Nexus. Others always ask.",
    "check_updates": "Look for updates in the cached index at startup.",
    "auto_update": "Install ModLinks updates from /updates without asking.",
    "update_api": "Include the Modding API in /updates.",
    "remember_profile": "Save /toggle changes into the active profile automatically.",
    "launch_via_wrapper": "Open the Wineskin / Porting Kit wrapper app instead of the exe.",
    "launch_via_steam": "Hand the game to Steam on /launch. Mods load either way.",
    "confirm_launch": "List the enabled mods and ask before /launch.",
    "backup_saves_on_launch": "Zip your saves into ~/.vengefly/backups before every launch.",
    "show_deps": "Show the dependency tree in /info.",
    "show_update_notifications": "Mention available updates at startup.",
    "game_path": "The folder holding the game's .exe, .app or binary.",
    "managed_path": "Only if Managed isn't where the game's build normally keeps it.",
    "downloads_path": "Where /add looks for downloaded mods.",
    "modlinks_url": "Blank picks the right ModLinks for your game version.",
    "github_mirror": "Prefix for GitHub downloads where GitHub is slow or blocked. "
                     "Hashes are still checked.",
    "nexus_api_key": "Personal API key, for Nexus update checks.",
}


def _settings_items(app):
    items = []
    for _, entries in TOGGLES:
        for key, label in entries:
            items.append(("toggle", key, label))
    for key, label in PATH_ITEMS:
        items.append(("path", key, label))
    for key, label in INTEGRATION_ITEMS:
        items.append(("text", key, label))
    items.append(("reset", "", "Reset settings"))
    items.append(("back", "", "Back"))
    return items


def _shown_setting(app, key):
    if key == "nexus_api_key":
        return (ui.ok("set") + ui.grey(" · " + nexus.key_source(app.conf))
                if nexus.configured(app.conf) else ui.grey("not set"))
    if key == "managed_path":
        return app.conf[key] or ui.grey("auto · " + str(app.conf.managed or "?"))
    if key == "modlinks_url":
        return app.conf[key] or ui.grey("auto for HK %s" % (app.game_version or "?"))
    return app.conf[key] or ui.grey("not set")


def _change_text(app, key, label):
    if key == "nexus_api_key":
        return _set_nexus_key(app)
    typed = ui.ask("New value for %s (blank to keep, '-' to clear)" % label, app.conf[key])
    if not typed:
        return
    app.conf[key] = "" if typed == "-" else typed.strip()
    modlinks._memory.clear()
    app.invalidate()
    ui.good("%s %s." % (label, "cleared" if typed == "-" else "set to " + typed.strip()))


def cmd_settings(app, args):
    if args:
        return _settings_direct(app, args)
    if not picker.available():
        return _settings_numbered(app)

    position = None
    while True:
        rows = []
        for title, entries in TOGGLES:
            rows.append(picker.Row.section(title))
            for key, label in entries:
                rows.append(picker.Row(label, ui.ok("on") if app.conf[key] else ui.grey("off"),
                                       checked=bool(app.conf[key]), payload=("toggle", key),
                                       detail=SETTING_HELP.get(key, "")))
        rows.append(picker.Row.section("PATHS"))
        for key, label in PATH_ITEMS:
            rows.append(picker.Row(label, _shown_setting(app, key), payload=("path", key),
                                   detail=SETTING_HELP.get(key, "")))
        rows.append(picker.Row.section("SOURCES & INTEGRATIONS"))
        for key, label in INTEGRATION_ITEMS:
            rows.append(picker.Row(label, _shown_setting(app, key), payload=("text", key),
                                   detail=SETTING_HELP.get(key, "")))
        rows.append(picker.Row.section("OTHER"))
        rows.append(picker.Row("Reset settings", ui.grey("paths and keys are kept"),
                               payload=("reset", "")))

        header = ui.bold(ui.white("Settings")) + ui.grey("  ·  " + str(cfg.CONFIG_FILE))
        result = picker.manage(header, rows, {}, footer=(
            "↑↓ move   enter/space change   / filter   q done"), start=position,
            boxes=False)
        if result is None:
            return
        row = result[-1]
        position = picker.index_of(rows, row)
        kind, key = row.payload
        if kind == "toggle":
            app.conf.toggle(key)
        elif kind == "path":
            _edit_path(app, key, row.label)
        elif kind == "text":
            _change_text(app, key, row.label)
        elif kind == "reset":
            if ui.confirm("Reset all settings to defaults? (paths and keys are kept)", False):
                app.conf.reset()
                ui.good("Settings reset.")


def _settings_numbered(app):
    """The settings menu for terminals without raw key input."""
    items = _settings_items(app)
    while True:
        print()
        print(ui.header("Settings"))
        number = 0
        for title, entries in TOGGLES:
            print()
            print(ui.section("  " + title))
            for key, label in entries:
                number += 1
                value = ui.ok("ON") if app.conf[key] else ui.grey("OFF")
                print("  %s %s %s" % (ui.accent("[%2d]" % number),
                                      ui.white(label.ljust(30)), value))
        for title, entries in (("PATHS", PATH_ITEMS),
                               ("SOURCES & INTEGRATIONS", INTEGRATION_ITEMS)):
            print()
            print(ui.section("  " + title))
            for key, label in entries:
                number += 1
                print("  %s %s %s" % (ui.accent("[%2d]" % number), ui.white(label.ljust(30)),
                                      ui.truncate_visible(_shown_setting(app, key),
                                                          max(20, ui.width() - 40))))
        print()
        print(ui.section("  OTHER"))
        for label in ("Reset settings", "Back"):
            number += 1
            print("  %s %s" % (ui.accent("[%2d]" % number), ui.white(label)))
        print()

        try:
            raw = input("  Enter a number to change:\n  > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not raw or raw.lower() in ("q", "back", "exit"):
            return
        if not raw.isdigit() or not (1 <= int(raw) <= len(items)):
            ui.fail("Pick a number from 1 to %d." % len(items))
            continue

        kind, key, label = items[int(raw) - 1]
        if kind == "back":
            return
        if kind == "toggle":
            state = app.conf.toggle(key)
            ui.good("%s is now %s." % (label, "ON" if state else "OFF"))
        elif kind == "path":
            _edit_path(app, key, label)
        elif kind == "text":
            _change_text(app, key, label)
        elif kind == "reset":
            if ui.confirm("Reset all settings to defaults? (paths and keys are kept)", False):
                app.conf.reset()
                ui.good("Settings reset.")


def _settings_direct(app, args):
    """/settings <key> [on|off|value] for scripting and muscle memory."""
    key = args[0].lower()
    known = {k for _, entries in TOGGLES for k, _ in entries}
    known |= {k for k, _ in PATH_ITEMS} | {k for k, _ in INTEGRATION_ITEMS}
    if key not in known:
        ui.fail("Unknown setting " + ui.bold(key) + ".")
        ui.info("Known: " + ", ".join(sorted(known)))
        return
    if len(args) == 1:
        shown = "(set)" if key == "nexus_api_key" and app.conf[key] else app.conf[key]
        ui.info("%s = %s" % (key, shown))
        return
    value = " ".join(args[1:])
    toggles = {k for _, entries in TOGGLES for k, _ in entries}
    if key in toggles and value.lower() in ("on", "true", "yes", "1"):
        app.conf[key] = True
    elif key in toggles and value.lower() in ("off", "false", "no", "0"):
        app.conf[key] = False
    elif key in toggles:
        ui.fail("%s is on or off." % key)
        return
    else:
        app.conf[key] = "" if value == "-" else value
        modlinks._memory.clear()
        app.invalidate()
    shown = "(set)" if key == "nexus_api_key" and app.conf[key] else app.conf[key]
    ui.good("%s = %s" % (key, shown))


def _edit_path(app, key, label):
    typed = ui.ask("New " + label + " (blank to keep, '-' to clear)", app.conf[key])
    if typed is None or typed == "":
        return
    if typed == "-":
        app.conf[key] = ""
        app.invalidate()
        ui.good("%s cleared." % label)
        return
    path = cfg.clean_typed_path(typed)
    located = None
    if key == "game_path":
        located = cfg.locate_game(path)
        if located is not None:
            path = located["game"]
    if not path.exists():
        ui.note("That path doesn't exist yet.")
        if not ui.confirm("Save it anyway?", False):
            return
    app.conf[key] = str(path)
    if key == "game_path":
        wrapper = located["wrapper"] if located else cfg.wrapper_for(path)
        app.conf["wrapper_path"] = str(wrapper) if wrapper else ""
        app.conf["managed_path"] = ""
        _describe_build(app, {"game": path, "wrapper": wrapper})
    app.invalidate()
    app._summary = False
    ui.good("%s set to %s." % (label, path))


def _set_nexus_key(app):
    print()
    ui.info("Nexus -> your avatar -> Site Preferences -> API Keys tab:")
    ui.info("  " + ui.white("https://www.nexusmods.com/users/myaccount?tab=api"))
    ui.info("Scroll to the bottom, generate the single " + ui.white("Personal API Key")
            + ", and paste it here.")
    ui.info("Or skip this and export $%s instead." % nexus.ENV_KEY)
    print()
    typed = ui.ask("Nexus API key (blank to keep, '-' to clear)")
    if typed is None or typed == "":
        return
    if typed == "-":
        app.conf["nexus_api_key"] = ""
        ui.good("Nexus key cleared.")
        return
    key = nexus.clean_key(typed)
    if not key:
        ui.fail("Couldn't find a key in that.")
        return
    if key != typed.strip():
        ui.info("Trimmed the surrounding shell syntax off the paste.")
    app.conf["nexus_api_key"] = key
    ui.info("Stored in %s - keep that file out of git." % cfg.CONFIG_FILE)
    try:
        user = nexus.validate(app.conf)
        ui.good("Nexus key accepted (%s%s)." % (
            user.get("name", "ok"), ", premium" if user.get("is_premium") else ""))
        ui.info("Vengefly only uses it to check versions; ModLinks does the installing.")
    except nexus.NexusError as error:
        ui.fail(str(error))


# ================================================================== DOCTOR

_MARKS = {doctor_mod.OK: lambda: ui.ok(ui.ON), doctor_mod.WARN: lambda: ui.warn("!"),
          doctor_mod.FAIL: lambda: ui.bad(ui.OFF), doctor_mod.INFO: lambda: ui.grey("i")}


def cmd_doctor(app, args):
    """Check every step between an installed game and loaded mods."""
    print()
    print(ui.header("Doctor"))
    print()
    app._summary = False
    installed = app.mods(refresh=True) if app.conf.configured else []
    with ui.spinner("Checking your setup..."):
        catalog = app.catalog_or_cache(quiet=True) if app.conf.configured else None
        offer = None
        if app.conf.configured and app.api_state(refresh=True).installed:
            try:
                offer = api_mod.available(app.conf, app.api_state())
            except api_mod.ApiError:
                offer = None
        checks = doctor_mod.run(app.conf, installed, catalog, offer)

    fixable = []
    for check in checks:
        print("  " + _MARKS[check.status]() + " " + (
            ui.white(check.title) if check.status == doctor_mod.OK
            else ui.bold(ui.white(check.title))))
        for line in check.detail:
            print("      " + ui.grey(line))
        if check.fix is not None:
            fixable.append(check)

    print()
    failures = sum(1 for c in checks if c.status == doctor_mod.FAIL)
    warnings = sum(1 for c in checks if c.status == doctor_mod.WARN)
    if not failures and not warnings:
        ui.good("Everything checks out.")
        print()
        return
    ui.info("%s, %s." % (ui.plural(failures, "problem"), ui.plural(warnings, "warning")))
    for check in fixable:
        print()
        if ui.confirm("%s?" % check.fix_label.capitalize(), True):
            try:
                ui.good(check.fix())
                app.invalidate()
            except (OSError, api_mod.ApiError) as error:
                ui.fail(str(error))
    if app.api_state(refresh=True).status == "vanilla":
        print()
        app.asked_api = False
        ensure_api(app)
    print()


def cmd_open(app, args):
    """Open a Vengefly-relevant folder in Finder / Explorer / the file manager."""
    saves = saves_mod.find_save_dir(app.conf) if app.conf.configured else None
    targets = {
        "mods": app.conf.mods_dir,
        "game": app.conf.game,
        "managed": app.conf.managed,
        "saves": saves,
        "logs": saves,
        "backups": cfg.BACKUP_DIR,
        "downloads": app.conf.downloads,
        "vengefly": cfg.STATE_DIR,
    }
    which = (args[0].lower() if args else "mods")
    if which not in targets:
        return usage("/open [%s]" % "|".join(targets))
    folder = targets[which]
    if folder is None or not Path(folder).exists():
        ui.fail("No %s folder yet." % which)
        return
    command = plat.opener()
    if command is None:
        ui.info(str(folder))
        return
    try:
        plat.spawn(command + [str(folder)])
        ui.good("Opened " + ui.grey(str(folder)))
    except OSError:
        ui.info(str(folder))


# =================================================================== OTHER

def cmd_help(app, args):
    if args:
        name = args[0].lstrip("/").lower()
        entry = COMMANDS.get(name)
        if entry is None:
            ui.fail("No command " + ui.bold("/" + name) + ".")
            return
        print()
        print("  " + ui.accent("/" + ALIASES.get(name, name)) + " " + ui.grey(entry[1]))
        print("  " + entry[2])
        if len(entry) > 4 and entry[4]:
            print()
            for line in entry[4]:
                print("  " + ui.grey(line))
        print()
        return

    print()
    print("  " + ui.bold(ui.accent("Vengefly")) + ui.grey(" — Hollow Knight mod manager"))
    for group in ("MODS", "PROFILES", "GAME", "OTHER"):
        print()
        print(ui.section("  " + group))
        for name, entry in COMMANDS.items():
            if entry[3] != group or name in ALIASES or name in HIDDEN:
                continue
            invocation = "/" + name + (" " + entry[1] if entry[1] else "")
            print("  " + ui.pad(ui.accent(invocation), 28) + ui.grey(entry[2]))
            for sub_invocation, sub_text in SUBCOMMANDS.get(name, ()):
                print("  " + ui.pad(ui.accent(sub_invocation), 28) + ui.grey(sub_text))
    print()
    print(ui.section("  EXAMPLES"))
    for line in ["/search              browse ModLinks by category and install",
                 "/search #boss        only boss mods",
                 "/toggle              turn mods on and off",
                 "/api off             play vanilla without uninstalling",
                 "/doctor              work out why mods aren't loading"]:
        print("  " + ui.grey(line))
    print()
    ui.info("In any list: / filters, space marks, enter confirms, q backs out.")
    print()


def cmd_clear(app, args):
    os.system("cls" if os.name == "nt" else "clear")
    print()
    print(ui.title())
    print()


def cmd_exit(app, args):
    if app.conf["remember_profile"]:
        app.profiles.save()
    app.running = False
    print(ui.grey("  Bye."))


def usage(text):
    ui.info("Usage: " + text)


def _human_size(path):
    try:
        size = path.stat().st_size if path.is_file() else 0
    except OSError:
        return ""
    return _bytes(size) if size else ""


SUBCOMMANDS = {
    "profiles": (
        ("/profiles <name>", "Switch straight to a profile"),
        ("/profiles share", "Print a code that recreates this profile"),
        ("/profiles import <code>", "Recreate someone else's profile"),
    ),
    "api": (
        ("/api install", "Install or update the Modding API"),
        ("/api off", "Play vanilla, mods kept"),
        ("/api on", "Bring the mods back"),
    ),
}

# name -> (handler, args, description, group, [extra help lines])
COMMANDS = {
    "search":   (cmd_search, "", "Browse and install from ModLinks", "MODS",
                 ["/search          every mod, grouped by category",
                  "/search <words>  search by name, author or description",
                  "/search #boss    filter by tag: #gameplay #cosmetic #utility ...",
                  "Space marks mods, enter installs them with their dependencies."]),
    "toggle":   (cmd_toggle, "", "Turn mods on and off", "MODS",
                 ["Arrow keys and space, or /toggle <mod> to flip one."]),
    "add":      (cmd_add, "", "Install from Downloads, ModLinks or a link", "MODS",
                 ["New mods in Downloads are picked up by themselves while",
                  "Vengefly is open, or the next time it opens.",
                  "/add            pick from Downloads in a list",
                  "/add all        install everything in Downloads",
                  "/add <name>     from Downloads or ModLinks",
                  "/add <path>     a zip, dll or folder dragged into the terminal",
                  "/add <url>      download a zip or dll and install it"]),
    "remove":   (cmd_remove, "<mod>", "Uninstall a mod", "MODS"),
    "info":     (cmd_info, "<mod>", "Mod details and dependency tree", "MODS"),
    "updates":  (cmd_updates, "", "Update mods, the API, and Vengefly itself", "MODS",
                 ["/updates --refresh   re-download ModLinks first"]),
    "pin":      (cmd_pin, "<mod>", "Keep a mod at its current version", "MODS",
                 ["/pin <mod> again to unpin. /pin alone lists pinned mods."]),
    "missing":  (cmd_missing, "", "Find and fix missing dependencies", "MODS",
                 ["Uses ModLinks' dependency lists and each DLL's own references."]),

    "profiles": (cmd_profiles, "", "Switch, create, share and delete profiles",
                 "PROFILES",
                 ["Arrow keys; n new, r rename, s save, c share, d delete.",
                  "/profiles <name> switches straight to one."]),

    "api":      (cmd_api, "", "Install, update or switch off the Modding API", "GAME",
                 ["/api              status and latest version",
                  "/api install      install or update it (verified, version-matched)",
                  "/api off | on     swap vanilla in and out, mods kept",
                  "/api uninstall    back to vanilla for good"]),
    "launch":   (cmd_launch, "", "Launch Hollow Knight", "GAME"),
    "doctor":   (cmd_doctor, "", "Find out why mods aren't loading", "GAME",
                 ["Checks the API, the vanilla backup, the last ModLog, folder",
                  "layout, duplicates and dependencies, and fixes what it can."]),
    "backup":   (cmd_backup, "", "Snapshot your save files", "GAME",
                 ["/backup           choose which slots to back up",
                  "/backup all       the whole save folder",
                  "/backup list      show what you have",
                  "/backup restore   put one back (experimental)"]),
    "logs":     (cmd_logs, "", "What the Modding API logged", "GAME",
                 ["/logs            which mods loaded or failed last run",
                  "/logs 100        last 100 lines of ModLog.txt",
                  "/logs --errors   errors and warnings only",
                  "/logs old        an earlier run's ModLog",
                  "/logs player     Unity's own Player.log"]),
    "setup":    (cmd_setup, "", "Find the game, install the Modding API", "GAME"),

    "settings": (cmd_settings, "", "Everything toggleable", "OTHER"),
    "open":     (cmd_open, "", "Open the mods, saves or game folder", "OTHER",
                 ["/open [mods|game|managed|saves|logs|backups|downloads|vengefly]"]),
    "help":     (cmd_help, "", "Show this help", "OTHER"),
    "clear":    (cmd_clear, "", "Clear the terminal", "OTHER"),
    "exit":     (cmd_exit, "", "Exit Vengefly", "OTHER"),
}

# Real commands kept out of /help: scripts and muscle memory still want them.
HIDDEN = {
    "ls":       (cmd_ls, "", "List installed mods as text", "MODS",
                 ["--enabled / --disabled to filter, --json for scripts"]),
    "enable":   (cmd_enable, "<mod>", "Enable a mod by name", "MODS"),
    "disable":  (cmd_disable, "<mod>", "Disable a mod by name", "MODS"),
    "path":     (cmd_path, "", "Show configured paths", "GAME"),
}
COMMANDS.update(HIDDEN)

ALIASES = {
    "list": "ls", "quit": "exit", "q": "exit", "install": "add",
    "uninstall": "remove", "rm": "remove", "find": "search", "?": "help",
    "fix": "missing", "deps-check": "missing", "mods": "toggle", "m": "toggle",
    "t": "toggle", "switch": "profiles", "sw": "profiles",
    "profile": "profiles", "deps": "info", "update": "updates",
    "browse": "search", "s": "search", "check": "doctor", "paths": "path",
    "upgrade": "updates", "play": "launch", "run": "launch", "log": "logs",
    "config": "settings", "modlog": "logs", "unpin": "pin", "modding-api": "api",
}
for alias, target in ALIASES.items():
    COMMANDS[alias] = COMMANDS[target]


def _label_for(installed):
    """Shortest string per mod that find() will resolve back to that same mod."""
    counts = {}
    for mod in installed:
        key = mod.name.lower()
        counts[key] = counts.get(key, 0) + 1
    return {mod.id: mod.name if counts[mod.name.lower()] == 1 else mod.id
            for mod in installed}


def _installable_downloads(app):
    """Things in the Downloads folder that actually contain mod assemblies.

    Returns [(path, description)], newest first.
    """
    folder = app.conf.downloads
    if not folder.is_dir():
        return []
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []

    # Never offer the game itself, or the wrapper it lives inside.
    excluded = set()
    for candidate in (app.conf.game, app.conf.wrapper):
        if candidate:
            try:
                excluded.add(candidate.resolve())
                excluded.update(parent.resolve() for parent in candidate.parents)
            except OSError:
                pass

    items = []
    for path in entries:
        try:
            if path.resolve() in excluded:
                continue
        except OSError:
            continue
        description = mods_mod.describe_archive(path)
        if description is None:
            continue
        try:
            items.append((path, description, path.stat().st_mtime))
        except OSError:
            continue
    items.sort(key=lambda row: -row[2])
    return [(path, description) for path, description, _ in items[:60]]


def arg_provider(app):
    """Completion for a command's argument: mod names, profiles, downloads.

    Runs on every keystroke, so it never makes a network call - ModLinks is
    consulted only if it's already cached.
    """
    downloads_cache = {"stamp": 0.0, "items": []}

    def mod_rows(command, partial):
        installed = app.mods()
        found = mods_mod.find(installed, partial) if partial.strip() else installed
        labels = _label_for(installed)
        rows = []
        for mod in found[:20]:
            meta = " ".join(x for x in (mod.version, _source_label(mod)) if x)
            rows.append(prompt_mod.Entry(
                "%s %s" % (ui.ON if mod.enabled else ui.OFF, labels[mod.id]), meta,
                insert="/%s %s" % (command, labels[mod.id])))
        return rows

    def profile_rows(command, partial):
        folded = partial.strip().lower()
        rows = []
        for word, text in (("share", "print a share code"), ("import", "paste a share code")):
            if folded and not word.startswith(folded):
                continue
            rows.append(prompt_mod.Entry(word, text, insert="/%s %s " % (command, word)))
        for name in app.profiles.names:
            if folded and folded not in name.lower():
                continue
            active = " (active)" if name == app.profiles.active else ""
            rows.append(prompt_mod.Entry(name, "profile" + active,
                                         insert="/%s %s" % (command, name)))
        return rows

    def catalog_rows(command, partial, limit):
        folded = modlinks.fold(partial)
        rows = []
        if len(folded) < 2:
            return rows
        catalog = app.cached_catalog()
        if catalog is None:
            return rows
        for listing in modlinks.search(catalog, partial, limit=limit):
            rows.append(prompt_mod.Entry(listing["name"], "ModLinks " + listing["version"],
                                         insert="/%s %s" % (command, listing["name"])))
        return rows

    def download_rows(command, partial):
        now = time.time()
        if now - downloads_cache["stamp"] > 5:
            downloads_cache["items"] = _installable_downloads(app)
            downloads_cache["stamp"] = now
        folded = modlinks.fold(partial)
        rows = []
        for path, description in downloads_cache["items"]:
            if folded and folded not in modlinks.fold(path.name):
                continue
            rows.append(prompt_mod.Entry(
                ui.truncate(path.name, 30), "Downloads · " + description,
                insert="/%s %s" % (command, path.name)))
            if len(rows) >= 10:
                break
        return rows + catalog_rows(command, partial, 20 - len(rows))

    def word_rows(command, partial, words):
        return [prompt_mod.Entry(name, text, insert="/%s %s" % (command, name))
                for name, text in words if name.startswith(partial.strip())]

    def provide(command, partial):
        entry = COMMANDS.get(command.lower())
        if entry is None:
            return []
        canonical = ALIASES.get(command.lower(), command.lower())
        if canonical == "add":
            return download_rows(command, partial)
        if canonical == "search":
            # Free text: Enter has to search for what was typed, so no
            # suggestions that it would complete into instead.
            return []
        if canonical == "open":
            return word_rows(command, partial, [(n, "folder") for n in (
                "mods", "game", "managed", "saves", "logs", "backups", "downloads",
                "vengefly")])
        if canonical == "logs":
            return word_rows(command, partial, (
                ("summary", "which mods loaded"), ("--errors", "errors and warnings only"),
                ("old", "an earlier run"), ("player", "Unity's Player.log"),
                ("100", "last 100 lines")))
        if canonical == "api":
            return word_rows(command, partial, (
                ("install", "install or update"), ("off", "play vanilla"),
                ("on", "bring mods back"), ("uninstall", "remove for good")))
        if canonical == "backup":
            return word_rows(command, partial, (
                ("all", "the whole save folder"), ("list", "existing backups"),
                ("restore", "put one back")))
        if canonical == "profiles":
            return profile_rows(command, partial)
        if canonical == "toggle" or "<mod>" in entry[1]:
            return mod_rows(command, partial)
        return []

    return provide


def menu_entries():
    """Rows for the slash menu: the visible commands, plus listed subcommands."""
    entries = []
    for name, entry in COMMANDS.items():
        if name in ALIASES or name in HIDDEN:
            continue
        entries.append(prompt_mod.Entry.command(name, entry[1], entry[2]))
    for subs in SUBCOMMANDS.values():
        for invocation, description in subs:
            words = invocation.lstrip("/").split()
            if len(words) < 2 or words[1].startswith("<"):
                continue
            entries.append(prompt_mod.Entry.command(
                " ".join(words[:2]), " ".join(words[2:]), description))
    entries.sort(key=lambda e: e.key)
    return entries


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    app = App()

    if argv and argv[0] in ("-h", "--help"):
        cmd_help(app, [])
        return 0
    if argv and argv[0] in ("-v", "--version", "about"):
        print()
        print("  " + ui.bold(ui.accent("vengefly")) + ui.grey(" " + ui.VERSION))
        print("  " + ui.grey("A CLI mod manager for Hollow Knight, built on the"))
        print("  " + ui.grey("Modding API and ModLinks. Windows, macOS and Linux;"))
        print("  " + ui.grey("Steam, GOG and Xbox; native, or the Windows build"))
        print("  " + ui.grey("under Wineskin, Porting Kit, CrossOver, Whisky,"))
        print("  " + ui.grey("Wine or Proton."))
        print()
        print(ui.field("Python", "%d.%d.%d" % sys.version_info[:3], 10))
        host = plat.HOST_LABEL
        if plat.HOST == plat.MACOS:
            host += " · Apple Silicon" if plat.apple_silicon() else " · Intel"
        print(ui.field("Host", host, 10))
        print(ui.field("State", str(cfg.STATE_DIR), 10))
        print(ui.field("Game", app.conf["game_path"] or "not configured", 10))
        print()
        print("  " + ui.grey("MIT licensed. Named after the pale-skulled flies"))
        print("  " + ui.grey("that dive at you in the Forgotten Crossroads."))
        print()
        return 0

    if argv:
        # One-shot mode: vengefly ls, vengefly launch, ...
        app.dispatch(" ".join(argv))
        return 0

    if not app.conf.configured and app.conf["game_path"] and sys.stdin.isatty():
        print()
        print(ui.title())
        print()
        relocate(app)
        app.repl()
        return 0

    if not app.conf.configured:
        print()
        print(ui.title())
        print()
        ui.note("No Hollow Knight install configured yet - let's find it.")
        if sys.stdin.isatty():
            cmd_setup(app, [])
        app.repl()
        return 0

    app.repl()
    return 0
