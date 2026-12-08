"""Sample edited local animation channels, including NLA, on a temporary VMD clock."""
import math
import struct
from array import array
from collections import defaultdict
from mathutils import Quaternion
from . import File, Header, ShapeKeyAnimation, ShapeKeyFrameKey, PropertyAnimation, PropertyFrameKey, _toShiftJisBytes
from .importer import BoneConverter
from ..model import Model


class _PackedBoneAnimation(dict):
    """Collect dense evaluated bone keys directly in their VMD wire format."""
    record = struct.Struct('<15sI3f4f64s')
    linear = bytes(([20] * 8 + [107] * 8) * 4)

    def save(self, stream):
        count = sum(len(track) for track in self.values()) // self.record.size
        stream.write(struct.pack('<I', count))
        for track in self.values():
            stream.write(track)


def channels(owner, *, end_only=False, only=None):
    """Collect paths and authored times; dense bone samples need only their end."""
    result = defaultdict(set)
    ad = owner.animation_data
    if not ad:
        return result
    def collect(action, timeline, strip_end=None):
        if action:
            for curve in action.fcurves:
                if only is not None and curve.data_path != only:
                    continue
                if not curve.mute and not (curve.group and curve.group.mute):
                    channel = result[curve.data_path]
                    if end_only and strip_end is not None:
                        # strip_times includes the strip's whole span, even for
                        # repeated, reversed or empty action curves.
                        channel.add(strip_end)
                        continue
                    points = curve.keyframe_points or curve.sampled_points
                    if len(points) >= 32:
                        coords = array('f', [0]) * (len(points) * 2)
                        points.foreach_get('co', coords)
                        times = coords[::2]
                    else:
                        times = [p.co.x for p in points]
                    if end_only:
                        if times:
                            channel.add(max(times))
                    else:
                        channel.update(timeline(times))
    collect(ad.action, lambda keys: keys)
    tracks = [t for t in ad.nla_tracks if not t.mute] if ad.use_nla else []
    for track in tracks:
        if any(t.is_solo for t in tracks) and not track.is_solo:
            continue
        for strip in track.strips:
            if strip.mute or not strip.action:
                continue
            def strip_times(keys):
                yield strip.frame_start
                yield strip.frame_end
                length = strip.action_frame_end - strip.action_frame_start
                for rep in range(math.ceil(strip.repeat)):
                    for k in keys:
                        delta = strip.action_frame_end-k if strip.use_reverse else k-strip.action_frame_start
                        t = strip.frame_start + (delta+rep*length)*strip.scale
                        if strip.frame_start <= t <= strip.frame_end:
                            yield t
            collect(strip.action, strip_times, strip.frame_end)
    return result


def compact(weights, protected):
    """Keep authored keys and slope breaks, including both sides of a hold."""
    if not weights:
        return []
    result = [0]
    low, high = -math.inf, math.inf
    for i in range(1, len(weights)):
        anchor = result[-1]
        slope = (weights[i]-weights[anchor])/(i-anchor)
        if i > anchor+1 and (i-1 in protected or not low <= slope <= high):
            result.append(i-1)
            anchor = i-1
            low, high = -math.inf, math.inf
            slope = weights[i]-weights[anchor]
        tol = 5e-7/(i-anchor)
        low, high = max(low, slope-tol), min(high, slope+tol)
    if len(weights)>1 and (len(weights)-1 in protected or weights[-1]!=weights[result[-1]] or not low<=0<=high):
        result.append(len(weights)-1)
    return result


