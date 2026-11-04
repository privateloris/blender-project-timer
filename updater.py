# Project Timer -- Blender add-on
# Copyright (C) 2026 Loris van Gils
# SPDX-License-Identifier: GPL-3.0-or-later
# This program is free software: see LICENSE for the full text.

"""
Addon Updater
=============

Drop-in update mechanism for Blender addons. Self-contained: just copy this
file into your addon package.

Integration (in your addon's __init__.py)::

    from . import updater as _updater_mod

    _UPDATER = _updater_mod.AddonUpdater(
        addon_id=__name__,
        current_version=bl_info["version"],
        manifest_url="https://your.server/api/plugins/yourplugin/latest",
    )

    UPDATER_OT_check, UPDATER_OT_install = _updater_mod.make_operators(_UPDATER)

    class YourPreferences(AddonPreferences):
        bl_idname = __name__

        updater_check_interval: EnumProperty(
            name="Check for updates",
            items=_updater_mod.INTERVAL_PROP_ITEMS,
            default='WEEKLY',
        )

        def draw(self, context):
            layout = self.layout
            # ... your own settings ...
            _updater_mod.draw_section(layout, _UPDATER, self)

    classes = (..., UPDATER_OT_check, UPDATER_OT_install, ...)

    def register():
        for cls in classes:
            bpy.utils.register_class(cls)
        _updater_mod.schedule_startup_check(
            _UPDATER,
            lambda: bpy.context.preferences.addons[__name__].preferences,
        )

Settings persistence
--------------------
AddonPreferences are stored in ``userpref.blend``, keyed by ``bl_idname``.
They survive file replacement automatically, so the updater only ever
touches the addon's own files. New properties added in a later version
will receive their declared default; removed ones are dropped silently.
"""

import os
import json
import time
import zipfile
import tempfile
import threading
import hashlib
import urllib.request
import urllib.error

import bpy
from bpy.types import Operator


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

INTERVAL_PROP_ITEMS = [
    ('NEVER',   "Never",   "Don't check for updates automatically"),
    ('DAILY',   "Daily",   "Check once per day at most"),
    ('WEEKLY',  "Weekly",  "Check once per week at most"),
    ('MONTHLY', "Monthly", "Check once per month at most"),
]

_INTERVAL_SECONDS = {
    'NEVER':   0,
    'DAILY':   24 * 3600,
    'WEEKLY':  7 * 24 * 3600,
    'MONTHLY': 30 * 24 * 3600,
}

# Hard download size cap, 100 MB.
_MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024


# ---------------------------------------------------------------------------
# Core updater
# ---------------------------------------------------------------------------

