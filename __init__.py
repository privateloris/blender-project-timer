# Project Timer -- Blender add-on
# Copyright (C) 2026 Loris van Gils
# SPDX-License-Identifier: GPL-3.0-or-later
# This program is free software: see LICENSE for the full text.

import bpy
import time
import os
import csv
import json
import tempfile
import webbrowser
from datetime import datetime
from bpy.utils import previews
from bpy.app.handlers import persistent
from bpy_extras.io_utils import ExportHelper

bl_info = {
    "name": "Project Timer",
    "author": "Loris van Gils",
    "version": (1, 8, 1),
    "blender": (4, 0, 0),
    "location": "Info",
    "description": "Track work sessions with pause detection via sidecar file and CSV export",
    "category": "Interface",
    "support": "COMMUNITY",
    "license": "GPL-3.0-or-later",
}

# === Hardcoded constants ===
ACTIVITY_THRESHOLD = 30          # seconds; below this delta counts as active time
SIDECAR_WRITE_THROTTLE = 5       # seconds between heartbeat writes
SIDECAR_SCHEMA_VERSION = 1
SIDECAR_EXTENSION = ".timer.json"

icons_dir = os.path.join(os.path.dirname(__file__), "icons")

# === Module-level state ===
_last_sidecar_write = 0
_previous_sidecar_path = None
_sidecar_write_warned = False


# ============================================================
# Updater + social links integration
# ============================================================

from . import updater as _updater_mod

# --- CONFIGURE -------------------------------------------------------------
ADDON_KEY = "projecttimer"
MANIFEST_URL = "https://raw.githubusercontent.com/privateloris/blender-project-timer/main/manifest.json"
SOCIAL_LINKS = [
    ("privateloris/blender-project-timer", "https://github.com/privateloris/blender-project-timer", 'URL'),
]
SOCIAL_HEADER = "GitHub"
SOCIAL_HEADER_ICON = 'WORLD'
# ---------------------------------------------------------------------------

_UPDATER = _updater_mod.AddonUpdater(
    addon_id=__name__,
    current_version=bl_info["version"],
    manifest_url=MANIFEST_URL,
)
_OT_check_update, _OT_install_update = _updater_mod.make_operators(_UPDATER)


class ADDON_OT_open_url(bpy.types.Operator):
    """Open a URL in the default browser"""
    bl_idname = "%s.open_url" % ADDON_KEY
    bl_label = "Open URL"
    bl_options = {'INTERNAL'}

    url: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        if self.url:
            webbrowser.open(self.url)
        return {'FINISHED'}


def draw_social_footer(layout):
    """Draw the social/links footer. Call from the preferences draw()."""
    if not SOCIAL_LINKS:
        return
    layout.separator(factor=2.0)
    box = layout.box()
    box.label(text=SOCIAL_HEADER, icon=SOCIAL_HEADER_ICON)
    for label, url, icon in SOCIAL_LINKS:
        row = box.row()
        row.scale_y = 1.2
        op = row.operator("%s.open_url" % ADDON_KEY, text=label, icon=icon)
        op.url = url


def _log(message):
    """Print a warning to the Blender console."""
    print(f"[Project Timer] {message}")


# ============================================================
# Utility functions
# ============================================================

