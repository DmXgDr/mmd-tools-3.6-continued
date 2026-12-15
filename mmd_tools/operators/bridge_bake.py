"""Background QuickVMD jobs. All Blender data access stays on the main thread."""
from array import array
from functools import lru_cache
from hashlib import blake2b
import json
import os
from pathlib import Path
from typing import NamedTuple
import shutil
import subprocess
import sys
import tempfile
import time

import bpy
from bpy.app.handlers import persistent
from .. import auto_scene_setup
from ..core.model import Model
from ..core.vmd.bridge_timing import bake_motion_file, motion_hash, output_sample_rate
from . import vmd_profiles
from . import timeline_physics, bridge_model

_job = None
_pending_model = None
_message = ''
_message_root = None
_last_file_bake = None
_previews = {}
_options = ('scale', 'margin', 'bone_mapper', 'rename_bones', 'use_underscore', 'dictionary',
            'use_pose_mode', 'use_mirror', 'update_scene_settings', 'use_NLA', 'convert_to_60fps', 'timeline_rate_explicit',
            'repair_bone_cuts', 'repair_morph_cuts', 'import_motion_audio', 'replace_motion_audio',
            'motion_audio_choice', 'typed_motion')


def supported():
    return sys.platform == 'win32' and sys.maxsize > 2**32


def import_rate_summary(use_60fps, *, bake_setting=None, source_rate=None):
    target = 60 if use_60fps else 30
    if bake_setting is not None:
        sampled = output_sample_rate(bake_setting, use_60fps)
        if sampled < target:
            return '桥烘 30 fps → 插值到 60 fps'
        if sampled > target:
            return '桥烘 60 fps → 30 fps（含半帧键）'
        return f'桥烘 {sampled} fps → 直接载入 {target} fps'
    if source_rate is None:
        return f'直接导入到 {target} fps 时间轴'
    if int(source_rate) < target:
        return '直接导入 · 30 → 60 fps（帧距 ×2）'
    if int(source_rate) > target:
        return '直接导入 · 60 → 30 fps（含半帧键）'
    return f'直接导入 · 保留 {target} fps 原帧距'


def import_target(context):
    objects = context.selected_objects
    if not objects or any('bone' not in vmd_profiles.capabilities(o) for o in objects):
        return None
    roots = {Model.findRoot(obj) for obj in objects}
    return next(iter(roots)) if len(roots) == 1 and None not in roots else None


def selected_vmd_paths(context, operator):
    params = getattr(getattr(context, 'space_data', None), 'params', None)
    if params and hasattr(params, 'filename'):
        directory = os.fsdecode(params.directory)
        selected = getattr(context, 'selected_files', ()) or ()
        if len(selected) > 1:
            return [os.path.join(directory, entry.name) for entry in selected]
        return [os.path.join(directory, params.filename)] if params.filename else []
    return [os.path.join(operator.directory, entry.name) for entry in operator.files] or (
        [operator.filepath] if operator.filepath else [])


def eligible_target(context, operator, paths=None):
    root = import_target(context)
    if not root or not supported():
        return None
    if paths is None:
        paths = selected_vmd_paths(context, operator)
    return root if (vmd_profiles.operator_mode(operator) in {'AUTO', 'MOTION'} and len(paths) == 1
                    and bake_motion_file(bpy.path.abspath(paths[0]))) else None


def settings(operator):
    return {name: getattr(operator, name) for name in _options if getattr(operator, name) not in ('', None)}


def remember_source(root, path, operator, target_60, digest=''):
    root.mmd_root.bridge_motion = os.path.abspath(path)
    options = settings(operator)
    # Store the actual key spacing, not the role preset's requested spacing.
    options['convert_to_60fps'] = target_60
    if operator.bridge_result_file and operator.bridge_frame_origin>=0:
        options['bridge_frame_origin'] = operator.bridge_frame_origin
    # A subsequent sidebar bake must not import a second copy of the soundtrack.
    for key in ('import_motion_audio', 'replace_motion_audio', 'motion_audio_choice'):
        options.pop(key, None)
    root['_bridge_import_options'] = json.dumps(options)
    root['_bridge_baseline'] = signature(root)
    root['_bridge_source_path'] = root.mmd_root.bridge_motion
    root['_bridge_source_digest'] = digest
    if not operator.bridge_result_file:
        root.mmd_root.bridge_input_rate = operator.bridge_source_rate
        for key in ('_bridge_cached_input', '_bridge_cached_tail_credit', '_bridge_baked_end', '_bridge_until',
                    '_bridge_generated_source', '_bridge_pending_load'):
            if key in root:
                del root[key]
    root['_bridge_origin'] = (operator.bridge_frame_origin if operator.bridge_result_file and operator.bridge_frame_origin>=0 else
                              (operator.margin + 1) * (2 if target_60 else 1))


def signature(root, watched=None):
    """Detect edits during background work before replacing any model animation."""
    return _animation_digest(root, watched)


