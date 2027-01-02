"""Display fixed-step worker samples on the timeline without committing a bake."""

import atexit
import json
import math
from contextlib import suppress

import bpy
import numpy as np
from bpy.app.handlers import persistent

from mmd_tools.core.model import Model
from mmd_tools.core.bake_sources import PREVIEW as TAG
from . import physics932

STRIDE = 16
SOURCE = "mmd932_preview_source"
POSE = "mmd932_preview_pose"
_session = None
_message = ""


def active():
    return _session is not None


def owns(arm):
    return _session is not None and _session.arm == arm


def label():
    return _session.status if _session else _message


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


class TimelineSession:
    def __init__(self, context, root, start, end):
        self.arm = physics932.check_target(root)
        physics932.check_layers(root, self.arm)
        if physics932._active_legacy(root, self.arm):
            raise ValueError("请先解除此角色的旧物理装配")
        if physics932.legacy_conflict(self.arm):
            raise ValueError("请先恢复原动作或静音 NLA 中的物理烘焙动作")
        if not any(Model(root).rigidBodies()):
            raise ValueError("此角色缺少刚体，请先从原 PMX 补载物理")
        from mmd_tools._vendor.mmd932.ffi import library_path

        if not library_path().is_file():
            raise ValueError("缺少 Windows x64 MMD 求解器")
        self.scene = context.scene
        self.root = root
        self.start = start
        self.end = end
        self.ready = start - 1
        self.loaded = None
        self.complete = False
        self.display = None
        self.showing = False
        self.pose = {}
        self.channels = []
        self.had_animation_data = self.arm.animation_data is not None
        self.source = self.arm.animation_data.action if self.had_animation_data else None
        self.status = "正在准备角色物理预览"
        self.job = physics932.BakeJob(context, root, start, end, preview_stride=STRIDE)

    def path(self, first):
        return self.job.folder / ("frames-%d.npz" % (first - self.start))

    def advance(self):
        code = self.job.process.poll()
        if code:
            error = self.job.folder / "error.txt"
            reason = error.read_text("utf8").strip().splitlines()[-1] if error.exists() else str(code)
            raise ValueError("预览计算失败：" + reason)
        first = self.start if self.ready < self.start else self.ready
        while self.ready < self.end and self.path(first).is_file():
            self.ready = min(first + STRIDE, self.end)
            first = self.ready
        if code == 0 and not self.complete:
            if self.ready != self.end:
                raise ValueError("预览计算已退出，输出片段不完整")
            (self.job.folder / "snapshot.blend").unlink(missing_ok=True)
            self.complete = True
        if self.ready == self.end:
            self.status = "预览就绪"
        elif self.ready < self.start:
            self.status = "正在计算首段"
            try:
                prior = int((self.job.folder / "history").read_text("ascii"))
                self.status = "正在推演片段前的动作 · 第 %d 帧" % prior
            except (OSError, ValueError):
                pass
        else:
            self.status = "已算到第 %d 帧" % self.ready
        self.status += "（%d 至 %d 帧）" % (self.start, self.end)
        time = self.scene.frame_current + self.scene.frame_subframe
        if not self.start <= time <= self.ready:
            self.status += " · 当前显示源动作"

    def prepare_display(self, data):
        self.display = self.source.copy() if self.source else bpy.data.actions.new("角色物理预览")
        action = self.display
        action.name = self.root.name + " · 临时物理预览"
        action.use_fake_user = False
        action[TAG] = True
        action["mmd932_preview_created_animdata"] = not self.had_animation_data
        if self.source:
            action[SOURCE] = self.source
        existing = {(f.data_path, f.array_index): f for f in action.fcurves}
        pinned = set(data["pinned_locations"]) if "pinned_locations" in data else set()
        for index, (name, mode, body_mode) in enumerate(
            zip(data["names"], data["modes"], data["body_modes"])
        ):
            bone = self.arm.pose.bones.get(str(name))
            if not bone or bone.rotation_mode != mode:
                raise ValueError("骨架已经更改，请重新预览")
            rotation = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}
            fields = [(rotation.get(str(mode), "rotation_euler"), 3)]
            if (body_mode == 1 or name in pinned) and not bone.bone.use_connect:
                fields.append(("location", 0))
            for prop, offset in fields:
                components = tuple(getattr(bone, prop))
                self.pose.setdefault(bone.name, {})[prop] = components
                path = bone.path_from_id(prop)
                for axis in range(len(components)):
                    fc = existing.pop((path, axis), None)
                    if fc:
                        if fc.modifiers or fc.sampled_points or fc.mute or (fc.group and fc.group.mute):
                            raise ValueError("物理曲线含修改器、采样或静音：" + bone.name)
                        action.fcurves.remove(fc)
                    fc = action.fcurves.new(path, index=axis, action_group=bone.name)
                    if fc.group and fc.group.mute:
                        raise ValueError("物理曲线组已静音：" + bone.name)
                    self.channels.append((fc, index, offset + axis))
        action[POSE] = json.dumps(self.pose)

    def load_block(self, first):
        with np.load(self.path(first), allow_pickle=False) as data:
            if self.display is None:
                self.prepare_display(data)
            values = data["values"]
        count = len(values)
        coords = np.empty((count, 2), dtype=np.float32)
        coords[:, 0] = np.arange(first, first + count)
        linear = bpy.types.Keyframe.bl_rna.properties["interpolation"].enum_items["LINEAR"].value
        interpolation = np.full(count, linear, dtype=np.int32)
        for fc, bone, component in self.channels:
            keys = fc.keyframe_points
            changed_count = len(keys) != count
            while len(keys) > count:
                keys.remove(keys[-1], fast=True)
            if len(keys) < count:
                keys.add(count - len(keys))
            coords[:, 1] = values[:, bone, component]
            keys.foreach_set("co", coords.ravel())
            if changed_count:
                keys.foreach_set("interpolation", interpolation)
            fc.update()
        self.display.update_tag()
        self.loaded = first

    def show_frame(self):
        if self.arm.name not in self.scene.objects or self.root.mmd_root.is_built:
            raise ValueError("角色或旧物理状态已更改")
        ad = self.arm.animation_data
        action = ad.action if ad else None
        if action != (self.display if self.showing else self.source):
            raise ValueError("当前动作已更换")
        time = self.scene.frame_current + self.scene.frame_subframe
        if self.start <= time <= self.ready:
            first = self.start + STRIDE * max(0, math.floor((time - self.start) / STRIDE))
            # An exact end frame also belongs to the preceding block.
            if (
                first == time
                and first > self.start
                and (first == self.ready or self.loaded == first - STRIDE)
            ):
                first -= STRIDE
            if first != self.loaded:
                self.load_block(first)
                changed = True
            else:
                changed = False
            if not self.showing:
                self.arm.animation_data_create().action = self.display
                self.showing = True
                changed = True
            return changed
        if self.showing:
            physics932.restore_action_pose(self.arm, self.source, self.pose)
            self.showing = False
            return True
        return False

    def close(self):
        try:
            with suppress(ReferenceError):
                ad = self.arm.animation_data
                if self.showing:
                    # Keep an action the user explicitly selected during preview.
                    target = ad.action if ad else None
                    if target == self.display:
                        target = self.source
                    physics932.restore_action_pose(self.arm, target, self.pose)
                if not self.had_animation_data and ad and not (ad.action or ad.drivers or ad.nla_tracks):
                    self.arm.animation_data_clear()
        finally:
            try:
                with suppress(ReferenceError):
                    if self.display and not self.display.users:
                        bpy.data.actions.remove(self.display)
            finally:
                self.job.close()