def format_time(seconds):
    seconds = int(max(0, seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}"


def format_clock(timestamp):
    try:
        return datetime.fromtimestamp(int(timestamp)).strftime('%H:%M')
    except (ValueError, OSError, OverflowError):
        return "--:--"


def calculate_time_to_add(context):
    minutes = max(0, context.scene.project_timer_minutes)
    hours = max(0, context.scene.project_timer_hours)
    return minutes * 60 + hours * 3600


def reset_time_inputs(context):
    context.scene.project_timer_minutes = 0
    context.scene.project_timer_hours = 0


def _get_prefs():
    try:
        return bpy.context.preferences.addons[__name__].preferences
    except (KeyError, AttributeError):
        return None


def _get_pause_prompt_threshold():
    prefs = _get_prefs()
    if prefs is None:
        return 300
    return max(ACTIVITY_THRESHOLD, prefs.pause_prompt_threshold)


def _get_auto_accept_threshold():
    prefs = _get_prefs()
    if prefs is None:
        return 7200
    return max(_get_pause_prompt_threshold() + 1, prefs.auto_accept_threshold)


def _sidecar_enabled():
    prefs = _get_prefs()
    return prefs is None or prefs.use_sidecar


def _get_active_scene():
    """Return the active scene, or None if context is not ready."""
    return getattr(bpy.context, 'scene', None)


# ============================================================
# Sidecar file: reliable cross-restart pause detection
# ============================================================

def _get_sidecar_path():
    """Sidecar lives next to the .blend file. Returns None if disabled or unsaved."""
    if not _sidecar_enabled():
        return None
    if not bpy.data.filepath:
        return None
    return bpy.data.filepath + SIDECAR_EXTENSION


def _read_sidecar():
    """Read and validate the sidecar at the current .blend location."""
    path = _get_sidecar_path()
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        schema = data.get("schema")
        if not isinstance(schema, int) or schema < 1 or schema > SIDECAR_SCHEMA_VERSION:
            _log(f"Sidecar at {path} has unsupported schema {schema!r}, ignoring")
            return None
        return data
    except (OSError, ValueError) as e:
        _log(f"Could not read sidecar at {path}: {e}")
        return None


def _write_sidecar(force=False):
    """Atomically persist heartbeat, sessions, and pending pause to the sidecar. Throttled."""
    global _last_sidecar_write, _sidecar_write_warned
    now = int(time.time())
    if not force and now - _last_sidecar_write < SIDECAR_WRITE_THROTTLE:
        return

    path = _get_sidecar_path()
    if not path:
        return
    if not hasattr(bpy, 'projectSessionStart'):
        return

    scene = _get_active_scene()
    sessions_data = []
    pending_pause_data = None
    if scene is not None:
        try:
            for s in scene.project_timer_sessions:
                start = int(s.start_timestamp)
                end = int(s.end_timestamp)
                duration = int(s.duration)
                if start <= 0 or end <= start or duration <= 0:
                    continue
                sessions_data.append({
                    "start": start,
                    "end": end,
                    "duration": duration,
                })
            pp = scene.project_timer_pending_pause
            if pp.is_active and pp.before_end > 0 and pp.after_start > pp.before_end:
                pending_pause_data = {
                    "before_end": int(pp.before_end),
                    "after_start": int(pp.after_start),
                }
        except Exception as e:
            _log(f"Could not collect session data: {e}")

    data = {
        "schema": SIDECAR_SCHEMA_VERSION,
        "last_heartbeat": int(bpy.projectSessionLastActivity),
        "current_session_start": int(bpy.projectSessionStart),
        "project_time": int(max(0, getattr(bpy, 'projectTime', 0))),
        "sessions": sessions_data,
    }
    if pending_pause_data is not None:
        data["pending_pause"] = pending_pause_data

    tmp_path = None
    try:
        dir_name = os.path.dirname(path) or "."
        fd, tmp_path = tempfile.mkstemp(dir=dir_name, prefix=".timer.", suffix=".tmp")
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, path)
        tmp_path = None
        _last_sidecar_write = now
    except OSError as e:
        if not _sidecar_write_warned:
            _log(f"Could not write sidecar at {path}: {e}")
            _sidecar_write_warned = True
    finally:
        if tmp_path is not None:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _delete_sidecar(path):
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as e:
        _log(f"Could not delete sidecar at {path}: {e}")


def _merge_sessions_from_sidecar(scene, sidecar_data):
    """Import any sidecar sessions missing from the scene (crash recovery)."""
    if not sidecar_data:
        return
    sidecar_sessions = sidecar_data.get("sessions") or []
    if not sidecar_sessions:
        return
    existing = {(s.start_timestamp, s.end_timestamp) for s in scene.project_timer_sessions}
    for sc in sidecar_sessions:
        try:
            start = int(sc["start"])
            end = int(sc["end"])
            duration = int(sc.get("duration", end - start))
            if duration <= 0 or start <= 0 or end <= start:
                continue
            if (start, end) in existing:
                continue
            session = scene.project_timer_sessions.add()
            session.start_timestamp = start
            session.end_timestamp = end
            session.duration = duration
            existing.add((start, end))
        except (KeyError, ValueError, TypeError):
            continue


