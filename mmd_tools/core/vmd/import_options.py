"""Blender 3.6 import-only timing and selected-model reset helpers."""
import math
from bisect import bisect_right
from struct import Struct
import bpy
import numpy as np
from mathutils import Matrix, Euler
from ..model import Model


_FLOAT32 = Struct('=f')


def _key_time(frame):
    # RNA stores key coordinates as float32, including fractional NLA origins.
    return _FLOAT32.unpack(_FLOAT32.pack(frame))[0]


def selected_model_roots(context):
    return [obj for obj in context.selected_objects
            if getattr(obj, 'mmd_type', None) == 'ROOT' and Model.findRoot(obj) == obj]


def _camera_delta(a, b):
    position = math.sqrt(sum((x-y)**2 for x, y in zip(a.location, b.location)))
    qa, qb = Euler(a.rotation, 'YXZ').to_quaternion(), Euler(b.rotation, 'YXZ').to_quaternion()
    angle = qa.rotation_difference(qb).angle
    angle = math.degrees(min(angle, 2*math.pi-angle))
    return position, angle, abs(a.distance-b.distance), abs(a.angle-b.angle)


def camera_cut_frames(frames):
    """Isolated one-frame pairs: close the gap; key clusters: clear jumps.

    VMD has no baked/cut flag. Three or more consecutive keys may contain
    motion anchors before/after a cut; even a short four-key cluster must not
    be treated as three cuts. Such clusters require both an absolute jump and
    >=5x neighboring speed. Keep the same check for mostly baked files (>=80%
    one-frame gaps, at least 8 keys, no gap greater than 2). Only isolated
    two-key pairs outside those files retain the sparse-camera gap rule.
    Perspective switches are discrete. Source units make this scale independent.
    """
    frames = sorted(frames, key=lambda key: key.frame_number)
    gaps = [b.frame_number-a.frame_number for a, b in zip(frames, frames[1:])]
    deltas = [_camera_delta(a, b) for a, b in zip(frames, frames[1:])]
    dense = set()
    if (len(frames) >= 8 and max(gaps) <= 2
            and sum(gap == 1 for gap in gaps) >= .8*len(gaps)):
        dense.update(range(len(gaps)))
    start = 0
    for end in range(len(gaps)+1):
        if end == len(gaps) or gaps[end] != 1:
            if end-start >= 2:
                dense.update(range(start, end))
            start = end+1
    result = set()
    for i, (a, b) in enumerate(zip(frames, frames[1:])):
        if gaps[i] != 1:
            continue
        if i not in dense or a.persp != b.persp:
            result.add(b.frame_number)
            continue
        for channel, threshold in enumerate((10.0, 15.0, 10.0, 10.0)):
            speed = max((deltas[j][channel]/gaps[j] for j in (i-1, i+1)
                         if 0 <= j < len(gaps) and gaps[j] > 0), default=0.0)
            if deltas[i][channel] >= max(threshold, 5.0*speed):
                result.add(b.frame_number)
                break
    return result


def _restore_cut_samples(curve, holds):
    """Use a neighboring baked pose at identified 60 Hz cut samples only."""
    points = curve.keyframe_points
    # A 60 Hz bake may have thousands of keys and only a few cut pairs.
    # Fetch the same float32 abscissae without building an RNA object per key.
    if len(points) >= 32:
        coords = np.empty((len(points), 2), dtype=np.float32)
        points.foreach_get('co', coords.ravel())
        times = coords[:, 0].tolist()
    else:
        times = [key.co.x for key in points]
    if not times:
        return
    indexed = {t: i for i, t in enumerate(times)}
    inserts, replace = {}, {}
    for middle, anchor in holds.items():
        start, end = _key_time(middle - 1), _key_time(middle + 1)
        middle, anchor = _key_time(middle), _key_time(anchor)
        if times[0] > start or times[-1] < end:
            continue
        value = curve.evaluate(anchor)
        if curve.evaluate(middle) == value:
            continue
        # Reduced bridge tracks sometimes omit a boundary. A linear/constant
        # segment can be split exactly. Leave an ambiguous reduced Bezier
        # alone if restoring one tick would change its wider trajectory.
        missing = [t for t in (start, end) if t not in indexed]
        modes = {t: points[bisect_right(times, t) - 1].interpolation for t in missing}
        if any(mode not in {'CONSTANT', 'LINEAR'} for mode in modes.values()):
            continue
        for t, mode in modes.items():
            inserts[t] = curve.evaluate(t), mode
        if middle not in indexed:
            inserts[middle] = value, 'LINEAR'
        replace[middle] = start, value
    if not replace:
        return
    for t, (value, mode) in sorted(inserts.items()):
        points.insert(t, value, options={'FAST'}).interpolation = mode
    # Only insertion can change the indices. Never keep a key reference
    # across an insertion. For complete tracks, reuse the original indices.
    if inserts:
        indexed = {key.co.x: i for i, key in enumerate(points)}
    interpolation = 'CONSTANT' if curve.data_path.endswith('.mmd_ik_toggle') else 'LINEAR'
    for middle, (start, value) in replace.items():
        key = points[indexed[middle]]
        key.co.y = value
        key.interpolation = interpolation
        points[indexed[start]].interpolation = interpolation
    curve.update()


