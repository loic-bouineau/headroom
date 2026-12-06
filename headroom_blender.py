bl_info = {
    "name": "Headroom Bridge",
    "author": "Loïc Bouineau",
    "version": (1, 2, 0),
    "blender": (4, 0, 0),
    "location": "Background Render Handler",
    "description": "Sends render progress to the Headroom dashboard (status file, BLENDER_STATUS_FILE)",
    "category": "Render",
}

import json
import os
import time
import bpy
from bpy.app.handlers import persistent

# Same setting as Headroom's .env: change both together if you move it.
# Default in the home folder, not /tmp: some Blender builds run sandboxed with a private /tmp (Blender 5.2 on Rocky Linux).
STATUS_FILE = os.path.expanduser(os.environ.get("BLENDER_STATUS_FILE", "").strip()) or os.path.join(
    os.path.expanduser("~"), ".cache", "headroom", "blender.json")
_render_state = {"started_at": None, "frames_done": 0, "last_output": ""}


def _write_status(payload: dict):
    tmp = STATUS_FILE + ".tmp"
    try:
        os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, STATUS_FILE)
    except Exception:
        pass


def _scene_meta(scene):
    blend_name = os.path.basename(bpy.data.filepath) if bpy.data.filepath else "Unsaved.blend"
    f_start = int(getattr(scene, "frame_start", 1))
    f_end = int(getattr(scene, "frame_end", 1))
    f_cur = int(getattr(scene, "frame_current", f_start))
    total = max(1, (f_end - f_start) + 1)
    return blend_name, f_start, f_end, f_cur, total


@persistent
def _on_render_init(scene, depsgraph=None):
    _render_state["started_at"] = time.time()
    _render_state["frames_done"] = 0
    _render_state["last_output"] = ""
    blend, f_start, f_end, f_cur, total = _scene_meta(scene)
    _write_status(
        {
            "pid": os.getpid(),
            "state": "rendering",
            "blend": blend,
            "frame_start": f_start,
            "frame_end": f_end,
            "frame_current": f_cur,
            "frames_done": 0,
            "total_frames": total,
            "eta_seconds": None,
            "last_output": "",
            "updated_at": time.time(),
        }
    )


@persistent
def _on_render_write(scene, depsgraph=None):
    _render_state["frames_done"] += 1
    blend, f_start, f_end, f_cur, total = _scene_meta(scene)
    done = _render_state["frames_done"]
    now = time.time()
    started = _render_state["started_at"] or now
    elapsed = max(0.1, now - started)
    avg = elapsed / max(1, done)
    remaining_frames = max(0, (f_end - f_cur))
    eta = avg * remaining_frames if total > 1 else None

    out_path = ""
    try:
        out_path = bpy.path.abspath(scene.render.frame_path(frame=f_cur))
    except Exception:
        pass
    _render_state["last_output"] = out_path

    _write_status(
        {
            "pid": os.getpid(),
            "state": "rendering",
            "blend": blend,
            "frame_start": f_start,
            "frame_end": f_end,
            "frame_current": f_cur,
            "frames_done": done,
            "total_frames": total,
            "eta_seconds": eta,
            "elapsed_sec": elapsed,
            "last_output": out_path,
            "updated_at": now,
        }
    )


@persistent
def _on_render_complete(scene, depsgraph=None):
    blend, f_start, f_end, f_cur, total = _scene_meta(scene)
    now = time.time()
    started = _render_state["started_at"] or now
    _write_status(
        {
            "pid": os.getpid(),
            "state": "complete",
            "blend": blend,
            "frame_start": f_start,
            "frame_end": f_end,
            "frame_current": f_cur,
            "frames_done": max(1, _render_state["frames_done"]),
            "total_frames": total,
            "eta_seconds": 0,
            "elapsed_sec": now - started,
            "last_output": _render_state["last_output"],
            "completed_at": now,
            "updated_at": now,
        }
    )


@persistent
def _on_render_cancel(scene, depsgraph=None):
    blend, f_start, f_end, f_cur, total = _scene_meta(scene)
    _write_status(
        {
            "pid": os.getpid(),
            "state": "canceled",
            "blend": blend,
            "frame_start": f_start,
            "frame_end": f_end,
            "frame_current": f_cur,
            "frames_done": _render_state["frames_done"],
            "total_frames": total,
            "updated_at": time.time(),
        }
    )


def register():
    bpy.app.handlers.render_init.append(_on_render_init)
    bpy.app.handlers.render_write.append(_on_render_write)
    bpy.app.handlers.render_complete.append(_on_render_complete)
    bpy.app.handlers.render_cancel.append(_on_render_cancel)


def unregister():
    for h, fn in (
        (bpy.app.handlers.render_init, _on_render_init),
        (bpy.app.handlers.render_write, _on_render_write),
        (bpy.app.handlers.render_complete, _on_render_complete),
        (bpy.app.handlers.render_cancel, _on_render_cancel),
    ):
        if fn in h:
            h.remove(fn)


if __name__ == "__main__":
    register()