# ============================================================
# Session and pause helpers
# ============================================================

def _close_current_session(scene, end_timestamp=None):
    """Persist the running in-memory session into the scene history."""
    if not hasattr(bpy, 'projectSessionStart'):
        return False
    start = int(bpy.projectSessionStart)
    end = int(end_timestamp if end_timestamp is not None else bpy.projectSessionLastActivity)
    duration = end - start
    if duration <= 0 or start <= 0:
        return False
    session = scene.project_timer_sessions.add()
    session.start_timestamp = start
    session.end_timestamp = end
    session.duration = duration
    return True


def _start_new_session(now):
    bpy.projectSessionStart = int(now)
    bpy.projectSessionLastActivity = int(now)


def _set_pending_pause(scene, before_end, after_start):
    if before_end <= 0 or after_start <= before_end:
        return False
    pp = scene.project_timer_pending_pause
    pp.before_end = int(before_end)
    pp.after_start = int(after_start)
    pp.is_active = True
    return True


def _clear_pending_pause(scene):
    pp = scene.project_timer_pending_pause
    pp.is_active = False
    pp.before_end = 0
    pp.after_start = 0


def _auto_dismiss_pending_pause(scene):
    """Treat the currently pending pause as 'dismiss' (count gap as work time)."""
    pp = scene.project_timer_pending_pause
    if not pp.is_active:
        return
    gap = pp.after_start - pp.before_end
    if gap > 0:
        bpy.projectTime = max(0, getattr(bpy, 'projectTime', 0)) + gap
    _clear_pending_pause(scene)


def _resolve_load_gap(scene, last_heartbeat, session_start):
    """Decide what to do based on the gap between the sidecar heartbeat and now."""
    now = int(time.time())
    delta = max(0, now - last_heartbeat)
    pause_prompt = _get_pause_prompt_threshold()
    auto_accept = _get_auto_accept_threshold()

    bpy.projectSessionStart = session_start
    bpy.projectSessionLastActivity = last_heartbeat
    bpy.projectTimestamp = now

    if delta < ACTIVITY_THRESHOLD:
        return

    if delta >= auto_accept:
        if scene.project_timer_pending_pause.is_active:
            _auto_dismiss_pending_pause(scene)
        _close_current_session(scene)
        _start_new_session(now)
        return

    if delta >= pause_prompt:
        if scene.project_timer_pending_pause.is_active:
            _auto_dismiss_pending_pause(scene)
        _set_pending_pause(scene, last_heartbeat, now)
        bpy.projectSessionLastActivity = now
        return

    # Short gap: keep current session, nothing to record


def _initialize_session_state(scene):
    """Set up in-memory state from sidecar (if available) on plugin load or file load."""
    now = int(time.time())
    sidecar = _read_sidecar()

    if sidecar is not None:
        _merge_sessions_from_sidecar(scene, sidecar)

        last_heartbeat = 0
        session_start = 0
        try:
            last_heartbeat = int(sidecar.get("last_heartbeat", 0))
            session_start = int(sidecar.get("current_session_start", 0))
            if session_start <= 0 or last_heartbeat <= 0 or last_heartbeat < session_start:
                last_heartbeat = 0
                session_start = 0
        except (ValueError, TypeError):
            last_heartbeat = 0
            session_start = 0

        if last_heartbeat > 0 and session_start > 0:
            delta = max(0, now - last_heartbeat)

            if delta < ACTIVITY_THRESHOLD:
                # Continuous: restore pending pause from sidecar (more current than scene)
                sidecar_pp = sidecar.get("pending_pause")
                if sidecar_pp:
                    try:
                        be = int(sidecar_pp["before_end"])
                        af = int(sidecar_pp["after_start"])
                        _set_pending_pause(scene, be, af)
                    except (KeyError, ValueError, TypeError):
                        pass
            else:
                # Real gap: any old pending pause is stale, auto-dismiss it
                if scene.project_timer_pending_pause.is_active:
                    _auto_dismiss_pending_pause(scene)

            _resolve_load_gap(scene, last_heartbeat, session_start)
            return

    # No usable sidecar: start fresh
    if scene.project_timer_pending_pause.is_active:
        _auto_dismiss_pending_pause(scene)
    bpy.projectTimestamp = now
    _start_new_session(now)