def retime_action_60fps(action, cut_frames=(), curve_cut_frames=None, curve_sample_holds=None, scaled_curves=(), preserved=()):
    """Scale a newly imported action about frame zero, then close cut gaps.

    Handle coordinates follow exactly the same affine transform as each key.
    Existing/shared actions and drivers are never retimed here. Body and morph
    cuts are scoped by RNA path; the camera's shared cut-frame set is unchanged.
    """
    cuts = set(cut_frames)
    for curve in action.fcurves:
        if curve in preserved:
            continue
        if curve in scaled_curves:
            curve.update()
            continue
        scoped_cuts = curve_cut_frames.get(curve.data_path, cuts) if curve_cut_frames else cuts
        points = curve.keyframe_points
        bulk = len(points) >= 32
        if bulk:
            coords = [np.empty((len(points), 2), dtype=np.float32) for _ in range(3)]
            properties = ('co', 'handle_left', 'handle_right')
            for prop, values in zip(properties, coords):
                points.foreach_get(prop, values.ravel())
            original = coords[0][:, 0]
        else:
            original = [key.co.x for key in points]
        holds = dict(curve_sample_holds.get(curve.data_path, {})) if curve_sample_holds else {}
        if scoped_cuts and curve_cut_frames:
            # A native bridge bake can contain an explicit in-between pose.
            # Keep the endpoint in place and replace just the middle sample.
            existing = set(original.tolist() if bulk else original)
            discrete = curve.data_path.endswith('.mmd_ik_toggle')
            dense = {frame for frame in scoped_cuts
                     if (_key_time(frame - .5) in existing and _key_time(frame) in existing)
                     or (_key_time(frame) not in existing and not discrete)}
            holds.update({frame - .5: frame for frame in dense})
            scoped_cuts = {_key_time(frame) for frame in scoped_cuts - dense}
        if bulk:
            moved = np.isin(original, tuple(scoped_cuts)) if scoped_cuts else None
            for prop, values in zip(properties, coords):
                values[:, 0] *= 2
                if moved is not None:
                    values[moved, 0] -= 1
                points.foreach_set(prop, values.ravel())
        else:
            for key, frame in zip(points, original):
                shift = -1.0 if frame in scoped_cuts else 0.0
                co, left, right = key.co.copy(), key.handle_left.copy(), key.handle_right.copy()
                co.x = co.x*2.0 + shift
                left.x = left.x*2.0 + shift
                right.x = right.x*2.0 + shift
                key.co = co
                key.handle_left = left
                key.handle_right = right
        curve.update()
        if holds:
            _restore_cut_samples(curve, {2 * middle: 2 * anchor for middle, anchor in holds.items()})


def _actions(owner):
    animation = owner.animation_data
    if not animation:
        return []
    result = [animation.action] if animation.action else []
    for track in animation.nla_tracks:
        for strip in track.strips:
            if strip.action:
                result.append(strip.action)
    return result