class AddonUpdater:
    """Manages update state for a single addon."""

    def __init__(self, addon_id, current_version, manifest_url):
        self.addon_id = addon_id
        self.current_version = tuple(current_version)
        self.manifest_url = manifest_url

        self._lock = threading.Lock()
        self._state_path = self._build_state_path()
        self._state = self._load_state()

        # Transient runtime flags (not persisted)
        self.is_checking = False
        self.is_installing = False
        self.last_check_status = None  # None | 'success' | 'error'
        self.last_error = None
        self.install_message = None

    # ------------------------------------------------------------------ paths

    def _build_state_path(self):
        user_path = bpy.utils.resource_path('USER')
        state_dir = os.path.join(user_path, 'config', 'addon_updates')
        os.makedirs(state_dir, exist_ok=True)
        safe = self.addon_id.replace('.', '_').replace('/', '_').replace('\\', '_')
        return os.path.join(state_dir, f'{safe}.json')

    def _load_state(self):
        try:
            with open(self._state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    def _save_state(self):
        try:
            with open(self._state_path, 'w', encoding='utf-8') as f:
                json.dump(self._state, f, indent=2)
        except OSError:
            pass

    # ------------------------------------------------------------- accessors

    @property
    def last_check_time(self):
        return self._state.get('last_check', 0)

    @property
    def latest_manifest(self):
        return self._state.get('latest_manifest')

    @property
    def latest_version_tuple(self):
        m = self.latest_manifest
        if not m:
            return None
        v = m.get('version_tuple')
        return tuple(v) if v else None

    @property
    def latest_version_string(self):
        m = self.latest_manifest
        return m.get('version') if m else None

    def is_update_available(self):
        lv = self.latest_version_tuple
        return lv is not None and lv > self.current_version

    def time_since_last_check(self):
        return time.time() - self.last_check_time

    def needs_check(self, interval_seconds):
        if interval_seconds <= 0:
            return False
        return self.time_since_last_check() > interval_seconds

    # ------------------------------------------------------------------ check

    def check(self, timeout=10):
        """Synchronously fetch the latest manifest. Returns True on success."""
        with self._lock:
            self.is_checking = True
            self.last_error = None
        try:
            req = urllib.request.Request(
                self.manifest_url,
                headers={'User-Agent': f'BlenderAddonUpdater/{self.addon_id}'},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read(_MAX_DOWNLOAD_BYTES)
                data = json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict) or 'version_tuple' not in data:
                raise ValueError("Invalid manifest format")
            self._state['latest_manifest'] = data
            self._state['last_check'] = time.time()
            self._save_state()
            self.last_check_status = 'success'
            return True
        except (urllib.error.URLError, ValueError, json.JSONDecodeError, OSError) as e:
            self.last_check_status = 'error'
            self.last_error = str(e)
            return False
        finally:
            with self._lock:
                self.is_checking = False

    def check_async(self, on_complete=None):
        """Run check() in a background thread."""
        if self.is_checking:
            return

        def _worker():
            success = self.check()

            def _on_main():
                if on_complete is not None:
                    try:
                        on_complete(success)
                    except Exception:
                        pass
                _redraw_preferences()
                return None

            bpy.app.timers.register(_on_main, first_interval=0.0)

        threading.Thread(target=_worker, daemon=True).start()

    # ---------------------------------------------------------------- install

    def install_update(self, timeout=60):
        """Download and replace addon files. Returns (success, message)."""
        manifest = self.latest_manifest
        if not manifest:
            return False, "No update information. Run a check first."

        download_url = manifest.get('download_url')
        if not download_url:
            return False, "Manifest has no download URL."

        # Download
        try:
            req = urllib.request.Request(
                download_url,
                headers={'User-Agent': f'BlenderAddonUpdater/{self.addon_id}'},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                data = response.read(_MAX_DOWNLOAD_BYTES + 1)
            if len(data) > _MAX_DOWNLOAD_BYTES:
                return False, "Download exceeds maximum size."
        except (urllib.error.URLError, OSError) as e:
            return False, f"Download failed: {e}"

        # Optional checksum verification
        expected = manifest.get('sha256')
        if expected:
            actual = hashlib.sha256(data).hexdigest()
            if actual.lower() != expected.lower():
                return False, "Checksum mismatch. Aborting to protect your install."

        # Verify and extract
        tmp_fd, tmp_path = tempfile.mkstemp(suffix='.zip')
        try:
            with os.fdopen(tmp_fd, 'wb') as f:
                f.write(data)

            try:
                zf = zipfile.ZipFile(tmp_path)
            except zipfile.BadZipFile:
                return False, "Downloaded file is not a valid ZIP."

            with zf:
                if zf.testzip() is not None:
                    return False, "Downloaded archive is corrupt."

                addon_dir = os.path.dirname(os.path.abspath(__file__))
                if not _is_safe_addon_dir(addon_dir):
                    return False, f"Refusing to write to {addon_dir!r}."

                try:
                    _extract_replacing(zf, addon_dir)
                except Exception as e:
                    return False, f"Extraction failed: {e}"

            new_version = manifest.get('version', 'unknown')
            return True, (
                f"Update to v{new_version} installed. "
                "Restart Blender (or disable and re-enable the addon) to load it."
            )
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------

def _is_safe_addon_dir(path):
    """Refuse to write outside a directory that looks like an addon package."""
    if not path or path in ('/', '\\'):
        return False
    if not os.path.isdir(path):
        return False
    return os.path.isfile(os.path.join(path, '__init__.py'))


def _extract_replacing(zf, target_dir):
    """Extract ZIP into target_dir, overwriting existing files.

    Auto-strips a single top-level folder if present (typical Blender
    addon ZIP layout). Refuses path-traversal entries.
    """
    names = [n for n in zf.namelist() if not n.endswith('/')]
    if not names:
        raise ValueError("Empty archive")

    first_parts = {n.split('/', 1)[0] for n in names}
    if len(first_parts) == 1 and all('/' in n for n in names):
        prefix = first_parts.pop() + '/'
    else:
        prefix = ''

    target_norm = os.path.normpath(target_dir) + os.sep

    for member in zf.infolist():
        if member.is_dir():
            continue
        name = member.filename
        if prefix and name.startswith(prefix):
            name = name[len(prefix):]
        if not name:
            continue

        dest = os.path.normpath(os.path.join(target_dir, name))
        if not (dest == os.path.normpath(target_dir) or dest.startswith(target_norm)):
            raise ValueError(f"Unsafe path in archive: {member.filename}")

        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with zf.open(member) as src, open(dest, 'wb') as dst:
            dst.write(src.read())


def _redraw_preferences():
    """Force preferences windows to redraw so they pick up new state."""
    try:
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'PREFERENCES':
                    area.tag_redraw()
    except Exception:
        pass
    return None


def get_interval_seconds(interval_key):
    return _INTERVAL_SECONDS.get(interval_key, 0)


# ---------------------------------------------------------------------------
# Operator factory
# ---------------------------------------------------------------------------

def make_operators(updater):
    """Build per-addon operator classes bound to the given updater instance.

    Returns (CheckOp, InstallOp). Add both to your `classes` tuple.
    """
    safe = updater.addon_id.replace('.', '_').replace('/', '_').lower()

    class CheckOp(Operator):
        """Check for updates"""
        bl_idname = f"addon_updater.check_{safe}"
        bl_label = "Check for Updates"
        bl_options = {'INTERNAL'}

        def execute(self, context):
            if updater.is_checking:
                self.report({'INFO'}, "Already checking…")
                return {'CANCELLED'}
            updater.check_async()
            self.report({'INFO'}, "Checking for updates…")
            return {'FINISHED'}

    class InstallOp(Operator):
        """Download and install the latest version"""
        bl_idname = f"addon_updater.install_{safe}"
        bl_label = "Install Update"
        bl_options = {'INTERNAL'}

        @classmethod
        def poll(cls, context):
            return updater.is_update_available() and not updater.is_installing

        def execute(self, context):
            updater.is_installing = True
            try:
                success, message = updater.install_update()
            finally:
                updater.is_installing = False
            updater.install_message = message
            _redraw_preferences()
            self.report({'INFO' if success else 'ERROR'}, message)
            return {'FINISHED'} if success else {'CANCELLED'}

    CheckOp.__name__ = f"ADDON_UPDATER_OT_check_{safe}"
    InstallOp.__name__ = f"ADDON_UPDATER_OT_install_{safe}"
    return CheckOp, InstallOp


# ---------------------------------------------------------------------------
# UI drawing
# ---------------------------------------------------------------------------

def draw_section(layout, updater, prefs, *, interval_prop="updater_check_interval"):
    """Draw the update settings section into `layout`."""
    box = layout.box()
    box.label(text="Updates", icon='FILE_REFRESH')

    cur = ".".join(str(x) for x in updater.current_version)
    box.label(text=f"Current version: {cur}")

    box.prop(prefs, interval_prop)

    # Status
    status = box.column(align=True)
    if updater.is_checking:
        status.label(text="Checking…", icon='SORTTIME')
    elif updater.is_installing:
        status.label(text="Installing…", icon='SORTTIME')
    elif updater.last_check_time:
        ago = _humanize_seconds(time.time() - updater.last_check_time)
        latest = updater.latest_version_string
        if updater.is_update_available():
            status.label(text=f"Update available: v{latest}", icon='IMPORT')
        elif latest:
            status.label(text=f"Up to date (checked {ago} ago)", icon='CHECKMARK')
        else:
            status.label(text=f"Last check: {ago} ago", icon='TIME')
        if updater.last_check_status == 'error' and updater.last_error:
            status.label(text=f"Last error: {updater.last_error}", icon='ERROR')
    else:
        status.label(text="Never checked", icon='QUESTION')

    if updater.install_message:
        status.label(text=updater.install_message, icon='INFO')

    # Buttons
    safe = updater.addon_id.replace('.', '_').replace('/', '_').lower()
    row = box.row(align=True)
    row.scale_y = 1.2
    row.operator(f"addon_updater.check_{safe}", text="Check Now", icon='FILE_REFRESH')
    if updater.is_update_available():
        row.operator(f"addon_updater.install_{safe}", text="Install", icon='IMPORT')

    # Changelog preview
    if updater.is_update_available() and updater.latest_manifest:
        changelog = updater.latest_manifest.get('changelog')
        if changelog:
            sub = box.box()
            sub.label(text="What's new:")
            for line in changelog.splitlines()[:8]:
                if line.strip():
                    sub.label(text=line.strip())


def _humanize_seconds(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


# ---------------------------------------------------------------------------
# Startup scheduler
# ---------------------------------------------------------------------------

def schedule_startup_check(updater, prefs_getter, delay=3.0):
    """Kick off a background check shortly after Blender finishes loading.

    Respects the user's configured interval. Safe to call from register().
    """
    def _maybe_check():
        try:
            prefs = prefs_getter()
            key = getattr(prefs, "updater_check_interval", 'WEEKLY')
            interval = get_interval_seconds(key)
            if updater.needs_check(interval):
                updater.check_async()
        except Exception:
            pass
        return None  # don't repeat

    bpy.app.timers.register(_maybe_check, first_interval=delay)