# ============================================================
# Property groups
# ============================================================

class ProjectTimerSession(bpy.types.PropertyGroup):
    # IntProperty is 32-bit; unix timestamps work until Jan 2038.
    start_timestamp: bpy.props.IntProperty(name="Start")
    end_timestamp: bpy.props.IntProperty(name="End")
    duration: bpy.props.IntProperty(name="Duration")


class ProjectTimerPendingPause(bpy.types.PropertyGroup):
    is_active: bpy.props.BoolProperty(default=False)
    before_end: bpy.props.IntProperty(default=0)
    after_start: bpy.props.IntProperty(default=0)


# ============================================================
# Operators
# ============================================================

class ProjectTimerReset(bpy.types.Operator):
    bl_idname = "poject_timer.reset"
    bl_label = "Reset Project Timer"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        bpy.projectTime = 0
        _clear_pending_pause(context.scene)
        _write_sidecar(force=True)
        return {'FINISHED'}


class PROJECTTIMER_OT_add_time(bpy.types.Operator):
    bl_idname = "projecttimer.add_time"
    bl_label = "Add Time"

    def execute(self, context):
        bpy.projectTime = max(0, getattr(bpy, 'projectTime', 0)) + calculate_time_to_add(context)
        reset_time_inputs(context)
        _write_sidecar(force=True)
        return {'FINISHED'}


class PROJECTTIMER_OT_subtract_time(bpy.types.Operator):
    bl_idname = "projecttimer.subtract_time"
    bl_label = "Subtract Time"

    def execute(self, context):
        bpy.projectTime = max(0, getattr(bpy, 'projectTime', 0) - calculate_time_to_add(context))
        reset_time_inputs(context)
        _write_sidecar(force=True)
        return {'FINISHED'}


class PROJECTTIMER_OT_accept_pause(bpy.types.Operator):
    bl_idname = "projecttimer.accept_pause"
    bl_label = "Accept Pause"
    bl_description = "Treat the gap as a real pause: end the previous session, start a new one"

    def execute(self, context):
        scene = context.scene
        pp = scene.project_timer_pending_pause
        if not pp.is_active:
            return {'CANCELLED'}

        before_end = pp.before_end
        after_start = pp.after_start

        if before_end <= 0 or after_start <= before_end:
            _clear_pending_pause(scene)
            _write_sidecar(force=True)
            return {'CANCELLED'}

        _close_current_session(scene, end_timestamp=before_end)
        bpy.projectSessionStart = after_start
        if getattr(bpy, 'projectSessionLastActivity', 0) < after_start:
            bpy.projectSessionLastActivity = after_start

        _clear_pending_pause(scene)
        _write_sidecar(force=True)
        return {'FINISHED'}


class PROJECTTIMER_OT_dismiss_pause(bpy.types.Operator):
    bl_idname = "projecttimer.dismiss_pause"
    bl_label = "Dismiss Pause"
    bl_description = "Keep the session running and count the gap as work time"

    def execute(self, context):
        scene = context.scene
        pp = scene.project_timer_pending_pause
        if not pp.is_active:
            return {'CANCELLED'}

        gap = pp.after_start - pp.before_end
        if gap > 0:
            bpy.projectTime = max(0, getattr(bpy, 'projectTime', 0)) + gap

        _clear_pending_pause(scene)
        _write_sidecar(force=True)
        return {'FINISHED'}