def _remove_channels(owner, predicate, *, clear_pose=False):
    """Detach just the requested channels, copying actions to protect other users."""
    animation = owner.animation_data
    if not animation:
        return set()
    copies = {}
    retired = set()
    def without(action):
        if not action or not any(predicate(fc) for fc in action.fcurves):
            return action
        retired.add(action)
        if action.as_pointer() not in copies:
            if all(predicate(fc) for fc in action.fcurves):
                copies[action.as_pointer()] = None
            else:
                copy = action.copy()
                for fc in list(copy.fcurves):
                    if predicate(fc):
                        copy.fcurves.remove(fc)
                if clear_pose:
                    from ..bake_sources import clear_source
                    clear_source(copy)
                copies[action.as_pointer()] = copy
        return copies[action.as_pointer()]
    animation.action = without(animation.action)
    for track in list(animation.nla_tracks):
        for strip in list(track.strips):
            cleaned = without(strip.action)
            if strip.action and cleaned is None:
                from .import_transaction import current_transaction
                transaction = current_transaction()
                if transaction is not None:
                    transaction.defer_strip_removal(owner, track, strip)
                else:
                    track.strips.remove(strip)
            elif cleaned != strip.action:
                strip.action = cleaned
        if not track.strips:
            from .import_transaction import current_transaction
            transaction = current_transaction()
            if transaction is None:
                animation.nla_tracks.remove(track)
            else:
                transaction.pending_empty_tracks.append((owner, track))
    return retired


def remove_unused_replaced_actions(actions):
    """Delete only Actions retired by this successful import, never other orphans.

    Shared/NLA users, explicit fake-user/asset saves and linked data are kept.
    Defer deletion until the batch succeeds so a failed import retains recovery
    data. do_unlink=False is a final safeguard against affecting another user.
    """
    from .import_transaction import current_transaction
    transaction = current_transaction()
    if transaction is not None:
        transaction.retired_actions.update(actions)
        return []
    removed = []
    for action in actions:
        if (action.users == 0 and not action.use_fake_user
                and action.asset_data is None and action.library is None
                and action.override_library is None):
            removed.append(action.name)
            bpy.data.actions.remove(action, do_unlink=False)
    return removed


def _nested_dispatch():
    # Blender 3.6's own ops.py uses this dispatcher under the public wrapper.
    # Only nested operators inside an active import can defer the wrapper's
    # per-command view-layer refresh. No global override or change to undo.
    if bpy.app.version[:2] == (3, 6):
        try:
            from bpy.ops import _op_call
            if callable(_op_call):
                return _op_call
        except (AttributeError, ImportError):
            pass
    return None


def can_group_pose_reset(context, armature):
    """Intermediate refreshes are only redundant for a simple local pose."""
    if (_nested_dispatch() is None or context.mode != 'OBJECT' or armature.mode != 'OBJECT'
            or armature.library or armature.override_library or armature.hide_select
            or not armature.visible_get(view_layer=context.view_layer)):
        return False
    if any(ob.mode == 'POSE' for ob in context.view_layer.objects if ob.type == 'ARMATURE'):
        return False
    ad = armature.animation_data
    if ad:
        if ad.nla_tracks or getattr(ad, 'use_tweak_mode', False):
            return False
        if ad.action and any(not fc.data_path.startswith('pose.bones[') for fc in ad.action.fcurves):
            return False
        # Constraint limits do not key the underlying pose; driven pose
        # transforms or animated object-level properties require the barriers.
        if any('.constraints[' not in fc.data_path for fc in ad.drivers):
            return False
    return True


def _reset_pose(context, armature, *, group=False):
    """Reset existing pose without generating new keys as a side effect.

    Blender 3.6's native clear-transform operator also runs the automatic
    keying-set callbacks when Auto Keying is enabled. Besides recreating the
    animation being cleared, that path can crash with Python worker threads
    active in other add-ons. Keep both native reset operations, but suspend
    Auto Keying for this internal reset and always restore the user's setting.
    """
    if armature is None:
        return set()
    settings = context.scene.tool_settings
    previous_auto_key = settings.use_keyframe_insert_auto
    try:
        settings.use_keyframe_insert_auto = False
        return _reset_pose_without_autokey(context, armature, group=group)
    finally:
        settings.use_keyframe_insert_auto = previous_auto_key


