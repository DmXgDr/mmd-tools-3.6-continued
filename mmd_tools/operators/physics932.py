import atexit
import json
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path

import bpy
from .. import diagnostics as diag
import numpy as np
from bpy_extras.io_utils import ImportHelper

from mmd_tools.core.model import Model
from mmd_tools.core.pmx.importer import PMXImporter
from mmd_tools.core.vmd.bridge_timing import output_sample_rate
from mmd_tools.auto_scene_setup import is_60_fps

_job = None
TAG = "mmd932_bake"
POSE_BACKUP = "mmd932_original_pose"


def _read_pose(root):
    return json.loads(root.get(POSE_BACKUP, "{}"))


def _refresh_pose(root, arm):
    pose = _read_pose(root)
    for name, fields in pose.items():
        bone = arm.pose.bones.get(name)
        if bone:
            for prop in fields:
                fields[prop] = list(getattr(bone, prop))
    root[POSE_BACKUP] = json.dumps(pose)


def restore_source(root, arm):
    restore_action_pose(arm, root.mmd_root.physics932_original, _read_pose(root))
    bpy.context.view_layer.update()


def restore_action_pose(arm, source, pose):
    animated = {(fc.data_path, fc.array_index) for fc in source.fcurves} if source else set()
    if arm.animation_data:
        arm.animation_data.action = source
    for name, fields in pose.items():
        bone = arm.pose.bones.get(name)
        if bone:
            for prop, values in fields.items():
                path = bone.path_from_id(prop)
                channel = getattr(bone, prop)
                for axis, value in enumerate(values):
                    if (path, axis) not in animated:
                        channel[axis] = value


def baking_for(root):
    return _job is not None and _job.root == root


def check_target(root):
    if not root or root.library or root.override_library:
        raise ValueError("请选择可在本工程编辑的 MMD 角色")
    from . import bridge_bake
    if bridge_bake.busy_for(root):
        raise ValueError("请等此角色的 MMDBridge 烘焙和回导结束")
    arm = Model(root).armature()
    if not arm or arm.library or arm.override_library:
        raise ValueError("角色没有可编辑骨架")
    ad = arm.animation_data
    if ad and ad.use_tweak_mode:
        raise ValueError("请先退出 NLA 片段编辑模式")
    return arm


def check_layers(root, arm):
    ad = arm.animation_data
    if not ad:
        return
    if ad.use_nla and (ad.action_blend_type != "REPLACE" or ad.action_influence != 1):
        raise ValueError("请将骨架当前动作设为替换、影响力 1，再烘焙")
    if ad.action and ad.action.get(TAG) and ad.action != root.mmd_root.physics932_result:
        raise ValueError("当前动作已经包含物理烘焙，请先切回此角色的源动作")
    fields = set()
    for rigid in Model(root).rigidBodies():
        config = rigid.mmd_rigid
        bone = arm.pose.bones.get(config.bone)
        if not bone or config.type == "0":
            continue
        rotation = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}
        fields.add(bone.path_from_id(rotation.get(bone.rotation_mode, "rotation_euler")))
        if not bone.bone.use_connect:
            fields.add(bone.path_from_id("location"))
    if any(not f.mute and f.data_path in fields for f in ad.drivers):
        raise ValueError("目标物理骨骼含变换驱动器，动作无法覆盖该通道")

    def overlaps(strips):
        return any(
            (s.action and any(not f.mute and f.data_path in fields for f in s.action.fcurves))
            or (s.type == "META" and overlaps(s.strips))
            for s in strips
            if not s.mute
        )

    if ad.use_nla and any(not t.mute and overlaps(t.strips) for t in ad.nla_tracks):
        raise ValueError("NLA 片段也驱动此角色的物理骨骼，请先静音对应片段")


def legacy_conflict(arm):
    from . import timeline_physics

    if timeline_physics.owns(arm):
        return True
    ad = arm and arm.animation_data
    if not ad:
        return False
    if ad.action and ad.action.get(TAG):
        return True

    def contains(strips):
        return any(
            (s.action and s.action.get(TAG)) or (s.type == "META" and contains(s.strips))
            for s in strips
            if not s.mute
        )

    return ad.use_nla and any(not t.mute and contains(t.strips) for t in ad.nla_tracks)