class PROJECTTIMER_OT_export_sessions(bpy.types.Operator, ExportHelper):
    bl_idname = "projecttimer.export_sessions"
    bl_label = "Export Sessions as CSV"
    bl_description = "Export all tracked work sessions to a CSV file"

    filename_ext = ".csv"
    filter_glob: bpy.props.StringProperty(default="*.csv", options={'HIDDEN'})

    def execute(self, context):
        scene = context.scene
        if _close_current_session(scene):
            _start_new_session(int(time.time()))
        _write_sidecar(force=True)

        sessions = scene.project_timer_sessions
        try:
            with open(self.filepath, 'w', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                writer.writerow([
                    'Date', 'Start Time', 'End Time',
                    'Duration (seconds)', 'Duration (h:mm:ss)',
                ])
                exported = 0
                for s in sessions:
                    try:
                        start_dt = datetime.fromtimestamp(s.start_timestamp)
                        end_dt = datetime.fromtimestamp(s.end_timestamp)
                    except (ValueError, OSError, OverflowError):
                        continue
                    writer.writerow([
                        start_dt.strftime('%Y-%m-%d'),
                        start_dt.strftime('%H:%M:%S'),
                        end_dt.strftime('%H:%M:%S'),
                        s.duration,
                        format_time(s.duration),
                    ])
                    exported += 1
        except OSError as e:
            self.report({'ERROR'}, f"Export failed: {e}")
            return {'CANCELLED'}

        self.report({'INFO'}, f"Exported {exported} sessions")
        return {'FINISHED'}


class PROJECTTIMER_OT_clear_sessions(bpy.types.Operator):
    bl_idname = "projecttimer.clear_sessions"
    bl_label = "Clear Session History"
    bl_description = "Delete all tracked sessions (cannot be undone)"
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        context.scene.project_timer_sessions.clear()
        _write_sidecar(force=True)
        return {'FINISHED'}


class PROJECTTIMER_OT_toggle_sidebar(bpy.types.Operator):
    bl_idname = "projecttimer.toggle_sidebar"
    bl_label = "Toggle Timer Panel"

    def execute(self, context):
        prefs = _get_prefs()
        if prefs is not None:
            prefs.show_sidebar_panel = not prefs.show_sidebar_panel
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
        return {'FINISHED'}


# ============================================================
# Panel and headers
# ============================================================

class PROJECTTIMER_PT_sidebar(bpy.types.Panel):
    bl_label = "Project Timer"
    bl_idname = "PROJECTTIMER_PT_sidebar"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Timer"

    @classmethod
    def poll(cls, context):
        prefs = _get_prefs()
        return prefs is None or prefs.show_sidebar_panel

    def draw(self, context):
        layout = self.layout
        time_str = format_time(getattr(bpy, 'projectTime', 0))

        # Pending pause prompt (prominent, top of panel)
        pp = context.scene.project_timer_pending_pause
        if pp.is_active and pp.after_start > pp.before_end > 0:
            box = layout.box()
            duration = pp.after_start - pp.before_end
            from_str = format_clock(pp.before_end)
            to_str = format_clock(pp.after_start)

            row = box.row()
            row.label(text="Pause detected", icon='QUESTION')
            box.label(text=f"{from_str} - {to_str}  ({format_time(duration)})")

            row = box.row(align=True)
            row.operator("projecttimer.accept_pause", text="As pause", icon='CHECKMARK')
            row.operator("projecttimer.dismiss_pause", text="As work", icon='CANCEL')
            layout.separator()

        # Time display + manual adjustments
        layout.label(text=f"Current Time: {time_str}")
        layout.prop(context.scene, "project_timer_minutes", text="Minutes")
        layout.prop(context.scene, "project_timer_hours", text="Hours")
        layout.operator("projecttimer.add_time", text="Add Time", icon='ADD')
        layout.operator("projecttimer.subtract_time", text="Subtract Time", icon='REMOVE')

        layout.separator()

        # Sessions block
        sessions = context.scene.project_timer_sessions
        box = layout.box()
        box.label(text=f"Sessions: {len(sessions)}")
        row = box.row(align=True)
        row.operator("projecttimer.export_sessions", text="Export CSV", icon='EXPORT')
        row.operator("projecttimer.clear_sessions", text="Clear History", icon='TRASH')

        layout.separator()
        layout.operator("poject_timer.reset", text="Reset Timer", icon='X')


class ProjectTimerPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__

    show_sidebar_panel: bpy.props.BoolProperty(
        name="Show in Sidebar",
        default=True,
        description="Show the Project Timer panel in the sidebar"
    )

    use_sidecar: bpy.props.BoolProperty(
        name="Use Sidecar File",
        default=True,
        description=(
            "Write a .timer.json file next to the .blend file. "
            "Enables reliable pause detection across crashes and restarts. "
            "Disable to keep the directory clean (loses crash recovery)"
        )
    )

    pause_prompt_threshold: bpy.props.IntProperty(
        name="Pause Prompt After (seconds)",
        default=300,
        min=ACTIVITY_THRESHOLD,
        soft_max=3600,
        max=86400,
        description=(
            "Inactivity gap that triggers a pause prompt. "
            "Below this, short gaps are silently ignored"
        )
    )

    auto_accept_threshold: bpy.props.IntProperty(
        name="Auto-Accept Pause After (seconds)",
        default=7200,
        min=600,
        soft_max=86400,
        max=604800,
        description=(
            "Gaps longer than this are automatically treated as real pauses "
            "without prompting (overnight, weekends)"
        )
    )

    updater_check_interval: bpy.props.EnumProperty(
        name="Check for updates",
        items=_updater_mod.INTERVAL_PROP_ITEMS,
        default='NEVER',
    )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "show_sidebar_panel")
        layout.separator()
        layout.prop(self, "use_sidecar")
        layout.prop(self, "pause_prompt_threshold")
        layout.prop(self, "auto_accept_threshold")
        layout.separator()
        layout.operator("poject_timer.reset")

        _updater_mod.draw_section(layout, _UPDATER, self)
        draw_social_footer(layout)