def export(context, root, path, origin, rate, scale, action_fps=None):
    rig = Model(root)
    arm = rig.armature()
    scene = context.scene
    # An imported action can explicitly use 30-frame spacing in a 60 fps
    # scene, or the reverse. Undo that spacing before sending edits to MMD.
    scene_fps = action_fps or scene.render.fps/scene.render.fps_base
    arm_paths = channels(arm, end_only=True)
    root_paths = channels(root, end_only=True)
    bone_tracks = _PackedBoneAnimation()
    bones, ik, shapes = [], [], []
    ends = [t for paths in (arm_paths, root_paths) for times in paths.values() for t in times]
    for bone in arm.pose.bones:
        if bone.is_mmd_shadow_bone:
            continue
        name = bone.mmd_bone.name_j or bone.name
        if any(bone.path_from_id(p) in arm_paths for p in ('location','rotation_euler','rotation_quaternion','rotation_axis_angle')):
            track = bone_tracks.setdefault(name, bytearray())
            bones.append((bone, _toShiftJisBytes(name), track, BoneConverter(bone, 1/scale, invert=True)))
        if bone.path_from_id('mmd_ik_toggle') in arm_paths:
            ik.append((bone, name))
    meshes = list(rig.meshes())
    controller = rig.morph_slider.placeholder(binded=True)
    excluded = rig.morph_slider.vmd_blocked_keys(meshes, controller)
    seen = set()
    for mesh in ([controller] if controller else []) + meshes:
        keys = mesh.data.shape_keys
        if not keys or keys in seen:
            continue
        seen.add(keys)
        paths = channels(keys)
        for block in keys.key_blocks:
            keypath = block.path_from_id('value')
            if keypath in paths and block.name not in excluded.get(mesh, ()):
                ends.extend(paths[keypath])
                protected = {round((t-origin)*rate/scene_fps) for t in paths[keypath]}
                shapes.append((block, protected, []))
    if not (bones or shapes or ik or 'mmd_root.show_meshes' in root_paths):
        raise ValueError('当前角色没有可导出的动作关键帧')
    last = max(0, math.ceil((max(ends, default=origin)-origin)*rate/scene_fps-1e-7))
    doc = File()
    doc.header = Header()
    doc.header.model_name = root.mmd_root.name or root.name
    doc.boneAnimation, doc.shapeKeyAnimation, doc.propertyAnimation = bone_tracks, ShapeKeyAnimation(), PropertyAnimation()
    pack_bone = bone_tracks.record.pack
    linear = bone_tracks.linear
    visibility = 'mmd_root.show_meshes'
    # Sampling only changes loses authored, same-value display frames on rebake.
    display_keys = {math.ceil((t-origin)*rate/scene_fps-1e-7)
                    for t in channels(root, only=visibility).get(visibility, ())}
    previous_state = None
    frame, sub = scene.frame_current, scene.frame_subframe
    try:
        for sample in range(last+1):
            t = origin + sample*scene_fps/rate
            scene.frame_set(math.floor(t), subframe=t-math.floor(t))
            for bone, name, track, converter in bones:
                loc = converter.convert_location(bone.location)
                if bone.rotation_mode == 'QUATERNION':
                    q = bone.rotation_quaternion
                elif bone.rotation_mode == 'AXIS_ANGLE':
                    angle, *axis = bone.rotation_axis_angle
                    q = Quaternion(axis, angle)
                else:
                    q = bone.rotation_euler.to_quaternion()
                q = converter.convert_rotation((q.x,q.y,q.z,q.w))
                track.extend(pack_bone(name, sample, *loc, q.x, q.y, q.z, q.w, linear))
            for block, _, weights in shapes:
                weights.append(block.value)
            state = (root.mmd_root.show_meshes, [(name,bool(b.mmd_ik_toggle)) for b,name in ik])
            if (state != previous_state or sample in display_keys) and (ik or visibility in root_paths):
                k = PropertyFrameKey()
                k.frame_number, k.visible, k.ik_states = sample, *state
                doc.propertyAnimation.append(k)
                previous_state = state
    finally:
        scene.frame_set(frame, subframe=sub)
    serialized = {}
    for block, authored, weights in shapes:
        if block.name in serialized:
            if any(abs(x-y)>1e-6 for x,y in zip(serialized[block.name],weights)):
                raise ValueError('多个网格的同名表情具有不同动画：'+block.name)
            continue
        serialized[block.name] = weights
        for t in compact(weights, authored):
            k = ShapeKeyFrameKey()
            k.frame_number, k.weight = t, weights[t]
            doc.shapeKeyAnimation[block.name].append(k)
    doc.save(filepath=str(path))
    return last