def legacy_conflict_message(arm):
    from . import timeline_physics

    if timeline_physics.owns(arm):
        return "请先结束此角色的时间线物理预览"
    return "请先恢复原动作或停用 NLA 中的 MMD 9.32 烘焙动作"


def _active_legacy(root, arm):
    return root.mmd_root.is_built or any(
        c.name == "mmd_tools_rigid_track" and not c.mute for b in arm.pose.bones for c in b.constraints
    )


class SupplementPhysics(bpy.types.Operator, ImportHelper):
    bl_idname = "mmd_tools.supplement_physics"
    bl_label = "从原 PMX 补载刚体和关节"
    bl_description = '从角色原来的 PMX 补载刚体和关节，供物理预览和烘焙使用。'
    bl_options = {"UNDO"}
    filename_ext = ".pmx"
    filter_glob: bpy.props.StringProperty(default="*.pmx", options={"HIDDEN"})
    root_name: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        root = Model.findRoot(context.object)
        if not root:
            return {"CANCELLED"}
        self.root_name = root.name
        if directory := root.get("import_folder"):
            self.filepath = str(Path(directory)) + "/"
        return ImportHelper.invoke(self, context, event)

    def execute(self, context):
        root = context.scene.objects.get(self.root_name) if self.root_name else Model.findRoot(context.object)
        active = context.view_layer.objects.active
        selected = tuple(context.selected_objects)
        try:
            check_target(root)
            counts = PMXImporter().supplement_physics(root, self.filepath)
            diag.clear('physics')
        except Exception as exc:
            diag.record('补载 PMX 物理',exc,group='physics')
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        finally:
            for obj in context.selected_objects:
                obj.select_set(False)
            for obj in selected:
                obj.select_set(True)
            context.view_layer.objects.active = active
        self.report({"INFO"}, "已补载 %d 个刚体和 %d 个关节" % counts)
        return {"FINISHED"}


def _apply_samples(root, arm, source, path, start, end, activate):
    opts = root.mmd_root
    previous_original = opts.physics932_original
    previous_result = opts.physics932_result
    previous_action = arm.animation_data.action if arm.animation_data else None
    previous_backup = root.get(POSE_BACKUP)
    rebaking = previous_result is not None and previous_action == previous_result
    saved_pose = _read_pose(root) if rebaking else {}
    pose = {}
    output = source.copy() if source else bpy.data.actions.new("MMD 物理")
    try:
        output.name = (source.name if source else root.name) + " · MMD 9.32"
        output[TAG] = True
        with np.load(path, allow_pickle=False) as data:
            frames = data["frames"] if "frames" in data else np.arange(start, end + 1, dtype=np.float32)
            start, end = float(frames[0]), float(frames[-1])
            values = data["values"]
            pinned = set(data["pinned_locations"]) if "pinned_locations" in data else set()
            for n, (name, mode, body_mode) in enumerate(
                zip(data["names"], data["modes"], data["body_modes"])
            ):
                bone = arm.pose.bones.get(str(name))
                if not bone or bone.rotation_mode != mode:
                    raise ValueError("烘焙期间骨架或旋转模式发生变化")
                rotation = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}.get(
                    str(mode), "rotation_euler"
                )
                fields = [(rotation, 3, len(getattr(bone, rotation)))]
                if (body_mode == 1 or name in pinned) and not bone.bone.use_connect:
                    fields.append(("location", 0, 3))
                for prop, offset, count in fields:
                    basis = saved_pose.get(bone.name, {}).get(prop, list(getattr(bone, prop)))
                    pose.setdefault(bone.name, {})[prop] = basis
                    data_path = bone.path_from_id(prop)
                    for axis in range(count):
                        fc = output.fcurves.find(data_path, index=axis)
                        if fc and (fc.modifiers or fc.sampled_points):
                            raise ValueError("目标物理通道含修改器或采样曲线：" + bone.name)
                        if fc and (fc.mute or (fc.group and fc.group.mute)):
                            raise ValueError("目标物理曲线或曲线组已静音：" + bone.name)
                        if fc and all(start <= k.co.x <= end for k in fc.keyframe_points):
                            output.fcurves.remove(fc)
                            fc = None
                        if fc is None:
                            fc = output.fcurves.new(data_path, index=axis, action_group=bone.name)
                            if fc.group and fc.group.mute:
                                raise ValueError("目标物理曲线组已静音：" + bone.name)
                        pts = fc.keyframe_points
                        for k in range(len(pts) - 1, -1, -1):
                            if start <= pts[k].co.x <= end:
                                pts.remove(pts[k], fast=True)
                        at = len(pts)
                        pts.add(len(frames))
                        coords = np.empty((len(pts), 2), dtype=np.float32)
                        pts.foreach_get("co", coords.ravel())
                        coords[at:, 0] = frames
                        coords[at:, 1] = values[:, n, offset + axis]
                        pts.foreach_set("co", coords.ravel())
                        for k in range(at, len(pts)):
                            pts[k].interpolation = "LINEAR"
                        fc.update()
        root[POSE_BACKUP] = json.dumps(pose)
        opts.physics932_original = source
        opts.physics932_result = output
        if activate:
            arm.animation_data_create().action = output
    except Exception:
        if arm.animation_data and arm.animation_data.action == output:
            arm.animation_data.action = previous_action
        opts.physics932_original = previous_original
        opts.physics932_result = previous_result
        if previous_backup is not None:
            root[POSE_BACKUP] = previous_backup
        elif POSE_BACKUP in root:
            del root[POSE_BACKUP]
        bpy.data.actions.remove(output)
        raise