def _animation_digest(root, watched, bindings_only=False):
    rig = Model(root)
    arm = rig.armature()
    digest = blake2b(digest_size=16)
    easing_digest = blake2b(digest_size=16)
    interpolations = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items
    simple_modes = {interpolations[name].value for name in ('CONSTANT', 'LINEAR', 'BEZIER')}

    def add_easing(points, modes):
        if simple_modes.issuperset(modes):
            return
        values = array('i', [0]) * len(points)
        points.foreach_get('easing', values)
        easing_digest.update(values)
        values = array('f', [0]) * len(points)
        for prop in ('amplitude', 'back', 'period'):
            points.foreach_get(prop, values)
            easing_digest.update(values)

    def add(value):
        digest.update(repr(value).encode('utf-8') + b'\0')
    objects = [root, arm, *rig.meshes(), *[o for o in root.children if o.mmd_type == 'PLACEHOLDER']]
    owners = {o for o in objects if o}
    owners.update(keys for o in objects if o and (keys := getattr(o.data, 'shape_keys', None)))
    actions = set()
    for owner in sorted(owners, key=lambda o:(o.bl_rna.identifier, o.name_full)):
        ad = owner.animation_data
        add((owner.bl_rna.identifier, owner.name_full, ad.action.name_full if ad and ad.action else None))
        if not ad:
            continue
        add((ad.use_nla,ad.action_blend_type,ad.action_extrapolation,ad.action_influence))
        if ad.action:
            actions.add(ad.action)
        for track in ad.nla_tracks:
            add((track.mute, track.is_solo))
            for strip in track.strips:
                add((strip.action.name_full if strip.action else None, strip.frame_start, strip.frame_end,
                     strip.action_frame_start, strip.action_frame_end, strip.scale, strip.repeat, strip.mute,
                     strip.influence, strip.blend_type, strip.blend_in, strip.blend_out, strip.use_reverse,
                     strip.extrapolation, strip.use_animated_time, strip.use_animated_influence))
                if strip.action:
                    actions.add(strip.action)
                for curve in strip.fcurves:
                    add((curve.data_path,curve.array_index,curve.mute))
                    points = curve.keyframe_points
                    for point in points:
                        add((tuple(point.co),tuple(point.handle_left),tuple(point.handle_right),point.interpolation))
                    modes = array('i', [0]) * len(points)
                    points.foreach_get('interpolation', modes)
                    add_easing(points, modes)
    if watched is not None:
        watched.update(owner.as_pointer() for owner in owners | actions)
        watched.update(obj.data.as_pointer() for obj in objects if obj and obj.data)
    if bindings_only:
        # Two different Actions can have the same name across library/undo boundaries.
        return (digest.digest(), easing_digest.digest(), frozenset(a.as_pointer() for a in actions))
    for action in sorted(actions, key=lambda a:a.name_full):
        for curve in action.fcurves:
            add((curve.data_path, curve.array_index, curve.mute, curve.extrapolation,
                 bool(curve.group and curve.group.mute)))
            if curve.sampled_points:
                samples = array('f',[0])*(2*len(curve.sampled_points))
                curve.sampled_points.foreach_get('co',samples)
                digest.update(samples)
            for mod in curve.modifiers:
                for prop in mod.bl_rna.properties:
                    if prop.type in {'FLOAT','INT','BOOLEAN','ENUM','STRING'}:
                        value = getattr(mod, prop.identifier)
                        add(tuple(value) if getattr(prop, 'is_array', False) else value)
            points = curve.keyframe_points
            for prop in ('co', 'handle_left', 'handle_right'):
                values = array('f', [0]) * (2*len(points))
                points.foreach_get(prop, values)
                digest.update(values)
            modes = array('i', [0])*len(points)
            points.foreach_get('interpolation', modes)
            digest.update(modes)
            add_easing(points, modes)
    # Keep the first half byte-for-byte compatible with baselines in older .blend files.
    return digest.hexdigest() + ':' + easing_digest.hexdigest()


def _baseline_matches(stored, current):
    return stored == current or stored == current.partition(':')[0]


@persistent
def _upgrade_legacy_baselines(*_):
    for root in bpy.data.objects:
        stored = root.get('_bridge_baseline')
        if not isinstance(stored, str) or len(stored) != 32 or root.library or root.mmd_type != 'ROOT':
            continue
        # The legacy part describes the original import, even if the saved action is already edited.
        # Capture easing before the first edit in this session without resetting that original part.
        root['_bridge_baseline'] = stored + ':' + signature(root).partition(':')[2]


def start_import(context, path, operator):
    root = import_target(context)
    if not root:
        raise ValueError('请选择同一 MMD 角色，然后导入一个动作')
    options = settings(operator)
    options['bridge_source_rate'] = operator.bridge_source_rate
    if options.get('import_motion_audio') and root in context.selected_objects:
        from ..audio_transfer import resolve_motion_audio
        options['bridge_audio_path'] = resolve_motion_audio(operator, paths=[path]) or ''
    options.pop('motion_audio_choice', None)
    if root not in context.selected_objects:
        options['import_motion_audio'] = False
    return start_or_choose(context, root, path, options, targets=list(vmd_profiles.selection_for(context, 'MOTION')))


def source_path(value, extensions, label):
    path = Path(bpy.path.abspath(value)).resolve() if value else None
    if not path or not path.is_file() or path.suffix.lower() not in extensions:
        raise ValueError('请在 MMD 侧栏指定有效的' + label)
    return path


def _has_animation(rig):
    def keyed(action):
        return action and any(curve.data_path.startswith('pose.bones[') and
                              curve.data_path.endswith(('.location', '.rotation_quaternion', '.rotation_euler', '.rotation_axis_angle', '.scale'))
                              and not curve.mute and not (curve.group and curve.group.mute)
                              and (curve.keyframe_points or curve.sampled_points) for curve in action.fcurves)

    arm = rig.armature()
    ad = arm.animation_data if arm else None
    return bool(ad and (keyed(ad.action) or (ad.use_nla and any(
        keyed(strip.action) for track in ad.nla_tracks if not track.mute for strip in track.strips if not strip.mute))))


def _same_source(path, recorded):
    if not path or not recorded:
        return False
    return os.path.normcase(os.path.normpath(bpy.path.abspath(path))) == os.path.normcase(os.path.normpath(bpy.path.abspath(recorded)))


class _BakeInput(NamedTuple):
    kind: str
    title: str
    detail: str = ''
    path: Path = None


def _file_input(motion, replacement=False):
    if not motion or not motion.is_file():
        raise ValueError('找不到所选的动作文件' if replacement else '找不到导入时的动作文件')
    if not bake_motion_file(motion):
        raise ValueError('请选择含角色骨骼关键帧的动作 VMD')
    title = '使用新选择的动作文件' if replacement else '使用导入时的动作文件'
    return _BakeInput('file', title, motion.name, motion)


def _file_digest(path, expected=''):
    digest = motion_hash(expected=expected)
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


@lru_cache(maxsize=16)
def _preview_digest(path, stamp, expected):
    # Do not read a large VMD on every UI redraw or F-curve edit.
    return _file_digest(path, expected)


def _verified(path, expected, payload, preview):
    if not expected or not path or not path.is_file():
        return False
    try:
        if preview:
            return _preview_digest(path, _file_stamp(str(path)), expected) == expected
        if payload is None:
            return _file_digest(path, expected) == expected
        # Never trust timestamps when actually baking. Reuse this same read
        # for name normalization and preflight, even on large motions.
        raw = path.read_bytes()
    except OSError:
        return False
    if motion_hash(raw, expected).hexdigest() != expected:
        return False
    payload.update(raw=raw, digest=expected)
    return True


