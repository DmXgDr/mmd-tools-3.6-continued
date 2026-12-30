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


def active_tracks(ad):
    """Match the NLA stack Blender actually evaluates, including solo mode."""
    if not ad or not ad.use_nla:
        return [], False
    tracks = list(ad.nla_tracks)
    solo = any(track.is_solo for track in tracks)
    return [t for t in tracks if not t.mute and (not solo or t.is_solo)], solo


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
                    points = curve.keyframe_points or curve.sampled_points
                    if not points and not curve.modifiers:
                        continue
                    channel = result[curve.data_path]
                    if end_only:
                        # FCURVE.range() reads the bounds of both keyed and
                        # sampled curves. Do not copy millions of XY pairs to
                        # Python just to keep the last X value of each curve.
                        if strip_end is not None:
                            channel.add(strip_end)
                        elif points:
                            channel.add(curve.range()[1])
                        continue
                    if len(points) >= 32:
                        coords = array('f', [0]) * (len(points) * 2)
                        points.foreach_get('co', coords)
                        times = coords[::2]
                    else:
                        times = [p.co.x for p in points]
                    channel.update(timeline(times))
    tracks, solo = active_tracks(ad)
    if not solo:
        collect(ad.action, lambda keys: keys)
    for track in tracks:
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


def _direct_snapshot(scene, root, arm, bones, shapes, ik, visibility, times, linear, pack_bone):
    """Read raw local channels in the export helper, never evaluated pose matrices.

    Do not approximate a dependency graph: NLA, drivers of exported values,
    modifiers, changing rotation modes etc. use the original sampler. Validate
    all exported values at several frames before writing even one record.
    """
    def unsupported(why):
        print('QuickVMD: scene sampler:', why, flush=True)
        return None

    if not bones or len(times) < 10 or len(times) > 36000:
        return None
    if scene.render.frame_map_old != scene.render.frame_map_new or scene.is_nla_tweakmode:
        return unsupported('scene clock')
    if any(b.rotation_mode != 'QUATERNION' for b, *_ in bones):
        return unsupported('non-quaternion pose')
    paths = defaultdict(set)
    rows = []
    for b, name, track, converter in bones:
        loc, rot = b.path_from_id('location'), b.path_from_id('rotation_quaternion')
        paths[arm].update((loc, rot, b.path_from_id('rotation_mode')))
        rows.append((b, loc, rot, name, track, converter))
    faces = [(b, b.path_from_id('value'), data) for b, _, data in shapes]
    for b, path, _ in faces:
        paths[b.id_data].add(path)
    toggles = [(b, b.path_from_id('mmd_ik_toggle'), name) for b, name in ik]
    paths[arm].update(path for _, path, _ in toggles)
    paths[root].add(visibility)
    curves = {}
    for owner, wanted in paths.items():
        ad = owner.animation_data
        if not ad:
            continue
        if (ad.use_tweak_mode or any(active_tracks(ad)) or ad.action_blend_type != 'REPLACE'
                or ad.action_influence != 1 or ad.action_extrapolation != 'HOLD'):
            return unsupported('layered animation')
        if any(c.data_path in wanted or c.data_path.endswith(('.slider_min', '.slider_max'))
               for c in ad.drivers):
            return unsupported('driver')
        if not ad.action:
            continue
        for c in ad.action.fcurves:
            path = c.data_path
            if path.endswith(('.slider_min', '.slider_max', '.rotation_mode')):
                return unsupported('animated settings')
            if path not in wanted or c.mute or (c.group and c.group.mute):
                continue
            key = owner, path, c.array_index
            if key in curves or c.modifiers or not c.is_valid or not c.keyframe_points or c.sampled_points:
                return unsupported('complex channel')
            curves[key] = c.evaluate

    def value(owner, path, index, fallback, t):
        evaluate = curves.get((owner, path, index))
        return evaluate(t) if evaluate else fallback

    def face_value(b, path, t):
        v = value(b.id_data, path, 0, b.value, t)
        return min(b.slider_max, max(b.slider_min, v))

    def state(t):
        show = value(root, visibility, 0, root.mmd_root.show_meshes, t) >= .5
        flags = [(name, value(arm, path, 0, b.mmd_ik_toggle, t) >= .5) for b, path, name in toggles]
        return show, flags

    for t in sorted({times[0],times[len(times)//3],times[-1]}):
        scene.frame_set(math.floor(t), subframe=t-math.floor(t))
        for b, loc, rot, *_ in rows:
            for path, vector in ((loc,b.location),(rot,b.rotation_quaternion)):
                if any(v != value(arm, path, i, v, t) for i,v in enumerate(vector)):
                    return unsupported('bone check')
        if any(b.value != face_value(b, path, t) for b, path, _ in faces):
            return unsupported('morph check')
        if state(t) != (root.mmd_root.show_meshes, [(name,bool(b.mmd_ik_toggle)) for b,name in ik]):
            return unsupported('display check')

    # Keep only one bone's seven float channels in memory. Blender evaluates
    # its own exact F-Curve interpolation (including Bezier handles).
    def samples(path, vector):
        for i, default in enumerate(vector):
            evaluate = curves.get((arm, path, i))
            yield map(evaluate, times) if evaluate else (default,)*len(times)

    for b, loc, rot, name, track, converter in rows:
        stream = zip(*samples(loc,b.location), *samples(rot,b.rotation_quaternion))
        for sample, (x,y,z,w,i,j,k) in enumerate(stream):
            pos = converter.convert_location((x,y,z))
            q = converter.convert_rotation((i,j,k,w))
            track.extend(pack_bone(name, sample, *pos, q.x, q.y, q.z, q.w, linear))
    for b, path, data in faces:
        data.extend(face_value(b, path, t) for t in times)
    print('QuickVMD: direct snapshot',len(bones),len(times),flush=True)
    return [state(t) for t in times]


def static_ik_off(arm, paths=None):
    """Only unanimated IK targets. Scrubbing a keyed switch is not an edit."""
    if not arm or not arm.pose:
        return ()
    targets = {constraint.subtarget for owner in arm.pose.bones
               for constraint in owner.constraints
               if constraint.type == 'IK' and constraint.target == arm and constraint.subtarget}
    off = [p for name in targets if (p := arm.pose.bones.get(name)) is not None
           and not getattr(p, 'is_mmd_shadow_bone', False)
           and not getattr(p, 'mmd_ik_toggle', True)]
    if not off:
        return ()
    if paths is None:
        paths = channels(arm, end_only=True)
    return tuple(sorted(p.name for p in off if p.path_from_id('mmd_ik_toggle') not in paths))


def export(context, root, path, origin, rate, scale, action_fps=None, *, include_morphs=True, direct=False):
    rig = Model(root)
    arm = rig.armature()
    scene = context.scene
    # An imported action can explicitly use 30-frame spacing in a 60 fps
    # scene, or the reverse. Undo that spacing before sending edits to MMD.
    scene_fps = action_fps or scene.render.fps/scene.render.fps_base
    arm_paths = channels(arm, end_only=True)
    visibility = 'mmd_root.show_meshes'
    root_paths = channels(root, only=visibility)
    bone_tracks = _PackedBoneAnimation()
    bones, ik, shapes = [], [], []
    static_off = static_ik_off(arm, arm_paths)
    # A deleted bone, keyed scale or custom ID property cannot be encoded in
    # a VMD. Only let channels that we actually serialize extend this bake.
    ends = list(root_paths.get(visibility, ()))
    for bone in arm.pose.bones:
        if bone.is_mmd_shadow_bone:
            continue
        name = bone.mmd_bone.name_j or bone.name
        rotation = {'QUATERNION':'rotation_quaternion', 'AXIS_ANGLE':'rotation_axis_angle'}.get(bone.rotation_mode, 'rotation_euler')
        paths = [bone.path_from_id(p) for p in ('location', rotation)]
        if any(p in arm_paths for p in paths):
            for p in paths:
                ends.extend(arm_paths.get(p, ()))
            track = bone_tracks.setdefault(name, bytearray())
            bones.append((bone, _toShiftJisBytes(name), track, BoneConverter(bone, 1/scale, invert=True)))
        ik_path = bone.path_from_id('mmd_ik_toggle')
        if ik_path in arm_paths:
            ends.extend(arm_paths[ik_path])
        if ik_path in arm_paths or bone.name in static_off:
            ik.append((bone, name))
    meshes = list(rig.meshes()) if include_morphs else []
    controller = rig.morph_slider.placeholder(binded=True) if include_morphs else None
    excluded = rig.morph_slider.vmd_blocked_keys(meshes, controller) if include_morphs else {}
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
    # Sampling only changes loses authored, same-value display frames on rebake.
    display_keys = {math.ceil((t-origin)*rate/scene_fps-1e-7)
                    for t in root_paths.get(visibility, ())}
    previous_state = None
    frame, sub = scene.frame_current, scene.frame_subframe
    try:
        states = None
        if (direct and 9 <= last < 36000 and scene_fps/rate in (.5,1.,2.)
                and origin*2 == int(origin*2)):
            times = [origin + sample*scene_fps/rate for sample in range(last+1)]
            try:
                states = _direct_snapshot(scene, root, arm, bones, shapes, ik, visibility, times, linear, pack_bone)
            except (AttributeError, TypeError, RuntimeError, ValueError, OverflowError, struct.error) as exc:
                # Do not append the scene pass to an incomplete fast pass.
                print('QuickVMD: use scene sampler:', type(exc).__name__, flush=True)
                for track in bone_tracks.values():
                    track.clear()
                for _, _, weights in shapes:
                    weights.clear()
        for sample in range(last+1):
            if states is not None:
                state = states[sample]
            else:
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