class BakeJob:
    def __init__(self, context, root, start, end, preview_stride=0, reference=None):
        self.arm = check_target(root)
        self.temp = tempfile.TemporaryDirectory(prefix="mmd932-", dir=bpy.app.tempdir or None)
        self.folder = Path(self.temp.name)
        self.process = self.timer = self.log = None
        self.workspace = None
        self.wm = context.window_manager
        self.root = root
        self.selected_action = self.arm.animation_data.action if self.arm.animation_data else None
        self.source = self.selected_action
        if self.selected_action and self.selected_action == root.mmd_root.physics932_result:
            self.source = root.mmd_root.physics932_original
        self.start, self.end = start, end
        try:
            request = dict(
                scene=context.scene.name,
                layer=context.view_layer.name,
                root=root.name,
                start=start,
                end=end,
                preview_stride=preview_stride,
                reference=reference,
            )
            (self.folder / "request.json").write_text(json.dumps(request), "utf8")
            bpy.data.libraries.write(
                str(self.folder / "snapshot.blend"), {context.scene}, path_remap="ABSOLUTE"
            )
            self.log = (self.folder / "worker.log").open("wb")
            worker = Path(__file__).resolve().parents[1] / "_vendor/mmd932/worker.py"
            self.process = subprocess.Popen(
                [
                    bpy.app.binary_path,
                    "-b",
                    "--factory-startup",
                    "--disable-autoexec",
                    "--python-exit-code",
                    "8",
                    "--python",
                    str(worker),
                    "--",
                    str(self.folder),
                ],
                stdin=subprocess.DEVNULL,
                stdout=self.log,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            self.close()
            raise

    def finish(self):
        if self.process.returncode:
            error = self.folder / "error.txt"
            reason = (
                error.read_text("utf8").strip().splitlines()[-1]
                if error.exists()
                else "退出码 " + str(self.process.returncode)
            )
            raise ValueError("物理烘焙失败：" + reason)
        arm = check_target(self.root)
        if (
            arm != self.arm
            or (arm.animation_data.action if arm.animation_data else None) != self.selected_action
        ):
            raise ValueError("角色或源动作已更换，请重新烘焙")
        check_layers(self.root, arm)
        active = not _active_legacy(self.root, arm)
        _apply_samples(self.root, arm, self.source, self.folder / "curves.npz", self.start, self.end, active)
        message = "已应用新的物理动作" if active else "已生成新动作。此角色正使用旧物理，解除旧装配后可切换"
        detail = self.folder / "matched.txt"
        return message + "。" + detail.read_text("utf8") if detail.is_file() else message

    def close(self):
        if self.timer:
            with suppress(ReferenceError, RuntimeError):
                self.wm.event_timer_remove(self.timer)
            self.timer = None
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        if self.log:
            self.log.close()
        if self.workspace:
            with suppress(ReferenceError, RuntimeError):
                self.workspace.status_text_set(None)
            with suppress(ReferenceError, RuntimeError):
                self.wm.progress_end()
        self.temp.cleanup()


@bpy.app.handlers.persistent
def stop_job(*_):
    global _job
    job, _job = _job, None
    if job:
        job.close()


def register():
    bpy.types.WindowManager.mmd_tools_show_station_physics = bpy.props.BoolProperty(
        name="MMD-Station仿mmd本体物理（实验性）",
        description="展开或收起本地物理工具，可预览头发和裙摆、烘焙新动作或恢复原动作",
        default=False, options={'SKIP_SAVE'})
    bpy.app.handlers.load_pre.append(stop_job)
    atexit.register(stop_job)


def unregister():
    del bpy.types.WindowManager.mmd_tools_show_station_physics
    stop_job()
    bpy.app.handlers.load_pre.remove(stop_job)
    atexit.unregister(stop_job)


class BakeMMD932(bpy.types.Operator):
    bl_idname = "mmd_tools.bake_physics932"
    bl_label = "烘焙角色物理"
    bl_description = "使用MMD-Station 求解器在本机计算物理，或读取已有桥烘焙 VMD 的动态骨骼。Esc 可取消"
    bl_options = {"UNDO", "BLOCKING"}
    start: bpy.props.IntProperty(name="起始帧", description="从这个工程帧开始写入烘焙动作", default=1)
    end: bpy.props.IntProperty(name="结束帧", description="烘焙动作写到这个工程帧，包含这一帧", default=250)
    result_source: bpy.props.EnumProperty(name="物理来源", description="选择用 MMD-Station 在本机演算，或使用已有桥烘焙文件里的物理", items=[
        ('LOCAL', 'MMD-Station仿mmd本体物理（实验性）', '根据当前角色的动作、刚体和关节计算'),
        ('BRIDGE', '已有的 MMD 桥烘焙 VMD', '沿用文件里已录下的物理，只替换匹配到的动态骨骼曲线'),
    ])
    reference_file: bpy.props.StringProperty(name="烘焙 VMD", description="选择已经用 MMD 桥录下动态骨骼的 VMD 文件", subtype='FILE_PATH', options={'SKIP_SAVE'})
    reference_rate: bpy.props.EnumProperty(name="文件采样率", description="选择这个桥烘焙文件录制时使用的帧率，用于对齐工程时间轴", items=[('30','30 fps',''),('60','60 fps','')], default='30')
    reference_origin: bpy.props.IntProperty(name="VMD 第 0 帧对应工程帧", description="指定文件开头在 Blender 时间轴上的位置", default=1)

    def invoke(self, context, event):
        self.start, self.end = context.scene.frame_start, context.scene.frame_end
        root = Model.findRoot(context.object)
        if root:
            self.reference_origin = int(root.get('_bridge_origin', 1))
            self.reference_file = root.get('_bridge_last_file', '')
            # Read the sample rate of the selected recording, even if the
            # user has since changed the sampling preference for the next bake.
            recorded_rate = None
            if self.reference_file:
                with suppress(ValueError, TypeError, AttributeError):
                    recorded_rate = json.loads(root.get('_bridge_last_options', '{}')).get('bridge_result_rate')
            if recorded_rate not in (30, 60):
                recorded_rate = output_sample_rate(root.mmd_root.bridge_rate, is_60_fps(context.scene))
            self.reference_rate = str(recorded_rate)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'result_source')
        if self.result_source == 'BRIDGE':
            layout.prop(self, 'reference_file')
            layout.prop(self, 'reference_rate')
            layout.prop(self, 'reference_origin')
        layout.prop(self, 'start')
        layout.prop(self, 'end')

    def execute(self, context):
        global _job
        from . import timeline_physics

        if timeline_physics.active():
            self.report({"WARNING"}, "请先结束时间线物理预览，再开始烘焙")
            return {"CANCELLED"}
        if _job:
            self.report({"WARNING"}, "已有角色正在烘焙")
            return {"CANCELLED"}
        try:
            root = Model.findRoot(context.object)
            arm = check_target(root)
            check_layers(root, arm)
            if self.end < self.start:
                raise ValueError("结束帧早于起始帧")
            if not any(Model(root).rigidBodies()):
                raise ValueError("角色没有物理数据，请先从原 PMX 补载")
            from mmd_tools._vendor.mmd932.ffi import library_path

            reference = None
            if self.result_source == 'BRIDGE':
                path = Path(bpy.path.abspath(self.reference_file))
                if not path.is_file() or path.suffix.lower() != '.vmd':
                    raise ValueError("请选择这个角色已由 MMD 桥烘焙的 VMD")
                reference = dict(path=str(path), rate=int(self.reference_rate), origin=self.reference_origin)
            elif not library_path().is_file():
                raise ValueError("缺少 Windows x64 MMD 求解器")
            _job = BakeJob(context, root, self.start, self.end, reference=reference)
            if bpy.app.background:
                _job.process.wait()
                return self.complete()
            _job.timer = context.window_manager.event_timer_add(0.3, window=context.window)
            _job.workspace = context.workspace
            _job.wm.progress_begin(self.start, max(self.end, self.start + 1))
            context.workspace.status_text_set("MMD 9.32 正在准备烘焙副本 · Esc 取消")
            context.window_manager.modal_handler_add(self)
            return {"RUNNING_MODAL"}
        except Exception as exc:
            diag.record('启动 MMD-Station 物理',exc,job={'folder':getattr(_job,'folder',None)},group='physics')
            stop_job()
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

    def complete(self):
        try:
            self.report({"INFO"}, _job.finish())
            diag.clear('physics')
        except Exception as exc:
            diag.record('计算或回导 MMD-Station 物理',exc,
                        job={'folder':_job.folder,'process':_job.process},group='physics')
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        finally:
            stop_job()
        return {"FINISHED"}

    def modal(self, context, event):
        if not _job:
            return {"CANCELLED"}
        if event.type == "ESC":
            self.cancel(context)
            return {"CANCELLED"}
        if event.type == "TIMER":
            if _job.process.poll() is not None:
                return self.complete()
            try:
                frame = int((_job.folder / "progress").read_text("ascii"))
            except (OSError, ValueError):
                try:
                    prior = int((_job.folder / "history").read_text("ascii"))
                    _job.workspace.status_text_set("MMD 9.32 正在推演片段前的动作 · 第 %d 帧 · Esc 取消" % prior)
                except (OSError, ValueError):
                    pass
                return {"RUNNING_MODAL"}
            _job.wm.progress_update(frame)
            _job.workspace.status_text_set("MMD 9.32 正在烘焙 %d / %d 帧 · Esc 取消" % (frame, _job.end))
        return {"RUNNING_MODAL"}

    def cancel(self, context):
        stop_job()