@persistent
def stop(*_):
    global _session
    current, _session = _session, None
    if current:
        current.close()


def _fail(exc):
    global _message
    _message = "预览已结束：" + str(exc)
    stop()
    _redraw()


@persistent
def before_frame(scene, *_):
    if _session and scene == _session.scene:
        try:
            _session.show_frame()
        except Exception as exc:
            _fail(exc)


def poll():
    if _session is None:
        return None
    try:
        if bpy.context.scene != _session.scene:
            stop()
            return None
        old_status = _session.status
        _session.advance()
        if _session.show_frame():
            bpy.context.view_layer.update()
        if _session.status != old_status:
            _redraw()
    except Exception as exc:
        _fail(exc)
        return None
    return 0.15


@persistent
def recover(*_):
    # Autosaves and undo states can bypass the normal save path.
    previews = {a for a in bpy.data.actions if a.get(TAG)}
    if not previews:
        return
    for obj in bpy.data.objects:
        ad = obj.animation_data
        if obj.type == "ARMATURE" and ad and ad.action in previews and not obj.library:
            action = ad.action
            physics932.restore_action_pose(obj, action.get(SOURCE), json.loads(action.get(POSE, "{}")))
            if action.get("mmd932_preview_created_animdata") and not (
                ad.action or ad.drivers or ad.nla_tracks
            ):
                obj.animation_data_clear()
    for action in previews:
        if not action.library and not action.users:
            bpy.data.actions.remove(action)


class PreviewMMD932(bpy.types.Operator):
    bl_idname = "mmd_tools.preview_physics932"
    bl_label = "预览动作片段"
    bl_description = "使用 MMD-Station 在本机逐帧计算角色物理，已完成的片段可播放和回看"
    start: bpy.props.IntProperty(name="起始帧", default=1)
    end: bpy.props.IntProperty(name="结束帧", default=120)

    def invoke(self, context, event):
        scene = context.scene
        if scene.use_preview_range:
            self.start, self.end = scene.frame_preview_start, scene.frame_preview_end
        else:
            self.start = scene.frame_current
            self.end = max(self.start, min(scene.frame_end, self.start + 119))
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        global _session, _message
        if _session or physics932._job:
            self.report({"WARNING"}, "已有物理任务正在运行")
            return {"CANCELLED"}
        try:
            if self.end < self.start:
                raise ValueError("结束帧早于起始帧")
            _session = TimelineSession(context, Model.findRoot(context.object), self.start, self.end)
            _message = ""
            if not bpy.app.timers.is_registered(poll):
                bpy.app.timers.register(poll)
        except Exception as exc:
            stop()
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return {"FINISHED"}


class StopMMD932Preview(bpy.types.Operator):
    bl_idname = "mmd_tools.stop_preview_physics932"
    bl_label = "结束物理预览"
    bl_description = '结束当前角色的物理预览，恢复预览前的动作与姿态。'

    def execute(self, context):
        stop()
        context.view_layer.update()
        _redraw()
        return {"FINISHED"}


def _handlers():
    h = bpy.app.handlers
    return (
        (h.frame_change_pre, before_frame),
        (h.save_pre, stop),
        (h.load_pre, stop),
        (h.undo_pre, stop),
        (h.redo_pre, stop),
        (h.render_init, stop),
        (h.load_post, recover),
        (h.undo_post, recover),
        (h.redo_post, recover),
    )


def register():
    for handlers, callback in _handlers():
        handlers.append(callback)
    atexit.register(_shutdown_worker)


def _shutdown_worker():
    if _session:
        _session.job.close()


def unregister():
    stop()
    atexit.unregister(_shutdown_worker)
    if bpy.app.timers.is_registered(poll):
        bpy.app.timers.unregister(poll)
    for handlers, callback in _handlers():
        handlers.remove(callback)