def _sidebar_input(root, motion, before=None, watched=None, *, payload=None, preview=False):
    stored = root.get('_bridge_source_path', '')
    same = _same_source(str(motion), stored) if motion else bool(root.get('_bridge_generated_source'))
    # An explicitly chosen replacement takes precedence over the current action and its cache.
    if motion and not same:
        return _file_input(motion, replacement=True)
    if before is None:
        before = signature(root, watched)
    cache = root.get('_bridge_cached_input', '') if same else ''
    baseline = root.get('_bridge_baseline')
    unchanged = _baseline_matches(baseline, before)
    if (unchanged and cache and bake_motion_file(cache)
            and _verified(Path(cache), Path(cache).stem, payload, preview)):
        return _BakeInput('cache', '使用上次导出的角色动作', '角色动画与上次烘焙时一致', Path(cache))
    has_keys = _has_animation(Model(root))
    if same and baseline and not unchanged and not has_keys:
        raise ValueError('角色动作已清空，请先导入动作')
    # The filename alone cannot identify a motion. Older scenes with no
    # fingerprint keep their actual animation instead of guessing from disk.
    needs_export = not unchanged or root.get('_bridge_composite') or not motion or bool(cache)
    unsafe_source = not needs_export and not _verified(
        motion, root.get('_bridge_source_digest'), payload, preview)
    if has_keys and (needs_export or unsafe_source):
        if cache and unchanged:
            detail = '上次文件不可用，将重新导出'
        elif motion and not motion.is_file():
            detail = '原文件已丢失，将从角色导出'
        elif unsafe_source and root.get('_bridge_source_digest'):
            detail = '原动作文件已变更，将使用角色当前动作'
        else:
            detail = '烘焙前将导出当前动作到桥中烘焙'
        return _BakeInput('current', '使用 Blender 中的角色动作', detail)
    if unsafe_source:
        raise ValueError('无法确认原动作文件，请重新导入 VMD')
    if cache:
        raise ValueError('上次导出的动作文件不可用')
    if not motion:
        raise ValueError('角色还没有动作，请先导入 VMD')
    return _file_input(motion)


class _SourcePreview:
    def __init__(self, root, settings):
        self.root = root
        self.name = root.name
        self.settings = settings
        self.watched = {root.as_pointer()}
        self.due = 0.0
        self.last_checked = 0.0
        self.files = None
        self.bindings = None
        self.check_curves = True
        self.source = None
        self.requested = False


def _preview_settings(root):
    return (root.mmd_root.bridge_motion, root.get('_bridge_cached_input', ''),
            root.get('_bridge_source_path'), root.get('_bridge_baseline'),
            root.get('_bridge_generated_source'), root.get('_bridge_composite'), root.get('_bridge_source_digest'))


def _file_stamp(path):
    if path:
        try:
            info = Path(bpy.path.abspath(path)).stat()
            return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino
        except OSError:
            pass
    return None


def _refresh_previews():
    if _job:
        # The job panel shows progress. Revalidate when the source panel is drawn again.
        return None
    now = time.monotonic()
    wait = None
    updated = False
    for ptr, entry in list(_previews.items()):
        if not entry.requested:
            continue
        previous = entry.source
        try:
            if now - entry.last_checked >= 1:
                stamps = tuple(_file_stamp(path) for path in entry.settings[:2])
                if stamps != entry.files:
                    entry.files, entry.due, entry.check_curves = stamps, now, True
                entry.last_checked = now
            if entry.due is None:
                entry.requested = False
                continue
            if now < entry.due:
                delay = entry.due - now
                wait = delay if wait is None else min(wait, delay)
                continue
            root = entry.root
            value = entry.settings[0]
            motion = Path(bpy.path.abspath(value)).resolve() if value else None
            entry.watched = {ptr}
            if not motion or _same_source(value, root.get('_bridge_source_path')):
                bindings = _animation_digest(root, entry.watched, bindings_only=True)
                if entry.check_curves or bindings != entry.bindings:
                    entry.source = _sidebar_input(root, motion, preview=True)
                entry.bindings = bindings
            elif entry.check_curves:
                entry.source = _file_input(motion, replacement=True)
        except (ValueError, OSError) as error:
            entry.source = _BakeInput('unavailable', str(error), '可在烘焙设置中选择动作文件')
        except ReferenceError:
            _previews.pop(ptr, None)
            continue
        entry.check_curves = False
        entry.due = None
        entry.requested = False
        updated |= entry.source != previous
    if updated:
        redraw()
    return wait


def _preview_input(root):
    ptr = root.as_pointer()
    settings = _preview_settings(root)
    entry = _previews.get(ptr)
    if entry is None or entry.settings != settings:
        # Only retain a few recently displayed characters across Blender windows.
        if entry is None and len(_previews) >= 8:
            del _previews[next(iter(_previews))]
        entry = _previews[ptr] = _SourcePreview(root, settings)
    entry.name = root.name
    if entry.due is not None or time.monotonic() - entry.last_checked >= 1:
        entry.requested = True
        if not bpy.app.timers.is_registered(_refresh_previews):
            bpy.app.timers.register(_refresh_previews, first_interval=.05)
    return entry.source or _BakeInput('checking', '正在检查角色动作…')


@persistent
def _animation_updated(scene, depsgraph):
    if not _previews:
        return
    changed = set()
    actions = set()
    for update in depsgraph.updates:
        data = update.id.original
        ptr = data.as_pointer()
        changed.add(ptr)
        if isinstance(data, bpy.types.Action):
            actions.add(ptr)
    due = time.monotonic() + .2
    collection_changed = depsgraph.id_type_updated('COLLECTION')
    active = bpy.context.active_object
    active_root = Model.findRoot(active) if active and not _job else None
    for entry in _previews.values():
        if not collection_changed and entry.watched.isdisjoint(changed):
            continue
        # Evaluation, selection and viewport operations also tag owners and
        # collections. Check their bindings before scanning any keyframes.
        entry.check_curves |= not entry.watched.isdisjoint(actions)
        if entry.due is None:
            entry.due = due
        if active_root is not None and active_root == entry.root:
            entry.requested = True
            if not bpy.app.timers.is_registered(_refresh_previews):
                bpy.app.timers.register(_refresh_previews, first_interval=.2)