class SwitchMMD932Action(bpy.types.Operator):
    bl_idname = "mmd_tools.switch_physics932"
    bl_label = "切换 MMD 物理动作"
    bl_description = '在烘焙前的源动作和当前角色已保存的物理烘焙动作之间切换。'
    bl_options = {"UNDO"}
    original: bpy.props.BoolProperty(name='Restore Original Action', default=False)

    def execute(self, context):
        root = Model.findRoot(context.object)
        try:
            arm = check_target(root)
            from . import timeline_physics

            if timeline_physics.owns(arm):
                raise ValueError("请先结束此角色的时间线物理预览")
            data = root.mmd_root
            if not data.physics932_result:
                raise ValueError("此角色尚无烘焙结果")
            ad = arm.animation_data_create()
            if self.original:
                if ad.action != data.physics932_result:
                    raise ValueError("当前没有使用此烘焙动作")
                restore_source(root, arm)
            else:
                if _active_legacy(root, arm):
                    raise ValueError("请先解除此角色的旧版物理装配")
                check_layers(root, arm)
                if ad.action != data.physics932_original:
                    raise ValueError("当前动作与烘焙时的源动作不同")
                _refresh_pose(root, arm)
                ad.action = data.physics932_result
        except ValueError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return {"FINISHED"}