def draw_counter(self, context):
    try:
        projectTimerUpdate(context.scene)
    except Exception as e:
        _log(f"update error: {e}")
    if isinstance(self, bpy.types.TOPBAR_HT_upper_bar) and context.region.alignment == 'RIGHT':
        self.layout.label(text=format_time(getattr(bpy, 'projectTime', 0)))


def draw_view3d_header(self, context):
    self.layout.operator("projecttimer.toggle_sidebar", text="", icon='TIME')


# ============================================================
# Core time tracking loop
# ============================================================

def projectTimerUpdate(scene):
    now = int(time.time())

    if not hasattr(bpy, 'projectTimestamp'):
        bpy.projectTime = max(0, getattr(scene, 'projectTime', 0))
        _initialize_session_state(scene)
        _write_sidecar(force=True)
        return

    delta = now - bpy.projectTimestamp
    if delta < 0:
        # System clock went backwards (NTP, manual change). Skip this tick.
        bpy.projectTimestamp = now
        return

    pause_prompt = _get_pause_prompt_threshold()
    auto_accept = _get_auto_accept_threshold()
    force_write = False

    if delta < ACTIVITY_THRESHOLD:
        # Active period: count time and extend the session
        bpy.projectTime = max(0, getattr(bpy, 'projectTime', 0)) + delta
        bpy.projectSessionLastActivity = now
    elif delta < pause_prompt:
        # Short gap: no count, no prompt, session continues
        pass
    elif delta < auto_accept:
        # Medium gap: trigger a pause prompt
        if scene.project_timer_pending_pause.is_active:
            _auto_dismiss_pending_pause(scene)
        _set_pending_pause(scene, bpy.projectSessionLastActivity, now)
        bpy.projectSessionLastActivity = now
        force_write = True
    else:
        # Long gap: auto-accept
        if scene.project_timer_pending_pause.is_active:
            _auto_dismiss_pending_pause(scene)
        _close_current_session(scene)
        _start_new_session(now)
        force_write = True

    bpy.projectTimestamp = now
    _write_sidecar(force=force_write)


@persistent
def projectTimerSavePre(scene):
    """Before save: sync in-memory state into scene properties."""
    try:
        projectTimerUpdate(scene)
        ctx_scene = _get_active_scene()
        if ctx_scene is not None:
            ctx_scene.projectTime = max(0, getattr(bpy, 'projectTime', 0))
    except Exception as e:
        _log(f"save_pre error: {e}")