@persistent
def _history_changed(*_):
    # Undo may replace RNA IDs. Rebind by name and retain the published label
    # until the restored character has been checked.
    entries = list(_previews.values())
    _previews.clear()
    for entry in entries:
        root = bpy.data.objects.get(entry.name)
        if root and root.mmd_type == 'ROOT':
            entry.root = root
            ptr = root.as_pointer()
            entry.watched = {ptr}
            entry.check_curves = True
            entry.due = 0.0
            _previews[ptr] = entry


@persistent
def _clear_previews(*_):
    _previews.clear()
    _preview_digest.cache_clear()
    if bpy.app.timers.is_registered(_refresh_previews):
        bpy.app.timers.unregister(_refresh_previews)


def busy_for(root):
    return bool(_job and _job['root'] == root and not _job.get('result_handled'))


def _check_local_physics(root):
    from . import physics932
    if physics932.baking_for(root) or timeline_physics.owns(Model(root).armature()):
        raise ValueError('请先结束该角色的本地物理预览，或等待本地烘焙完成')


def _rig_key(root):
    return tuple((b.name,bridge_model.key(b),b.parent.name if b.parent else '',tuple(b.bone.head_local))
                 for b in bridge_model.bones(root))


def pending_model():
    return _pending_model is not None


def start_or_choose(context,root,path,options,from_sidebar=False,targets=None):
    global _pending_model
    if _pending_model:raise ValueError('请先完成或取消上一次原模型选择')
    try:
        start(context,root,path,options,from_sidebar,targets)
        return True
    except bridge_model.NeedModel:
        if bpy.app.background:raise
        import uuid
        _pending_model=dict(token=uuid.uuid4().hex,root=root,scene=context.scene,layer=context.view_layer,
                            motion=path,options=dict(options),sidebar=from_sidebar,targets=list(targets or [root]),
                            before=signature(root),rig_key=_rig_key(root),project=bpy.data.filepath,
                            fps=(context.scene.render.fps,context.scene.render.fps_base))
        _schedule_picker()
        return False


def _schedule_picker():
    # Open only after the VMD popup / file browser has finished its own EXEC.
    # No nested FILE_PATH widget, and no brittle dependency on active_operator.
    if not bpy.app.timers.is_registered(_open_picker):
        bpy.app.timers.register(_open_picker,first_interval=.12)


def _check_request(ctx,p):
    root=p['root']
    if (bpy.data.filepath!=p['project'] or ctx.scene!=p['scene'] or ctx.view_layer!=p['layer']
        or not ctx.view_layer.objects.get(root.name) or signature(root)!=p['before'] or _rig_key(root)!=p['rig_key']
        or (ctx.scene.render.fps,ctx.scene.render.fps_base)!=p['fps']
        or any(ctx.view_layer.objects.get(o.name)!=o or Model.findRoot(o)!=root for o in p['targets'])):
        raise ValueError('工程、角色或动作已改变，本次导入已取消')


def _open_picker():
    global _pending_model,_message
    p=_pending_model
    if not p:return
    try:
        for w in bpy.context.window_manager.windows:
            if w.scene!=p['scene'] or w.view_layer!=p['layer']:continue
            area=next((a for a in w.screen.areas if a.type=='VIEW_3D'),None)
            if not area:continue
            region=next(q for q in area.regions if q.type=='WINDOW')
            with bpy.context.temp_override(window=w,area=area,region=region):
                _check_request(bpy.context,p)
                result=bpy.ops.mmd_tools.bridge_pick_source('INVOKE_DEFAULT',token=p['token'])
                if 'RUNNING_MODAL' not in result:raise ValueError('无法打开模型选择窗口')
            return
        raise ValueError('原工程窗口已关闭，本次导入已取消')
    except Exception as e:
        _pending_model=None;_message=str(e);redraw()


class BridgePickSource(bpy.types.Operator):
    bl_idname='mmd_tools.bridge_pick_source'
    bl_label='选择原模型并继续烘焙'
    bl_options={'INTERNAL'}
    token:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    filepath:bpy.props.StringProperty(subtype='FILE_PATH',options={'HIDDEN','SKIP_SAVE'})
    filter_glob:bpy.props.StringProperty(default='*.pmx;*.pmd',options={'HIDDEN'})
    def invoke(self,context,event):
        p=_pending_model
        if not p or self.token!=p['token']:return {'CANCELLED'}
        folder=p['root'].get('import_folder') or os.path.dirname(bpy.data.filepath)
        if folder:self.filepath=bpy.path.abspath(folder)+os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}
    def draw(self,context):
        if _pending_model:
            self.layout.label(text='没找到原模型，请手动选择。')
    def execute(self,context):
        global _pending_model,_message
        p=_pending_model
        if not p or self.token!=p['token']:return {'CANCELLED'}
        try:
            _check_request(context,p)
            start(context,p['root'],p['motion'],p['options'],p['sidebar'],p['targets'],self.filepath)
        except bridge_model.NeedModel as e:
            self.report({'WARNING'},str(e));_schedule_picker();return {'CANCELLED'}
        except Exception as e:
            _pending_model=None;_message=str(e);self.report({'ERROR'},str(e));return {'CANCELLED'}
        _pending_model=None;return {'FINISHED'}
    def cancel(self,context):
        global _pending_model,_message
        if _pending_model and self.token==_pending_model['token']:
            _pending_model=None;_message='已取消选择原模型，未导入动作';redraw()


