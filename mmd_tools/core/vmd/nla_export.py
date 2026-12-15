"""Sample the evaluated NLA stack without assigning, baking or deleting user Actions."""
from contextlib import contextmanager
import math

import bpy
import numpy as np

from ..camera import MMDCamera
from ..lamp import MMDLamp
from .bridge_snapshot import compact


def _owners(args):
    arm = args.get('armature')
    if arm:
        yield arm, 'pose'
        if arm.parent and arm.parent.mmd_type == 'ROOT':
            yield arm.parent, 'display'
    for mesh in args.get('morph_meshes', (args.get('mesh'),)):
        if mesh and mesh.data.shape_keys:
            yield mesh.data.shape_keys, 'face'
    obj = args.get('camera')
    if obj and MMDCamera.isMMDCamera(obj):
        rig = MMDCamera(obj)
        yield rig.object(), 'camera'
        yield rig.camera(), 'distance'
    obj = args.get('lamp')
    if obj and MMDLamp.isMMDLamp(obj):
        lamp = MMDLamp(obj).lamp()
        yield lamp, 'light'
        yield lamp.data, 'color'


def _usable(kind, curve):
    if curve.mute or (curve.group and curve.group.mute):
        return False
    path = curve.data_path
    if kind == 'pose':
        return path.startswith('pose.bones[') and path.rsplit('.', 1)[-1] in {
            'location', 'rotation_quaternion', 'rotation_euler', 'rotation_axis_angle', 'mmd_ik_toggle'}
    if kind == 'face':
        return path.startswith('key_blocks[') and path.endswith('].value')
    if kind == 'display':
        return path == 'mmd_root.show_meshes'
    if kind == 'camera':
        return path in {'location', 'rotation_euler', 'mmd_camera.angle', 'mmd_camera.is_perspective'}
    if kind == 'distance':
        return path == 'location' and curve.array_index == 1
    return path == ('color' if kind == 'color' else 'location')


def _clips(strips):
    for strip in strips:
        if strip.mute:
            continue
        if strip.type == 'META':
            yield from _clips(strip.strips)
        elif strip.action:
            yield strip.action


def _plan(owner, kind):
    ad = owner.animation_data
    if not ad or not ad.use_nla or not ad.nla_tracks:
        return None
    solo = any(t.is_solo for t in ad.nla_tracks)
    paths = {}
    end = -math.inf

    def include(action, until=None):
        nonlocal end
        for curve in action.fcurves:
            if not _usable(kind, curve):
                continue
            if not (curve.keyframe_points or curve.sampled_points or curve.modifiers):
                continue
            paths.setdefault(curve.data_path, set()).add(curve.array_index)
            end = max(end, until if until is not None else curve.range()[1])

    for track in ad.nla_tracks:
        if track.mute or (solo and not track.is_solo):
            continue
        for strip in track.strips:
            for action in _clips((strip,)):
                include(action, strip.frame_end)
    if not paths and not solo:
        return None  # Leave ordinary editable curves and their Beziers intact.
    if ad.action and not solo:
        include(ad.action)
    return paths, end


def _curve(action, kind, path, index, start, samples):
    # VMD facial weights are linear. Retain ends of holds, not a key per frame.
    if kind == 'face':
        ids = np.asarray(compact(samples.tolist(), set()), dtype=np.int32)
    elif path.endswith(('.show_meshes', '.mmd_ik_toggle', '.is_perspective')):
        ids = np.r_[0, np.flatnonzero(np.diff(samples)) + 1]
    elif samples.min() == samples.max():
        ids = np.array([0, len(samples)-1]) if len(samples) > 1 else np.array([0])
    else:
        ids = np.arange(len(samples))
    curve = action.fcurves.new(path, index=index)
    points = curve.keyframe_points
    points.add(len(ids))
    coords = np.column_stack((ids + start, samples[ids])).astype(np.float32)
    points.foreach_set('co', coords.ravel())
    mode = 'CONSTANT' if path.endswith(('.show_meshes', '.mmd_ik_toggle', '.is_perspective')) else 'LINEAR'
    enum = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items[mode].value
    points.foreach_set('interpolation', np.full(len(ids), enum, dtype=np.int32))
    curve.update()


@contextmanager
def evaluated_actions(scene, args, first, last):
    """Map only affected owners to unbound, temporary Actions in scene time."""
    sampled = {}
    work = []
    total = 0
    frame, subframe = scene.frame_current, scene.frame_subframe
    try:
        for owner, kind in dict(_owners(args)).items():
            plan = _plan(owner, kind)
            if plan is None:
                continue
            paths, end = plan
            if not paths:
                sampled[owner] = None
                continue
            size = max(1, min(math.ceil(end), last) - first + 1)
            total += size * sum(map(len, paths.values()))
            if total > 32_000_000:
                raise ValueError('NLA 动作过长，请缩小导出帧范围。')
            action = bpy.data.actions.new('MMD VMD temporary NLA')
            sampled[owner] = action
            for path, indexes in paths.items():
                arrays = [(i, np.empty(size, dtype=np.float32)) for i in sorted(indexes)]
                work.append((owner, kind, path, arrays, size))
        if work:
            try:
                for offset in range(max(item[-1] for item in work)):
                    scene.frame_set(first + offset)
                    for owner, _, path, arrays, size in work:
                        if offset >= size:
                            continue
                        try:
                            value = owner.path_resolve(path)
                            for index, samples in arrays:
                                samples[offset] = value if isinstance(value, (int, float)) else value[index]
                        except (ValueError, KeyError, IndexError, TypeError) as exc:
                            raise ValueError('无法读取 NLA 动画通道：' + path) from exc
            finally:
                scene.frame_set(frame, subframe=subframe)
            for owner, kind, path, arrays, _ in work:
                for index, samples in arrays:
                    _curve(sampled[owner], kind, path, index, first, samples)
        yield sampled
    finally:
        for action in sampled.values():
            if action is not None:
                bpy.data.actions.remove(action, do_unlink=False)