@persistent
def projectTimerSavePost(scene):
    """After save: handle rename/save-as and write sidecar at final location."""
    global _previous_sidecar_path
    try:
        new_path = _get_sidecar_path()
        if _previous_sidecar_path and _previous_sidecar_path != new_path:
            _delete_sidecar(_previous_sidecar_path)
        _previous_sidecar_path = new_path
        _write_sidecar(force=True)
    except Exception as e:
        _log(f"save_post error: {e}")


@persistent
def projectTimerLoad(scene):
    """After loading a .blend: initialize state from sidecar if present."""
    global _previous_sidecar_path
    try:
        ctx_scene = _get_active_scene()
        if ctx_scene is None:
            return
        bpy.projectTime = max(0, getattr(ctx_scene, 'projectTime', 0))
        _initialize_session_state(ctx_scene)
        _previous_sidecar_path = _get_sidecar_path()
        _write_sidecar(force=True)
    except Exception as e:
        _log(f"load error: {e}")


# ============================================================
# Registration
# ============================================================

classes = (
    ProjectTimerSession,
    ProjectTimerPendingPause,
    ProjectTimerReset,
    ProjectTimerPreferences,
    PROJECTTIMER_PT_sidebar,
    PROJECTTIMER_OT_toggle_sidebar,
    PROJECTTIMER_OT_add_time,
    PROJECTTIMER_OT_subtract_time,
    PROJECTTIMER_OT_accept_pause,
    PROJECTTIMER_OT_dismiss_pause,
    PROJECTTIMER_OT_export_sessions,
    PROJECTTIMER_OT_clear_sessions,
    ADDON_OT_open_url,
    _OT_check_update,
    _OT_install_update,
)


def _register_handler(handler_list, handler):
    if handler not in handler_list:
        handler_list.append(handler)


def _unregister_handler(handler_list, handler):
    while handler in handler_list:
        handler_list.remove(handler)


def register():
    global icons, _previous_sidecar_path, _last_sidecar_write, _sidecar_write_warned
    _last_sidecar_write = 0
    _sidecar_write_warned = False
    icons = previews.new()

    _register_handler(bpy.app.handlers.load_post, projectTimerLoad)
    _register_handler(bpy.app.handlers.save_pre, projectTimerSavePre)
    _register_handler(bpy.app.handlers.save_post, projectTimerSavePost)

    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.projectTime = bpy.props.IntProperty(name="Project Time", default=0)
    bpy.types.Scene.project_timer_minutes = bpy.props.IntProperty(name="Minutes", default=0, min=0)
    bpy.types.Scene.project_timer_hours = bpy.props.IntProperty(name="Hours", default=0, min=0)
    bpy.types.Scene.project_timer_sessions = bpy.props.CollectionProperty(type=ProjectTimerSession)
    bpy.types.Scene.project_timer_pending_pause = bpy.props.PointerProperty(type=ProjectTimerPendingPause)

    bpy.types.TOPBAR_HT_upper_bar.append(draw_counter)
    bpy.types.VIEW3D_MT_editor_menus.append(draw_view3d_header)

    try:
        _previous_sidecar_path = _get_sidecar_path()
    except Exception:
        _previous_sidecar_path = None

    _updater_mod.schedule_startup_check(
        _UPDATER,
        lambda: bpy.context.preferences.addons[__name__].preferences,
    )


def unregister():
    global icons
    try:
        previews.remove(icons)
    except Exception:
        pass

    _unregister_handler(bpy.app.handlers.load_post, projectTimerLoad)
    _unregister_handler(bpy.app.handlers.save_pre, projectTimerSavePre)
    _unregister_handler(bpy.app.handlers.save_post, projectTimerSavePost)

    try:
        bpy.types.TOPBAR_HT_upper_bar.remove(draw_counter)
    except (ValueError, AttributeError):
        pass
    try:
        bpy.types.VIEW3D_MT_editor_menus.remove(draw_view3d_header)
    except (ValueError, AttributeError):
        pass

    for prop in ('projectTime', 'project_timer_minutes', 'project_timer_hours',
                 'project_timer_sessions', 'project_timer_pending_pause'):
        if hasattr(bpy.types.Scene, prop):
            try:
                delattr(bpy.types.Scene, prop)
            except AttributeError:
                pass

    for cls in reversed(classes):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass


if __name__ == "__main__":
    register()