def start(context, root, path, options, from_sidebar=False, targets=None, explicit_model=None):
    global _job, _message, _message_root
    if not supported():
        raise ValueError('MMDBridge 需要 64 位 Windows')
    if _job:
        raise ValueError('已有烘焙任务正在运行')
    if not root or not Model(root).armature():
        raise ValueError('请选择含骨架的 MMD 角色')
    _check_local_physics(root)
    rig = Model(root)
    targets = targets or [root]
    before = signature(root)
    motion = Path(bpy.path.abspath(path)).resolve() if path else None
    payload = {}
    source = _sidebar_input(root, motion, before, payload=payload) if from_sidebar else _file_input(motion)
    source_kind = source.kind
    cached = str(source.path) if source_kind == 'cache' else ''
    edited = source_kind == 'current'
    options = dict(options)
    action_fps = 60 if options['convert_to_60fps'] else 30
    original_rate = int(options.get('bridge_source_rate', root.mmd_root.bridge_input_rate))
    options['bridge_source_rate'] = str(original_rate)
    rate = output_sample_rate(root.mmd_root.bridge_rate, options['convert_to_60fps'])
    options['bridge_result_rate'] = rate
    if options.get('use_NLA'):
        options['bridge_nla_at'] = (context.scene.frame_current + context.scene.frame_subframe)*(action_fps//30)
    if options.get('use_pose_mode'):
        options['bridge_pose_frame'] = context.scene.frame_current + context.scene.frame_subframe
    worker = Path(__file__).resolve().parents[1] / '_vendor/quickvmd/worker.py'
    python = Path(sys.prefix) / 'bin/python.exe'
    if not python.is_file() or not worker.with_name('runtime.zip').is_file():
        raise ValueError('安装包缺少 Blender Python 或内置 MMDBridge 运行包')
    folder = Path(tempfile.mkdtemp(prefix='mmdtools-bridge-'))
    try:
        choice=bridge_model.resolve(root,folder,explicit_model)
        model_export=None
        aliases={}
        wire=bridge_model.wire_names(root,choice)
        options.pop('bridge_name_map',None)
        if wire:options['bridge_name_map']=json.dumps(wire,ensure_ascii=False)
        if choice.path:
            model,aliases=bridge_model.prepare(choice,folder,wire)
        else:
            aliases=bridge_model.source_aliases(choice)
            model=folder/'scene-model.pmx'
            model_export=dict(root=root.name,scene=context.scene.name,layer=context.view_layer.name,
                              scale=(choice.info or {}).get('matched_scale') or root.get('mmd932_import_scale',root.empty_display_size*.2))
            bpy.data.libraries.write(str(folder/'scene.blend'),{context.scene},path_remap='ABSOLUTE')
        fallback = bpy.utils.user_resource('DATAFILES', path='MMDBridge/VMD', create=True)
        if not motion:
            motion = Path(fallback)/'当前动作.vmd'
        input_path = motion
        source_rate = original_rate
        tail = root.mmd_root.bridge_tail
        retained = ''
        edit_request = None
        if edited:
            source_rate = 60
            input_path = folder/'edited.vmd'
            if not model_export:bpy.data.libraries.write(str(folder/'scene.blend'),{context.scene},path_remap='ABSOLUTE')
            previous = json.loads(root.get('_bridge_import_options', '{}'))
            input_fps = (60 if previous['convert_to_60fps'] else 30) if 'convert_to_60fps' in previous else action_fps
            origin = root.get('_bridge_origin', 1)
            owners = [root, rig.armature(), *(m.data.shape_keys for m in rig.meshes() if m.data.shape_keys)]
            for owner in owners:
                ad = owner.animation_data
                if ad and ad.use_nla:
                    for track in ad.nla_tracks:
                        if not track.mute:
                            origin = min(origin,min((s.frame_start for s in track.strips if not s.mute),default=origin))
            origin = max(0, origin)
            options['bridge_frame_origin'] = origin * action_fps / input_fps
            edit_request = dict(root=root.name,scene=context.scene.name,layer=context.view_layer.name,
                                origin=origin,scale=options['scale'],action_fps=input_fps,
                                previous_end=root.get('_bridge_baked_end',-1),previous_tail=root.get('_bridge_until',0),
                                cache=bpy.utils.user_resource('DATAFILES',path='MMDBridge/编辑动作',create=True))
            # Edits are already expressed on the character in Blender.
            options.update(use_mirror=False, use_pose_mode=False, bone_mapper='PMX', use_NLA=False)
        elif cached:
            input_path, source_rate, retained = Path(cached), 60, cached
            tail = max(0, tail-root.get('_bridge_cached_tail_credit',0))
        source_digest = root.get('_bridge_source_digest', '')
        input_digest = ''
        if not edited:
            from .bridge_motion_names import normalize
            raw = payload.pop('raw', None)
            if raw is None:
                raw = input_path.read_bytes()
            input_digest = payload.get('digest') or motion_hash(raw).hexdigest()
            if not cached:
                source_digest = input_digest
            normalized = normalize(input_path, folder, rig, aliases, options, wire, raw=raw, require_match=True)
            del raw
            if normalized != input_path:
                # Private, remapped copy; its hash is not the source identity.
                input_digest = _file_digest(normalized)
            input_path = normalized
            options['bone_mapper']='PMX'
        request = dict(model=str(model), model_export=model_export, name_map=wire, input_digest=input_digest,
                       model_stem=choice.path.stem if choice.path else bpy.path.clean_name(root.name),
                       model_title=choice.info['title'] if choice.path else (root.mmd_root.name or root.name), motion=str(motion), input=str(input_path), source_rate=source_rate,
                       rate=rate, tail=tail, preroll=root.mmd_root.bridge_preroll,
                       cut_buffer=root.mmd_root.bridge_cut_buffer,
                       include_morphs=root in targets,
                       parent=os.getpid(), fallback=fallback, blender=bpy.app.binary_path, edit=edit_request)
        if not from_sidebar:
            request['file_import'] = True
            if _last_file_bake and _last_file_bake['path'] == root.get('_bridge_last_file'):
                request['previous_bake'] = _last_file_bake
        options['bridge_cut_source_rate'] = source_rate
        if options['convert_to_60fps'] and (options.get('repair_bone_cuts') or options.get('repair_morph_cuts')):
            if edited or cached:
                request['cut_from_edit_cache'] = True
            else:
                request['cut_cache'] = bpy.utils.user_resource('DATAFILES', path='MMDBridge/瞬切来源', create=True)
        (folder / 'request.json').write_text(json.dumps(request), 'utf-8')
        with (folder / 'worker.log').open('wb') as log:
            process = subprocess.Popen([str(python), '-I', '-X', 'utf8', str(worker), str(folder)], cwd=folder,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    _job = dict(rig_key=_rig_key(root),process=process, folder=folder, root=root, scene=context.scene,
                view_layer=context.view_layer, before=before, options=options, motion=str(motion),
                scene_fps=(context.scene.render.fps, context.scene.render.fps_base),
                recipe=dict(cache=retained, source_digest=source_digest, generated_source=not path, tail=root.mmd_root.bridge_tail, credit=root.mmd_root.bridge_tail-tail,
                            targets=[obj.name for obj in targets]),
                targets=targets, source_kind=source_kind, source=source)
    if choice.path:
        try:
            root.mmd_root.bridge_model=str(choice.path)
            bridge_model.memory(root,choice.path)
        except (RuntimeError,ReferenceError):pass
    _message_root = root
    _message = {'current':'正在导出当前角色动作', 'cache':'正在使用上次导出的编辑动作', 'file':'正在读取角色 VMD'}[source_kind]
    if not bpy.app.timers.is_registered(tick):
        bpy.app.timers.register(tick, first_interval=.2)
    redraw()


def redraw():
    wm = bpy.context.window_manager
    if wm:
        for window in wm.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()


def apply_result(context, root, path, source, options, targets=None):
    _check_local_physics(root)
    if root.mmd_root.is_built:
        raise ValueError('请先关闭该角色的实时物理或清除已构建的物理，再载入烘焙动作')
    if context.mode != 'OBJECT':
        raise ValueError('切换到物体模式后可载入结果')
    if not context.view_layer.objects.get(root.name):
        raise ValueError('请切回该角色所在的视图层')
    options = dict(options)
    # Blender reuses the last operator's values for omitted properties, even on
    # EXEC_DEFAULT. Resolve old or sparse recipes independently of that history.
    defaults = bpy.ops.mmd_tools.import_vmd.get_rna_type().properties
    for key in (*_options, 'bridge_result_rate', 'bridge_source_rate', 'bridge_cut_source',
                'bridge_cut_source_rate', 'bridge_nla_at', 'bridge_frame_origin'):
        if key not in options and key not in {'dictionary', 'motion_audio_choice'}:
            options[key] = defaults[key].default
    options.setdefault('bridge_name_map','')
    if options['bone_mapper'] == 'RENAMED_BONES':
        options.setdefault('dictionary', 'DISABLED')
    if options['use_pose_mode']:
        options.setdefault('bridge_pose_frame', context.scene.frame_current + context.scene.frame_subframe)
    # Audio paths captured on submit override automatic matching. A legacy
    # recipe without a path can still resolve a soundtrack from its original VMD.
    if options['import_motion_audio'] and 'bridge_audio_path' not in options:
        options.setdefault('motion_audio_choice', 'AUTO')
    targets = [root] if targets is None else targets
    if not targets or any(obj is None or context.view_layer.objects.get(obj.name) != obj or
                          Model.findRoot(obj) != root for obj in targets):
        raise ValueError('原导入目标已移除或不在当前视图层，烘焙 VMD 已保存')
    # Use the original motion for audio matching and the baked file for action data.
    selected = list(context.selected_objects)
    active = context.view_layer.objects.active
    try:
        for obj in selected:
            obj.select_set(False)
        for obj in targets:
            obj.select_set(True)
        context.view_layer.objects.active = targets[0]
        with context.temp_override(active_object=targets[0], object=targets[0], selected_objects=targets,
                                   selected_editable_objects=targets):
            result = bpy.ops.mmd_tools.import_vmd('EXEC_DEFAULT', True, filepath=source,
                bridge_bake=False, bridge_result_file=path, **options)
    finally:
        for obj in targets:
            obj.select_set(False)
        for obj in selected:
            obj.select_set(True)
        context.view_layer.objects.active = active
    if 'FINISHED' not in result:
        raise ValueError('烘焙 VMD 已保存，动作导入未完成')
    recipe = json.loads(root.get('_bridge_last_recipe','{}'))
    root['_bridge_cached_input'] = recipe.get('cache','')
    root['_bridge_source_digest'] = recipe.get('source_digest', '')
    root['_bridge_until'] = recipe.get('tail',0)
    root['_bridge_cached_tail_credit'] = recipe.get('credit',0)
    root['_bridge_baked_end'] = recipe.get('end',-1)
    root['_bridge_generated_source'] = recipe.get('generated_source', False)
    if root['_bridge_generated_source']:
        root.mmd_root.bridge_motion = ''
        root['_bridge_source_path'] = ''
    root['_bridge_pending_load'] = False
    root.mmd_root.bridge_input_rate = options.get('bridge_source_rate','30')


def keep_failure_log(job, message):
    folder = Path(bpy.utils.user_resource('DATAFILES', path='MMDBridge/日志', create=True))
    path = folder / (job['folder'].name + '.log')
    with path.open('w', encoding='utf-8') as log:
        log.write(message + '\n')
        for name in ('worker.log', 'native.log'):
            source = job['folder']/name
            if source.is_file():
                with source.open('rb') as stream:
                    stream.seek(max(0, source.stat().st_size-65536))
                    log.write('\n' + name + '\n' + stream.read().decode('utf-8', errors='replace'))
    job['root']['_bridge_failure_log'] = str(path)


def tick():
    global _job, _message, _last_file_bake
    job = _job
    if not job:
        return None
    process = job['process']
    running = process.poll() is None
    if running and job.get('result_handled'):
        return .3
    state = job.get('published_state')
    if state is None:
        try:
            state = json.loads((job['folder'] / 'state.json').read_text('utf-8'))
        except (OSError, ValueError):
            state = {}
    published = bool(state.get('done') and state.get('output'))
    if running and (not published or job.get('cancelled') or job.get('forced_error')):
        now = time.monotonic()
        phase = state.get('message', '等待后台进程')
        if phase != job.get('phase'):
            job.update(phase=phase, phase_start=now)
        elapsed = int(now-job['phase_start'])
        startup = state.get('startup') or not state
        if startup and elapsed >= 60 and not job.get('cancelled') and not job.get('forced_error'):
            job['forced_error'] = phase + '超过 60 秒没有响应，已停止本次后台任务'
            job['process'].terminate()
        if job.get('cancelled') and now-job['cancelled'] > 5 and not job.get('forced_cancel'):
            job['forced_cancel'] = True
            job['process'].terminate()
        status = ('正在取消' if job.get('cancelled') else job.get('forced_error') or
                  ('%s · %d 秒' % (phase, elapsed) if startup else phase))
        if status != _message:
            _message = status
            redraw()
        return .3
    if published and 'published_state' not in job and not (job.get('cancelled') or job.get('forced_error')):
        # Return to the event loop so the sidebar can paint before the main
        # thread starts creating Blender F-Curves. Keep the worker's final
        # state even if its process exits between these two timer callbacks.
        job['published_state'] = state
        _message = '正在导入动作到 Blender…'
        redraw()
        return .12
    try:
        if job.get('cancelled'):
            _message = '已取消烘焙'
        elif published and not job.get('result_handled') and not job.get('forced_error'):
            # The worker publishes a closed file by atomic rename before done.
            # Blender can read it while MMD releases the private desktop.
            root = job['root']
            path = state['output']
            if root.name not in bpy.data.objects:
                raise ValueError('角色已移除，VMD 已保存到 ' + path)
            _last_file_bake = state.get('file_bake')
            root['_bridge_last_file'] = path
            root['_bridge_last_source'] = job['motion']
            job['options']['bridge_cut_source'] = state.get('cut_source', '')
            root['_bridge_last_options'] = json.dumps(job['options'])
            root['_bridge_pending_load'] = True
            recipe = dict(job['recipe'], end=state.get('end', -1), cut_buffers=state.get('cut_buffers', []))
            if state.get('cache'):
                recipe.update(cache=state['cache'],credit=state.get('credit',0))
            root['_bridge_last_recipe'] = json.dumps(recipe)
            scene = job['scene']
            fps_changed = (job['options'].get('update_scene_settings') and
                           job['scene_fps'] != (scene.render.fps, scene.render.fps_base))
            if fps_changed:
                _message = '场景帧率已更改，VMD 已保存，可手动载入'
            elif (bpy.context.scene != scene or bpy.context.view_layer != job['view_layer']
                    or signature(root) != job['before'] or _rig_key(root)!=job['rig_key']):
                _message = '工程或动作已更改，VMD 已保存，可手动载入'
            else:
                apply_result(bpy.context, root, path, job['motion'], job['options'], job['targets'])
                _message = ('已复用上次烘焙，已载入 ' if state.get('reused') else '烘焙完成，已载入 ') + Path(path).name
                if recipe['cut_buffers']:
                    _message += '（已缓冲 %d 处瞬切）' % len(recipe['cut_buffers'])
        elif not job.get('result_handled'):
            reason = job.get('forced_error') or (state.get('message') if state.get('error') else
                                                 '后台进程异常退出：' + state.get('message', '等待启动'))
            _message = '烘焙失败：' + reason
            keep_failure_log(job, _message)
    except (ReferenceError, RuntimeError, ValueError, OSError) as error:
        _message = str(error)
    finally:
        if job.get('published_state'):
            job['result_handled'] = True
        exit_code = process.poll()
        if exit_code is not None:
            _job = None
            try:
                if exit_code and job.get('result_handled'):
                    keep_failure_log(job, '后台清理异常退出（%s）' % exit_code)
            except (OSError, ReferenceError):
                pass  # Published output can outlive its original Blender object.
            finally:
                shutil.rmtree(job['folder'], ignore_errors=True)
        redraw()
    return .3 if _job is job else None


@persistent
def shutdown(*_):
    global _job, _message, _message_root, _last_file_bake
    global _pending_model
    _pending_model=None
    if bpy.app.timers.is_registered(_open_picker):bpy.app.timers.unregister(_open_picker)
    _last_file_bake = None
    _clear_previews()
    if _job:
        if _job['process'].poll() is None:
            try:
                (_job['folder'] / 'abandoned').touch()
                if not (_job.get('published_state') or _job.get('result_handled')):
                    (_job['folder'] / 'cancel').touch()
            except FileNotFoundError:
                pass  # The worker has already removed the abandoned job.
        if _job['process'].poll() is not None:
            shutil.rmtree(_job['folder'], ignore_errors=True)
    _job, _message, _message_root = None, '', None
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)


def register():
    bpy.types.WindowManager.mmd_tools_bridge_show_settings = bpy.props.BoolProperty(
        name='烘焙设置', description='展开或收起模型、动作、帧率、预热、补帧和瞬切缓冲设置', options={'SKIP_SAVE'}, default=False)
    bpy.app.handlers.load_pre.append(shutdown)
    bpy.app.handlers.load_post.append(_upgrade_legacy_baselines)
    bpy.app.handlers.depsgraph_update_post.append(_animation_updated)
    bpy.app.handlers.undo_post.append(_history_changed)
    bpy.app.handlers.redo_post.append(_history_changed)
    # Registration can occur while a project is already open. Data access is restricted until it returns.
    bpy.app.timers.register(_upgrade_legacy_baselines)


def unregister():
    del bpy.types.WindowManager.mmd_tools_bridge_show_settings
    bpy.app.handlers.load_pre.remove(shutdown)
    bpy.app.handlers.load_post.remove(_upgrade_legacy_baselines)
    bpy.app.handlers.depsgraph_update_post.remove(_animation_updated)
    bpy.app.handlers.undo_post.remove(_history_changed)
    bpy.app.handlers.redo_post.remove(_history_changed)
    if bpy.app.timers.is_registered(_upgrade_legacy_baselines):
        bpy.app.timers.unregister(_upgrade_legacy_baselines)
    shutdown()


class BridgeBake(bpy.types.Operator):
    bl_idname = 'mmd_tools.bridge_bake'
    bl_label = '一键使用内置MMD桥烘焙物理'
    bl_description = '使用上方显示的动作来源，在后台用 MMD 烘焙角色物理，完成后载入结果'

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return bool('bone' in vmd_profiles.capabilities(obj) and Model.findRoot(obj))

    def execute(self, context):
        root = Model.findRoot(context.active_object)
        try:
            if root is None:
                raise ValueError('请先选中一个 MMD 角色')
            options = json.loads(root.get('_bridge_import_options', '{}'))
            options.setdefault('scale', root.get('mmd932_import_scale', .08))
            target_60 = auto_scene_setup.is_60_fps(context.scene)
            if 'bridge_frame_origin' in options and options.get('convert_to_60fps', target_60) != target_60:
                options['bridge_frame_origin'] *= 2 if target_60 else .5
            options['convert_to_60fps'] = target_60
            options.setdefault('update_scene_settings', False)
            options['bridge_source_rate'] = root.mmd_root.bridge_input_rate
            targets = [obj for obj in vmd_profiles.selection_for(context, 'MOTION') if Model.findRoot(obj) == root]
            start_or_choose(context, root, root.mmd_root.bridge_motion, options, from_sidebar=True, targets=targets)
        except Exception as error:
            context.window_manager.mmd_tools_bridge_show_settings = True
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return {'FINISHED'}


class CancelBridgeBake(bpy.types.Operator):
    bl_idname = 'mmd_tools.cancel_bridge_bake'
    bl_label = '取消烘焙'
    bl_description = '停止正在运行的后台 MMD 烘焙并清理本次临时文件。'

    def execute(self, context):
        if _job and not (_job.get('published_state') or _job.get('result_handled')):
            (_job['folder'] / 'cancel').touch()
            _job['cancelled'] = time.monotonic()
        return {'FINISHED'}


class LoadBridgeBake(bpy.types.Operator):
    bl_idname = 'mmd_tools.load_bridge_bake'
    bl_label = '载入上次烘焙结果'
    bl_description = '把上次导出的 VMD 重新载入当前角色，沿用上次的导入设置，无需重新烘焙。'
    bl_options = {'UNDO'}

    def execute(self, context):
        root = Model.findRoot(context.active_object)
        if not root or not root.get('_bridge_last_file'):
            return {'CANCELLED'}
        try:
            options = json.loads(root['_bridge_last_options'])
            options['import_motion_audio'] = False
            options.setdefault('update_scene_settings', False)
            recipe = json.loads(root.get('_bridge_last_recipe', '{}'))
            targets = [context.view_layer.objects.get(name) for name in recipe.get('targets', [root.name])]
            apply_result(context, root, root['_bridge_last_file'], root['_bridge_last_source'], options, targets)
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return {'FINISHED'}


class OpenBridgeOutput(bpy.types.Operator):
    bl_idname = 'mmd_tools.open_bridge_output'
    bl_label = '打开烘焙输出目录'
    bl_description = '在文件管理器中打开上次烘焙生成的 VMD 所在的文件夹'
    bl_options = {'INTERNAL'}

    show_log: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.show_log:
            return '打开最近一次烘焙失败的日志，查看后台 MMD 停在哪一步'
        return cls.bl_description

    def execute(self, context):
        root = Model.findRoot(context.active_object)
        if root is None:
            return {'CANCELLED'}
        if self.show_log:
            path = root.get('_bridge_failure_log', '')
        else:
            path = os.path.dirname(root.get('_bridge_last_file', ''))
        if not path or not os.path.exists(path):
            self.report({'WARNING'}, '找不到上次烘焙的日志' if self.show_log else '找不到上次烘焙的输出文件夹')
            return {'CANCELLED'}
        return bpy.ops.wm.path_open(filepath=path)


def draw(layout, context):
    root = Model.findRoot(context.active_object) if BridgeBake.poll(context) else None
    if not supported() or not (root or _job):
        return
    box = layout.box()
    if _job:
        box.label(text='内置 MMD 桥 · 角色物理烘焙', icon='PHYSICS')
        if _job.get('published_state') and not _job.get('result_handled'):
            box.label(text=_message, icon='IMPORT')
            return
        if _job.get('result_handled'):
            box.label(text=_message, icon='INFO')
            box.label(text='正在关闭后台 MMD', icon='TIME')
            return
        box.label(text='正在烘焙 ' + _job['root'].name, icon='MOD_PHYSICS')
        options = _job['options']
        box.label(text=import_rate_summary(options['convert_to_60fps'], bake_setting=options['bridge_result_rate']))
        box.label(text=_job['source'].title, icon='ACTION')
        if _job['source_kind'] == 'file':
            box.label(text=_job['source'].detail)
        box.label(text=_message, icon='TIME')
        box.operator('mmd_tools.cancel_bridge_bake', icon='CANCEL')
        return

    props = root.mmd_root
    wm = context.window_manager
    expanded = wm.mmd_tools_bridge_show_settings
    box.label(text='角色物理烘焙', icon='PHYSICS')
    source = _preview_input(root)
    icon = {'checking': 'TIME', 'unavailable': 'INFO'}.get(source.kind, 'ACTION')
    box.label(text=source.title, icon=icon)
    if source.detail:
        box.label(text=source.detail)
    use_60fps = auto_scene_setup.is_60_fps(context.scene)
    box.label(text=import_rate_summary(use_60fps, bake_setting=props.bridge_rate), icon='TIME')
    bake = box.row()
    bake.scale_y = 1.15
    bake.enabled = not pending_model() and source.kind in {'file', 'current', 'cache'}
    bake.operator(BridgeBake.bl_idname, icon='MOD_PHYSICS')

    pending = root.get('_bridge_pending_load') and root.get('_bridge_last_file')
    if root == _message_root and _message:
        box.label(text=_message, icon='INFO')
    if pending:
        box.operator('mmd_tools.load_bridge_bake', text='载入待应用的烘焙结果', icon='IMPORT')
    log = root.get('_bridge_failure_log')
    failed = root == _message_root and _message.startswith('烘焙失败')
    if log and failed:
        box.operator('mmd_tools.open_bridge_output', text='查看失败日志', icon='TEXT').show_log = True
    box.prop(wm, 'mmd_tools_bridge_show_settings', text='烘焙设置',
             icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT', emboss=False)
    if expanded:
        settings = box.column(align=True)
        settings.prop(props, 'bridge_motion', text='动作')
        if source.kind not in {'current', 'cache'}:
            settings.prop(props, 'bridge_input_rate', text='原 VMD 帧率')
        settings.prop(props, 'bridge_rate', text='物理采样率')
        settings.prop(props, 'bridge_preroll', text='首姿预热')
        settings.prop(props, 'bridge_tail', text='尾部补帧')
        settings.prop(props, 'bridge_cut_buffer')
        result = root.get('_bridge_last_file')
        if result:
            if not pending:
                box.operator('mmd_tools.load_bridge_bake', icon='IMPORT')
            box.operator('mmd_tools.open_bridge_output', text='打开输出目录', icon='FILE_FOLDER')
        if log and not failed:
            box.operator('mmd_tools.open_bridge_output', text='查看上次失败日志', icon='TEXT').show_log = True