def _reset_pose_without_autokey(context, armature, *, group=False):
    if armature is None:
        return set()
    retired = _remove_channels(armature, lambda fc: fc.data_path.startswith('pose.bones['), clear_pose=True)
    mode = armature.mode
    active = context.view_layer.objects.active
    selected = list(context.selected_objects)
    object_hidden = (armature.hide_viewport, armature.hide_get(), armature.hide_select)
    states = [(bone, bone.select, bone.hide, bone.hide_select) for bone in armature.data.bones]
    layers = tuple(armature.data.layers)
    try:
        for obj in selected:
            obj.select_set(False)
        armature.hide_viewport = armature.hide_select = False
        armature.hide_set(False)
        armature.select_set(True)
        context.view_layer.objects.active = armature
        for bone, *_ in states:
            bone.select = True
            bone.hide = bone.hide_select = False
        armature.data.layers = [True]*32
        with context.temp_override(object=armature, active_object=armature, pose_object=armature,
                                   selected_objects=[armature], selected_editable_objects=[armature]):
            nested = _nested_dispatch() if group else None

            def invoke(operator, **properties):
                if nested is None:
                    return operator(**properties)
                # Same mode changes, native clear commands and tool settings.
                # transforms_clear requests an evaluated depsgraph itself.
                return nested(operator.idname_py(), None, properties)

            if armature.mode != 'POSE':
                invoke(bpy.ops.object.mode_set, mode='POSE')
            invoke(bpy.ops.pose.transforms_clear)
            invoke(bpy.ops.pose.user_transforms_clear, only_selected=False)
            identity = Matrix.Identity(4)
            for bone in armature.pose.bones:
                bone.matrix_basis = identity
            if armature.mode != mode:
                invoke(bpy.ops.object.mode_set, mode=mode)
    finally:
        if armature.mode != mode:
            with context.temp_override(object=armature, active_object=armature):
                bpy.ops.object.mode_set(mode=mode)
        armature.data.layers = layers
        for bone, bone_selected, hidden, hide_select in states:
            bone.select, bone.hide, bone.hide_select = bone_selected, hidden, hide_select
        armature.select_set(False)
        for obj in selected:
            obj.select_set(True)
        context.view_layer.objects.active = active
        armature.hide_viewport, hidden, armature.hide_select = object_hidden
        armature.hide_set(hidden)
    return retired


def clear_armature_motion(context, armature, *, group=False):
    """Reset just the selected armature, leaving model morphs untouched."""
    retired = _reset_pose(context, armature, group=group)
    if not group:
        context.view_layer.update()
    return retired


def clear_model_motion(context, root, *, bones=True, group=False):
    rig = Model(root)
    meshes = list(rig.meshes())
    placeholder = rig.morph_slider.placeholder()
    if placeholder is not None:
        meshes.append(placeholder)
    # A linked mesh may also be used by an unselected character. Isolate the
    # selected model's mesh/Key datablock before touching its animation or values.
    members = set(meshes)
    copies = {}
    for mesh in meshes:
        data = mesh.data
        if data.users > 1 and any(obj.type == 'MESH' and obj.data == data and obj not in members
                                 for obj in bpy.data.objects):
            if data.as_pointer() not in copies:
                copies[data.as_pointer()] = data.copy()
            mesh.data = copies[data.as_pointer()]
    seen = set()
    retired = set()
    # Drivers are deliberately excluded: the morph binding remains intact.
    for mesh in meshes:
        keys = mesh.data.shape_keys
        if keys is None or keys.as_pointer() in seen:
            continue
        seen.add(keys.as_pointer())
        paths = {fc.data_path for action in _actions(keys) for fc in action.fcurves
                 if len(fc.keyframe_points) or len(fc.sampled_points)}
        keyed = [key for key in keys.key_blocks if key.path_from_id('value') in paths]
        keyed_paths = {key.path_from_id('value') for key in keyed}
        retired.update(_remove_channels(keys, lambda fc: fc.data_path in keyed_paths))
        for key in keyed:
            key.value = 0.0
    if bones:
        retired.update(_reset_pose(context, rig.armature()))
    if not group:
        context.view_layer.update()
    return retired
