# -*- coding: utf-8 -*-

import logging
import os
import struct
import time
from typing import Union

import bpy
import math
import numpy as np
from mathutils import Vector, Quaternion

from mmd_tools import utils
from mmd_tools.bpyutils import matmul
from mmd_tools.core import vmd
from .dense_bridge import PackedTrack
from mmd_tools.core.camera import MMDCamera
from mmd_tools.core.lamp import MMDLamp


def nla_frame_offset(scene, time_scale, nla_at=None):
    """Map the action's first margin frame to the chosen NLA insertion frame."""
    anchor = (scene.frame_current + scene.frame_subframe) * time_scale if nla_at is None else nla_at
    return anchor - time_scale


def _prepare_dense_handles(action, tracks, margin):
    """Initialize new editable keys in one Blender operation when a timeline is available."""
    if bpy.app.version[:2] != (3, 6):
        return False
    dense = [(curve, len(frames) + int(margin > 1)) for _, frames, _, curves, _ in tracks
             if len(frames) >= 16 for curve in curves]
    if sum(size for _, size in dense) < 65536:
        return False
    context = bpy.context
    # A timeline displays channels belonging to the context scene. An Action
    # or Graph Editor can be pinned to a different Action, so never use those.
    def accepts_new_action(area):
        if area.type != 'DOPESHEET_EDITOR' or area.ui_type != 'TIMELINE':
            return False
        filters = area.spaces.active.dopesheet
        return not (filters.filter_text or filters.filter_collection or filters.show_only_errors)

    windows = list(context.window_manager.windows)
    timeline = next(((win, win.screen, area) for win in windows for area in win.screen.areas
                     if accepts_new_action(area)), None)
    if timeline is None and windows:
        # A maximized viewport can hide every visible timeline. A local,
        # inactive workspace timeline also works as a 3.6 operator context.
        # Never switch a window, retype an area or use a pinned Action editor.
        active_screens = {win.screen for win in windows}
        timeline = next(((context.window or windows[0], screen, area)
                         for screen in bpy.data.screens
                         if not screen.library and not screen.is_temporary and screen not in active_screens
                         for area in screen.areas if accepts_new_action(area)), None)
    if timeline is None:
        return False
    window, screen, area = timeline
    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
    if region is None:
        return False
    # Only the new, as-yet-unassigned Action is visible in this scene. The
    # user's timeline, active object, editor settings and Actions stay intact.
    scene = bpy.data.scenes.new('MMD VMD curve import')
    owner = None
    ready = False
    try:
        owner = bpy.data.objects.new('MMD VMD curve import', None)
        scene.collection.objects.link(owner)
        layer = scene.view_layers[0]
        layer.objects.active = owner
        owner.select_set(True, view_layer=layer)
        owner.animation_data_create().action = action
        for curve, size in dense:
            curve.keyframe_points.add(size)
        first = dense[0][0].keyframe_points[0]
        left, right = first.handle_left_type, first.handle_right_type
        # The Timeline copies this filter from the context scene. Match it
        # on the temporary scene to leave the user's editor settings intact.
        scene.show_keys_from_selected_only = area.spaces.active.dopesheet.show_only_selected
        override = dict(window=window, screen=screen, area=area, region=region,
                        scene=scene, view_layer=layer, object=owner, active_object=owner)
        if bpy.ops.action.handle_type.poll(override):
            # This isolated owner and its newly allocated keys are unrelated
            # to the user's action. Do not flush their entire stage here.
            from .import_options import _nested_dispatch
            nested = _nested_dispatch()
            if nested is None:
                bpy.ops.action.handle_type(override, 'EXEC_DEFAULT', False, type='FREE')
            else:
                nested('action.handle_type', override, {'type': 'FREE'}, 'EXEC_DEFAULT', False)
        # Timeline filters can hide entire channels. If any were skipped,
        # rebuild from empty collections using the regular RNA writer.
        for curve, size in dense:
            keys = curve.keyframe_points
            if len(keys) != size or keys[0].handle_right_type != 'FREE' or keys[-1].handle_left_type != 'FREE':
                return False
            # The outer handles end up FREE on every imported curve.
            # Only the gap before the first sample keeps Blender's defaults.
            if margin > 1:
                keys[0].handle_right_type = right
                keys[1].handle_left_type = left
        ready = True
    except (RuntimeError, ValueError, TypeError):
        logging.debug('Timeline unavailable for VMD curve initialization', exc_info=True)
    finally:
        if not ready:
            for curve, _ in dense:
                curve.keyframe_points.clear()
        if owner is not None:
            bpy.data.objects.remove(owner, do_unlink=True)
        bpy.data.scenes.remove(scene)
        # The isolated owner has no pose. Some editor filters resolve paths
        # and flag its bone curves before the real armature receives them.
        for curve in action.fcurves:
            if not curve.is_valid:
                curve.is_valid = True
    return ready


def _write_regular_block(curves, samples, frames, defaults, indices, margin, scale, scratch):
    """Write one packed bone at a time. Only reuse the grid, never action data.

    Requires fresh FREE handles, a constant interpolation block and consecutive
    samples. Retain 3.6 float coordinates and the scalar writer's double math.
    """
    gap = int(margin > 1)
    n = len(frames) + gap
    controls = tuple(frames.control[i:i+16:4] for i in indices)
    grid = (n, frames.start, frames.step, margin, scale, controls)
    buffers = scratch.get(grid)
    if buffers is None:
        # Physics and motion bones usually alternate between two lengths.
        # Keep only four local grids; never grow with the number of bones.
        if len(scratch) >= 4:
            scratch.pop(next(iter(scratch)))
        enums = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items
        linear, bezier = enums['LINEAR'].value, enums['BEZIER'].value
        selected = np.asarray(controls, dtype=np.int8)
        modes = np.empty((len(curves), n), dtype=np.int8)
        data = np.empty((3, len(curves), n, 2), dtype=np.float32)
        co, left, right = data
        t = co[0, :, 0]
        t[0] = 1
        t[gap:] = (np.arange(len(frames), dtype=np.float64) + frames.start) * frames.step + margin
        t *= scale
        co[:, :, 0] = t
        start = t[gap:-1].astype(np.float64)
        step = (t[gap+1:].astype(np.float64) - start) / 127.0
        for axis, (x1, y1, x2, y2) in enumerate(selected):
            right[axis, gap:-1, 0] = start + step * x1
            left[axis, gap+1:, 0] = start + step * x2
            modes[axis, 0] = linear
            modes[axis, gap:-1] = linear if x1 == y1 and x2 == y2 else bezier
        left[:, 0, 0] = t[0] - scale
        right[:, -1, 0] = t[-1] + scale
        # Limit large per-bone allocations. Reuse the double workspace even
        # when the location axes map differently but have identical handles.
        workspace = np.empty((3, len(frames)), dtype=np.float64)
        buffers = scratch[grid] = data, modes, enums, workspace
    (co, left, right), modes, enums, workspace = buffers
    if gap:
        co[:, 0, 1] = defaults
    co[:, gap:, 1] = samples.T
    y, dy, temp = workspace[0], workspace[1, :-1], workspace[2, :-1]
    # Vector((x, y)) + Vector((width, 0)) also normalizes negative zero.
    left[:, 0, 1] = co[:, 0, 1] + np.float32(0)
    right[:, -1, 1] = co[:, -1, 1] + np.float32(0)
    for axis, curve in enumerate(curves):
        keys = curve.keyframe_points
        keys.foreach_set('co', co[axis].ravel())
        modes[axis, -1] = enums[keys[-1].interpolation].value
        keys.foreach_set('interpolation', modes[axis])
        y[:] = samples[:, axis]
        np.subtract(y[1:], y[:-1], out=dy)
        dy /= 127.0
        for handle, cp in ((right[axis, gap:-1, 1], controls[axis][1]),
                           (left[axis, gap+1:, 1], controls[axis][3])):
            np.multiply(dy, cp, out=temp)
            np.add(y[:-1], temp, out=temp)
            handle[:] = temp
        if gap:
            right[axis, 0] = keys[0].handle_right
            left[axis, 1] = keys[1].handle_left
        keys.foreach_set('handle_right', right[axis].ravel())
        keys.foreach_set('handle_left', left[axis].ravel())


def _write_bone_channels(curves, samples, keyframes, default_values, indices, margin, time_scale=1,
                         handles_ready=False):
    """Bulk RNA writes for long tracks. Keep Blender's float32 key coordinates
    and the scalar writer's double-precision arithmetic for interpolation."""
    offset = int(margin > 1)
    size = len(keyframes) + offset
    values = np.empty((size, len(curves)), dtype=np.float32)
    if offset:
        values[0] = default_values
    packed = isinstance(keyframes, PackedTrack)
    values[offset:] = samples if packed else [(*loc, *rot) for loc, rot in samples]
    times = np.empty(size, dtype=np.float32)
    if offset:
        times[0] = 1
    if packed:
        ticks = keyframes.ticks
        if ticks is None:
            ticks = np.arange(len(keyframes), dtype=np.float64) + keyframes.start
        times[offset:] = ticks.astype(np.float64, copy=False) * keyframes.step + margin
    else:
        times[offset:] = [k.frame_number + margin for k in keyframes]
    if time_scale != 1:
        times *= time_scale
    # Dense bridge tracks usually share one interpolation pattern. Broadcast
    # that one row across the whole track; authored tracks can vary by key.
    first_control = keyframes.control if packed else keyframes[1].interp
    if packed or all(key.interp is first_control for key in keyframes[1:]):
        controls = np.asarray(first_control[::4], dtype=np.int8).reshape(1, 4, 4)
    else:
        controls = np.asarray([k.interp[::4] for k in keyframes[1:]], dtype=np.int8).reshape(-1, 4, 4)
    co = np.empty((size, 2), dtype=np.float32)
    co[:, 0] = times
    interpolation_types = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items
    linear_type = interpolation_types['LINEAR'].value
    bezier_type = interpolation_types['BEZIER'].value
    # On Blender 3.6 the interpolation RNA channel uses signed bytes.
    # Matching the buffer type avoids per-key coercion in foreach_set.
    interpolations = np.empty(size, dtype=np.int8 if bpy.app.version[:2] == (3,6) else np.uint8)
    start_t = times[offset:-1].astype(np.float64)
    step_t = (times[offset+1:].astype(np.float64) - start_t) / 127.0
    interpolations[0] = linear_type
    # All rotation channels share the same interpolation values and handle times.
    axis_timing = {}
    for index in set(indices):
        cp = controls[:, index // 16, :]
        linear = (cp[:, 0] == cp[:, 1]) & (cp[:, 2] == cp[:, 3])
        axis_timing[index] = (np.where(linear, linear_type, bezier_type),
                              start_t + step_t * cp[:, 0], start_t + step_t * cp[:, 2],
                              cp[:, 1], cp[:, 3])
    for axis, curve in enumerate(curves):
        points = curve.keyframe_points
        if not handles_ready:
            points.add(size)
        co[:, 1] = values[:, axis]
        points.foreach_set('co', co.ravel())
        # Preserve Blender's defaults on the last key and on the margin segment.
        modes, right_x, left_x, right_control, left_control = axis_timing[indices[axis]]
        interpolations[offset:-1] = modes
        interpolations[-1] = interpolation_types[points[-1].interpolation].value
        points.foreach_set('interpolation', interpolations)
        # Unlike interpolation, 3.6's bulk access to handle types does not
        # invoke their setters. Use RNA setters to release the handles.
        if not handles_ready:
            iterator = iter(points)
            if offset:
                next(iterator)
            previous = next(iterator)
            for current in iterator:
                previous.handle_right_type = 'FREE'
                current.handle_left_type = 'FREE'
                previous = current
        start = values[offset:-1, axis].astype(np.float64)
        step = (values[offset+1:, axis].astype(np.float64) - start) / 127.0
        handles = np.empty_like(co)
        # All interior handles are known. Read only the endpoints that Blender
        # initialized, including the untouched side of an optional margin key.
        handles[-1] = points[-1].handle_right
        if offset:
            handles[0] = points[0].handle_right
        handles[offset:-1, 0] = right_x
        handles[offset:-1, 1] = start + step * right_control
        points.foreach_set('handle_right', handles.ravel())
        handles[0] = points[0].handle_left
        if offset:
            handles[1] = points[1].handle_left
        handles[offset+1:, 0] = left_x
        handles[offset+1:, 1] = start + step * left_control
        points.foreach_set('handle_left', handles.ravel())


class _MirrorMapper:
    def __init__(self, data_map=None):
        from mmd_tools.operators.view import FlipPose
        self.__data_map = data_map
        self.__flip_name = FlipPose.flip_name

    def get(self, name, default=None):
        return self.__data_map.get(self.__flip_name(name), None) or self.__data_map.get(name, default)

    @staticmethod
    def get_location(location):
        return (-location[0], location[1], location[2])

    @staticmethod
    def get_rotation(rotation_xyzw):
        return (rotation_xyzw[0], -rotation_xyzw[1], -rotation_xyzw[2], rotation_xyzw[3])

    @staticmethod
    def get_rotation3(rotation_xyz):
        return (rotation_xyz[0], -rotation_xyz[1], -rotation_xyz[2])


class RenamedBoneMapper:
    def __init__(self, armObj=None, rename_LR_bones=True, use_underscore=False, translator=None):
        self.__pose_bones = armObj.pose.bones if armObj else None
        self.__rename_LR_bones = rename_LR_bones
        self.__use_underscore = use_underscore
        self.__translator = translator

    def init(self, armObj):
        self.__pose_bones = armObj.pose.bones
        return self

    def get(self, bone_name, default=None):
        bl_bone_name = bone_name
        if self.__rename_LR_bones:
            bl_bone_name = utils.convertNameToLR(bl_bone_name, self.__use_underscore)
        if self.__translator:
            bl_bone_name = self.__translator.translate(bl_bone_name)
        return self.__pose_bones.get(bl_bone_name, default)


class _InterpolationHelper:
    def __init__(self, mat):
        self.__indices = indices = [0, 1, 2]
        l = sorted((-abs(mat[i][j]), i, j) for i in range(3) for j in range(3))
        _, i, j = l[0]
        if i != j:
            indices[i], indices[j] = indices[j], indices[i]
        _, i, j = next(k for k in l if k[1] != i and k[2] != j)
        if indices[i] != j:
            idx = indices.index(j)
            indices[i], indices[idx] = indices[idx], indices[i]

    def convert(self, interpolation_xyz):
        return (interpolation_xyz[i] for i in self.__indices)

class BoneConverter:
    def __init__(self, pose_bone, scale, invert=False):
        mat = pose_bone.bone.matrix_local.to_3x3()
        mat[1], mat[2] = mat[2].copy(), mat[1].copy()
        self.__mat = mat.transposed()
        self.__scale = scale
        if invert:
            self.__mat.invert()
        self.convert_interpolation = _InterpolationHelper(self.__mat).convert

    def packed_values(self, keys, prev):
        return keys.values(self.__mat, self.__scale, prev)

    def convert_location(self, location):
        return (self.__mat @ Vector(location)) * self.__scale

    def convert_rotation(self, rotation_xyzw):
        x, y, z, w = rotation_xyzw
        axis, angle = Quaternion((w, x, y, z)).to_axis_angle()
        return Quaternion(-(self.__mat @ axis), angle).normalized()

class BoneConverterPoseMode:
    def __init__(self, pose_bone, scale, invert=False):
        mat = pose_bone.matrix.to_3x3()
        mat[1], mat[2] = mat[2].copy(), mat[1].copy()
        self.__mat = mat.transposed()
        self.__scale = scale
        self.__mat_rot = pose_bone.matrix_basis.to_3x3()
        self.__mat_loc = matmul(self.__mat_rot, self.__mat)
        self.__offset = pose_bone.location.copy()
        self.convert_location = self._convert_location
        self.convert_rotation = self._convert_rotation
        if invert:
            self.__mat.invert()
            self.__mat_rot.invert()
            self.__mat_loc.invert()
            self.convert_location = self._convert_location_inverted
            self.convert_rotation = self._convert_rotation_inverted
        self.convert_interpolation = _InterpolationHelper(self.__mat_loc).convert

    def _convert_location(self, location):
        return self.__offset + (self.__mat_loc @ Vector(location)) * self.__scale

    def _convert_rotation(self, rotation_xyzw):
        x, y, z, w = rotation_xyzw
        axis, angle = Quaternion((w, x, y, z)).to_axis_angle()
        rot = Quaternion(-(self.__mat @ axis), angle)
        return (self.__mat_rot @ rot.to_matrix()).to_quaternion()

    def _convert_location_inverted(self, location):
        return matmul(self.__mat_loc, Vector(location) - self.__offset) * self.__scale

    def _convert_rotation_inverted(self, rotation_xyzw):
        rot = Quaternion()
        rot.x, rot.y, rot.z, rot.w = rotation_xyzw
        rot = matmul(self.__mat_rot, rot.to_matrix()).to_quaternion()
        return Quaternion(matmul(self.__mat, rot.axis) * -1, rot.angle).normalized()


class _FnBezier:

    __BLENDER_2_91_OR_NEWER = not (bpy.app.version < (2, 91, 0))

    @classmethod
    def from_fcurve(cls, kp0, kp1):
        p0, p1, p2, p3 = kp0.co, kp0.handle_right, kp1.handle_left, kp1.co
        if cls.__BLENDER_2_91_OR_NEWER: # the F-Curve can become near-vertical
            if p1.x > p3.x:
                t = (p3.x - p0.x) / (p1.x - p0.x)
                p1 = (1-t)*p0 + p1*t
            if p0.x > p2.x:
                t = (p3.x - p0.x) / (p3.x - p2.x)
                p2 = (1-t)*p3 + p2*t
        elif p1.x > p2.x: # legacy F-Curve correction
            t = (p3.x - p0.x) / (p1.x - p0.x + p3.x - p2.x)
            p1 = (1-t)*p0 + p1*t
            p2 = (1-t)*p3 + p2*t
        return cls(p0, p1, p2, p3)

    def __init__(self, p0, p1, p2, p3): # assuming VMD's bezier or F-Curve's bezier
        #assert(p0.x <= p1.x <= p3.x and p0.x <= p2.x <= p3.x)
        self._p0, self._p1, self._p2, self._p3 = p0, p1, p2, p3

    @property
    def points(self):
        return self._p0, self._p1, self._p2, self._p3

    def split(self, t):
        p0, p1, p2, p3 = self._p0, self._p1, self._p2, self._p3
        p01t = (1-t)*p0 + t*p1
        p12t = (1-t)*p1 + t*p2
        p23t = (1-t)*p2 + t*p3
        p012t = (1-t)*p01t + t*p12t
        p123t = (1-t)*p12t + t*p23t
        pt = (1-t)*p012t + t*p123t
        return _FnBezier(p0, p01t, p012t, pt), _FnBezier(pt, p123t, p23t, p3), pt

    def evaluate(self, t):
        p0, p1, p2, p3 = self._p0, self._p1, self._p2, self._p3
        p01t = (1-t)*p0 + t*p1
        p12t = (1-t)*p1 + t*p2
        p23t = (1-t)*p2 + t*p3
        p012t = (1-t)*p01t + t*p12t
        p123t = (1-t)*p12t + t*p23t
        return (1-t)*p012t + t*p123t

    def split_by_x(self, x):
        return self.split(self.axis_to_t(x))

    def evaluate_by_x(self, x):
        return self.evaluate(self.axis_to_t(x))

    def axis_to_t(self, val, axis=0):
        p0, p1, p2, p3 = self._p0[axis], self._p1[axis], self._p2[axis], self._p3[axis]
        a = p3 - p0 + 3 * (p1 - p2)
        b = 3 * (p0 - 2*p1 + p2)
        c = 3 * (p1 - p0)
        d = p0 - val
        return next(self.__find_roots(a, b, c, d))

    def find_critical(self):
        p0, p1, p2, p3 = self._p0.y, self._p1.y, self._p2.y, self._p3.y
        p_min, p_max = (p0, p3) if p0 < p3 else (p3, p0)
        if p1 > p_max or p1 < p_min or p2 > p_max or p2 < p_min:
            a = 3 * (p3 - p0 + 3 * (p1 - p2))
            b = 6 * (p0 - 2*p1 + p2)
            c = 3 * (p1 - p0)
            yield from self.__find_roots(0, a, b, c)

    @staticmethod
    def __find_roots(a, b, c, d): # a*t*t*t + b*t*t + c*t + d = 0
        #TODO fix precision errors (ex: t=0 and t=1) and improve performance
        if a == 0:
            if b == 0:
                t = -d/c
                if 0 <= t <= 1:
                    yield t
            else:
                D = c*c - 4*b*d
                if D < 0:
                    return
                D = D**0.5
                b2 = 2*b
                t = (-c + D)/b2
                if 0 <= t <= 1:
                    yield t
                t = (-c - D)/b2
                if 0 <= t <= 1:
                    yield t
            return

        def _sqrt3(v):
            return -((-v)**(1/3)) if v < 0 else v**(1/3)

        A = b*c/(6*a*a) - b*b*b/(27*a*a*a) - d/(2*a)
        B = c/(3*a) - b*b/(9*a*a)
        b_3a = -b/(3*a)
        D = A*A + B*B*B

        if D > 0:
            D = D**0.5
            t = b_3a + _sqrt3(A+D) + _sqrt3(A-D)
            if 0 <= t <= 1:
                yield t
        elif D == 0:
            t = b_3a + _sqrt3(A)*2
            if 0 <= t <= 1:
                yield t
            t = b_3a - _sqrt3(A)
            if 0 <= t <= 1:
                yield t
        else:
            R = A / (-B*B*B)**0.5
            t = b_3a + 2*(-B)**0.5 * math.cos(math.acos(R) / 3)
            if 0 <= t <= 1:
                yield t
            t = b_3a + 2*(-B)**0.5 * math.cos((math.acos(R) + 2*math.pi) / 3)
            if 0 <= t <= 1:
                yield t
            t = b_3a + 2*(-B)**0.5 * math.cos((math.acos(R) - 2*math.pi) / 3)
            if 0 <= t <= 1:
                yield t

class HasAnimationData:
    animation_data: bpy.types.AnimData

def bone_targets(obj, mapper, mirror):
    bones = mapper(obj) if mapper else obj.pose.bones
    return _MirrorMapper(bones) if mirror else bones


class VMDImporter:
    def __init__(self, filepath, scale=1.0, bone_mapper=None, use_pose_mode=False,
            convert_mmd_camera=True, convert_mmd_lamp=True, frame_margin=5, use_mirror=False, use_NLA=False,
            convert_to_60fps=False, repair_camera_cuts=False,
            repair_bone_cuts=False, repair_morph_cuts=False,
            bone_cut_targets=None, morph_cut_targets=None, morph_blocked=None, source_rate=30, frame_origin=None, nla_at=None,
            cut_source_path=None, cut_source_rate=30, match_only=False, sections=None, fingerprint=False):
        self.bridge_targets = set()
        self.__vmdFile = vmd.File()
        self.__vmdFile.load(filepath=filepath, first_channel_keys_only=match_only, compact_bone_keys=True,
                            sections=sections, fingerprint=fingerprint,
                            bridge_batch=cut_source_path is not None and not use_mirror and not use_pose_mode,
                            bridge_sparse=source_rate == 30)
        self.source_digest = self.__vmdFile.source_digest
        self.__half_frames = source_rate == 60
        if source_rate == 60:
            # Work in native MMD time before applying margin and scene retiming.
            # Half frames remain representable in every Blender F-Curve.
            for tracks in (self.__vmdFile.boneAnimation, self.__vmdFile.shapeKeyAnimation):
                for keys in tracks.values():
                    if isinstance(keys, PackedTrack):
                        keys.step = .5
                        continue
                    for key in keys:
                        key.frame_number *= .5
            for track in (self.__vmdFile.propertyAnimation, self.__vmdFile.cameraAnimation, self.__vmdFile.lampAnimation):
                for key in track:
                    key.frame_number *= .5
        self.property_only = bool(self.__vmdFile.propertyAnimation) and not (
            self.__vmdFile.boneAnimation or self.__vmdFile.shapeKeyAnimation)
        self.__ik_names = {name for frame in self.__vmdFile.propertyAnimation for name, _ in frame.ik_states}
        self.__morph_blocked = morph_blocked or {}
        logging.debug(str(self.__vmdFile.header))
        self.__scale = scale
        self.__convert_mmd_camera = convert_mmd_camera
        self.__convert_mmd_lamp = convert_mmd_lamp
        self.__bone_mapper = bone_mapper
        self.__bone_util_cls = BoneConverterPoseMode if use_pose_mode else BoneConverter
        self.__frame_margin = frame_margin + 1 if frame_origin is None else frame_origin
        time_scale = 2 if convert_to_60fps else 1
        self.__nla_offset = 0
        if use_NLA:
            # All of the character's actions share this translation even if their first keys differ.
            self.__nla_offset = nla_frame_offset(bpy.context.scene, time_scale, nla_at)
        self.motion_start_frame = self.__frame_margin * time_scale + self.__nla_offset
        self.__mirror = use_mirror
        self.__use_NLA = use_NLA
        self.__convert_to_60fps = convert_to_60fps
        self.__repair_camera_cuts = bool(convert_to_60fps and repair_camera_cuts)
        self.__repair_bone_cuts = bool(convert_to_60fps and repair_bone_cuts)
        self.__repair_morph_cuts = bool(convert_to_60fps and repair_morph_cuts)
        self.__bone_cut_targets = None if bone_cut_targets is None else frozenset(bone_cut_targets)
        self.__morph_cut_targets = None if morph_cut_targets is None else frozenset(morph_cut_targets)
        self.__cut_cache = {'bone': {}, 'morph': {}}
        self.__source_cut_cache = {'bone': {}, 'morph': {}}
        self.__cut_detection_seconds = 0.0
        self.__bridge_result = cut_source_path is not None
        self.__cut_source_rate = cut_source_rate
        self.__cut_source = None
        self.__source_morphs = None
        # A genuine 60 Hz source already uses the target clock. Even a
        # sparse pair two ticks apart may deliberately span two ticks.
        self.__repair_scaled_intervals = (cut_source_rate == 30 if self.__bridge_result else not self.__half_frames)
        if cut_source_path and (self.__repair_bone_cuts or self.__repair_morph_cuts):
            try:
                source = vmd.File()
                source.load(filepath=cut_source_path, compact_bone_keys=True, sections=sections, bridge_batch=True)
                self.__cut_source = source
                if cut_source_rate == 60 and source_rate == 30 and self.__repair_morph_cuts:
                    # A 30 Hz intermediary cannot represent an authored odd
                    # facial key. Morphs are independent of bridge physics.
                    for keys in source.shapeKeyAnimation.values():
                        for key in keys:
                            key.frame_number *= .5
                    self.__source_morphs = source.shapeKeyAnimation
            except (OSError, vmd.InvalidFileError, struct.error) as exc:
                logging.warning('Cannot read pre-bake motion for cut repair: %s', exc)
        # Work on the display flag alone: its VMD records also carry the
        # bridge's IK switches, which must keep their own timing and values.
        display = {k.frame_number: bool(k.visible) for k in self.__vmdFile.propertyAnimation}
        if (self.__repair_bone_cuts and self.__cut_source is not None and
                cut_source_rate == 60 and source_rate == 30 and self.__cut_source.propertyAnimation):
            # Recover odd authored ticks lost to the 30 Hz physical intermediate,
            # including an entire one-frame flash that rounded to one record.
            original = {k.frame_number * .5: bool(k.visible) for k in self.__cut_source.propertyAnimation}
            if 0 in display and 0 not in original:
                original[0] = display[0]
            display = original
        items = sorted(display.items())
        self.display_policy = (len(items) >= 2, items[0][1] if items else True, bool(items))
        self.__display_keys = {}
        previous = None
        for frame, visible in items:
            # A boolean hold has no intermediate pose to detect. On an expanded
            # 30 Hz timeline the first in-between tick takes the new state.
            early = (self.__repair_bone_cuts and self.__repair_scaled_intervals
                     and previous is not None and visible != previous and frame == int(frame))
            self.__display_keys[frame - .5 if early else frame] = visible
            previous = visible

        self.assigned_action_count = 0
        self.motion_end_frame = None
        self.replaced_actions = set()
        self.__pose_reference = {}

    def prepare_pose_reference(self, armature, reference):
        """Snapshot explicit pose-as-rest settings before automatic cleanup."""
        if self.__bone_util_cls is not BoneConverterPoseMode:
            return
        self.__pose_reference = reference
        for bone in armature.pose.bones:
            pointer = bone.as_pointer()
            if pointer in reference:
                continue
            path = {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}.get(bone.rotation_mode, 'rotation_euler')
            rotation = getattr(bone, path)
            rotation = rotation.copy() if hasattr(rotation, 'copy') else rotation[:]
            reference[pointer] = (BoneConverterPoseMode(bone, self.__scale), bone.location.copy(), rotation)

    @staticmethod
    def resolve_target(obj):
        """Resolve an MMD camera root to its actual, unambiguous Camera."""
        if obj is not None and obj.type == 'EMPTY' and obj.mmd_type == 'CAMERA':
            cameras = [child for child in obj.children if child.type == 'CAMERA']
            return cameras[0] if len(cameras) == 1 else None
        return obj

    @staticmethod
    def target_kind(obj):
        """Use the same target classification in the dialog and execution."""
        obj = VMDImporter.resolve_target(obj)
        if obj is None:
            return None
        if obj.type == 'CAMERA':
            return 'camera'
        if MMDLamp.isMMDLamp(obj) or obj.type in {'LIGHT', 'LAMP'}:
            return 'lamp'
        if getattr(obj.data, 'shape_keys', None):
            return 'morph'
        if obj.type == 'ARMATURE':
            return 'bone'
        if obj.mmd_type == 'ROOT':
            return 'display'
        return None

    def __bone_map(self, obj):
        return bone_targets(obj, self.__bone_mapper, self.__mirror)

    def __morph_tracks(self, mesh):
        if self.__source_morphs is not None and (self.__morph_cut_targets is None or mesh in self.__morph_cut_targets):
            return self.__source_morphs
        return self.__vmdFile.shapeKeyAnimation

    def has_data_for(self, obj, match_names=False, *, include_ik=True):
        """Read-only preflight; do not convert objects or replace old actions.

        Name matching is used before destructive model cleanup. It follows the
        actual bone mapper/mirror rules, not a PMX-only or filename heuristic.
        """
        obj = self.resolve_target(obj)
        kind = self.target_kind(obj)
        source = self.__vmdFile
        if kind == 'camera':
            return bool(source.cameraAnimation) and (MMDCamera.isMMDCamera(obj) or self.__convert_mmd_camera)
        if kind == 'lamp':
            return bool(source.lampAnimation) and (MMDLamp.isMMDLamp(obj) or self.__convert_mmd_lamp)
        if kind == 'display':
            return bool(self.__display_keys)
        if kind == 'bone':
            if not source.boneAnimation and not (include_ik and self.__ik_names):
                return False
            if not match_names:
                return True
            bones = self.__bone_map(obj)
            return (any(frames and bones.get(name) is not None for name, frames in source.boneAnimation.items())
                    or (include_ik and any(bones.get(name) is not None for name in self.__ik_names)))
        if kind == 'morph':
            tracks = self.__morph_tracks(obj)
            if not match_names:
                return bool(tracks)
            # Match the names accepted by __assignToMesh, including its mirror
            # mapping. Mirroring changes values' targets, not accepted names.
            keys = obj.data.shape_keys.key_blocks
            blocked = self.__morph_blocked.get(obj, ())
            targets = _MirrorMapper(keys) if self.__mirror else keys
            return any(frames and name in keys and targets.get(name).name not in blocked
                       for name, frames in tracks.items())
        return False

    @staticmethod
    def target_key(obj):
        """An MMD camera/light root and its child share the same import target."""
        obj = VMDImporter.resolve_target(obj)
        kind = VMDImporter.target_kind(obj)
        if kind == 'camera' and MMDCamera.isMMDCamera(obj):
            obj = MMDCamera(obj).object()
        elif kind == 'lamp' and MMDLamp.isMMDLamp(obj):
            obj = MMDLamp(obj).object()
        elif kind == 'morph':
            obj = obj.data.shape_keys
        return kind, obj

    def __motion_cut_frames(self, kind, name, frames, *, authored=False):
        """Cache events on each file's own clock, before adding any margin."""
        cache = (self.__source_cut_cache if authored else self.__cut_cache)[kind]
        if name not in cache:
            from .motion_cuts import detect_bone_cuts, detect_morph_cuts
            start = time.perf_counter()
            detect = detect_bone_cuts if kind == 'bone' else detect_morph_cuts
            cache[name] = detect(frames, allow_half_frames=self.__half_frames and not authored)
            self.__cut_detection_seconds += time.perf_counter() - start
        return cache[name]

    def __bone_cut_plan(self, armature, pose_bones, tracks, *, authored=False):
        from .cut_hierarchy import compensated_turns
        physical = set()
        if self.__bridge_result:
            from mmd_tools.core.model import Model
            from mmd_tools.core.rigid_body import MODE_STATIC
            root = Model.findRoot(armature)
            if root:
                physical = {obj.mmd_rigid.bone for obj in Model(root).rigidBodies()
                            if int(obj.mmd_rigid.type) != MODE_STATIC}
        events = {}
        for name, keys in tracks.items():
            bone = pose_bones.get(name)
            if bone is None or bone.name in physical:
                continue
            # A continuous 60 Hz track has consecutive half-frame intervals,
            # so it cannot contain a one-frame interval eligible for repair.
            # Always inspect authored tracks separately, including real jumps.
            if not authored and isinstance(keys, PackedTrack) and keys.ticks is None and keys.step == .5:
                continue
            if authored and isinstance(keys, PackedTrack) and not keys.may_have_cut():
                self.__source_cut_cache['bone'][name] = set()
                continue
            cuts = self.__motion_cut_frames('bone', name, keys, authored=authored)
            if cuts:
                events[name] = cuts
        guarded = compensated_turns(tracks, pose_bones, events) if events else {}
        return events, guarded

    def cut_repair_summary(self):
        return {'bone_events': sum(map(len, self.__cut_cache['bone'].values())),
                'morph_events': sum(map(len, self.__cut_cache['morph'].values())),
                'source_bone_events': sum(map(len, self.__source_cut_cache['bone'].values())),
                'source_morph_events': sum(map(len, self.__source_cut_cache['morph'].values())),
                'bone_tracks_scanned': len(self.__cut_cache['bone']),
                'morph_tracks_scanned': len(self.__cut_cache['morph']),
                'detection_seconds': self.__cut_detection_seconds}


    @staticmethod
    def __minRotationDiff(prev_q, curr_q):
        # ||p + q||² - ||p - q||² = 4 * dot(p, q). Blender calculates
        # the dot in float32. Near a tie (including non-unit pose-mode
        # input), keep the original double-precision comparison below.
        dot = prev_q.dot(curr_q)
        if abs(dot) > 1e-6 * (prev_q.magnitude ** 2 + curr_q.magnitude ** 2):
            return -curr_q if dot < 0 else curr_q
        t1 = (prev_q.w - curr_q.w)**2 + (prev_q.x - curr_q.x)**2 + (prev_q.y - curr_q.y)**2 + (prev_q.z - curr_q.z)**2
        t2 = (prev_q.w + curr_q.w)**2 + (prev_q.x + curr_q.x)**2 + (prev_q.y + curr_q.y)**2 + (prev_q.z + curr_q.z)**2
        return -curr_q if t2 < t1 else curr_q

    @staticmethod
    def __setInterpolation(bezier, kp0, kp1):
        if bezier[0] == bezier[1] and bezier[2] == bezier[3]:
            kp0.interpolation = 'LINEAR'
        else:
            kp0.interpolation = 'BEZIER'
        kp0.handle_right_type = 'FREE'
        kp1.handle_left_type = 'FREE'
        x, y = kp0.co
        end_x, end_y = kp1.co
        dx = (end_x - x) / 127.0
        dy = (end_y - y) / 127.0
        kp0.handle_right = (x + dx * bezier[0], y + dy * bezier[1])
        kp1.handle_left = (x + dx * bezier[2], y + dy * bezier[3])

    @staticmethod
    def __fixFcurveHandles(fcurve, endpoint_width=1):
        kp0 = fcurve.keyframe_points[0]
        kp0.handle_left_type = 'FREE'
        kp0.handle_left = kp0.co + Vector((-endpoint_width, 0))
        kp = fcurve.keyframe_points[-1]
        kp.handle_right_type = 'FREE'
        kp.handle_right = kp.co + Vector((endpoint_width, 0))

    @staticmethod
    def __keyframe_insert_inner(fcurves: bpy.types.ActionFCurves, path: str, index: int, frame: float, value: float):
        fcurve = fcurves.find(path, index=index)
        if fcurve is None:
            fcurve = fcurves.new(path, index=index)
        fcurve.keyframe_points.insert(frame, value, options={'FAST'})

    @staticmethod
    def __keyframe_insert(fcurves: bpy.types.ActionFCurves, path: str, frame: float, value: Union[int, float, Vector]):
        if isinstance(value, (int, float)):
            VMDImporter.__keyframe_insert_inner(fcurves, path, 0, frame, value)

        elif isinstance(value, Vector):
            VMDImporter.__keyframe_insert_inner(fcurves, path, 0, frame, value[0])
            VMDImporter.__keyframe_insert_inner(fcurves, path, 1, frame, value[1])
            VMDImporter.__keyframe_insert_inner(fcurves, path, 2, frame, value[2])

        else:
            raise TypeError('Unsupported type: {0}'.format(type(value)))

    def __getBoneConverter(self, bone):
        reference = self.__pose_reference.get(bone.as_pointer())
        converter = reference[0] if reference else self.__bone_util_cls(bone, self.__scale)
        mode = bone.rotation_mode
        compatible_quaternion = self.__minRotationDiff
        class _ConverterWrap:
            packed_values = getattr(converter, 'packed_values', None)
            convert_location = converter.convert_location
            convert_interpolation = converter.convert_interpolation
            if mode == 'QUATERNION':
                convert_rotation = converter.convert_rotation
                compatible_rotation = compatible_quaternion
            elif mode == 'AXIS_ANGLE':
                @staticmethod
                def convert_rotation(rot):
                    (x, y, z), angle = converter.convert_rotation(rot).to_axis_angle()
                    return (angle, x, y, z)
                @staticmethod
                def compatible_rotation(prev, curr):
                    angle, x, y, z = curr
                    if prev[1]*x + prev[2]*y + prev[3]*z < 0:
                        angle, x, y, z = -angle, -x, -y, -z
                    angle_diff = prev[0] - angle
                    if abs(angle_diff) > math.pi:
                        pi_2 = math.pi * 2
                        bias = -0.5 if angle_diff < 0 else 0.5
                        angle += int(bias + angle_diff/pi_2) * pi_2
                    return (angle, x, y, z)
            else:
                convert_rotation = lambda rot: converter.convert_rotation(rot).to_euler(mode)
                compatible_rotation = lambda prev, curr: curr.make_compatible(prev) or curr
        return _ConverterWrap

    def __assign_action(self, target: Union[bpy.types.ID, HasAnimationData], action: bpy.types.Action, cut_frames=(), curve_cut_frames=None, curve_sample_holds=None, scaled_curves=(), preserved=()):
        if len(action.fcurves) == len(preserved):
            # Unmatched bone/morph names must not replace existing animation
            # with an empty Action, or create an empty NLA strip.
            bpy.data.actions.remove(action)
            return
        if self.__convert_to_60fps:
            from .import_options import retime_action_60fps
            retime_action_60fps(action, cut_frames, curve_cut_frames, curve_sample_holds, scaled_curves, preserved)
        if target.animation_data is None:
            target.animation_data_create()

        if not self.__use_NLA:
            # A property-only VMD can be merged into an older, longer Action.
            # Measure just its incoming keys, after time conversion.
            end_frame = action.curve_frame_range[1]
            previous_action = target.animation_data.action
            if previous_action and all(
                    fc.data_path.endswith('.mmd_ik_toggle') or fc.data_path == 'mmd_root.show_meshes'
                    for fc in action.fcurves):
                # Only the switches named in a property clip replace existing channels.
                merged = previous_action.copy()
                merged.use_fake_user = False
                for incoming in action.fcurves:
                    old = merged.fcurves.find(incoming.data_path, index=incoming.array_index)
                    if old:
                        merged.fcurves.remove(old)
                    dest = merged.fcurves.new(incoming.data_path, index=incoming.array_index)
                    dest.keyframe_points.add(len(incoming.keyframe_points))
                    for point, source in zip(dest.keyframe_points, incoming.keyframe_points):
                        point.co = source.co
                        point.interpolation = 'CONSTANT'
                    dest.update()
                bpy.data.actions.remove(action)
                action = merged
            target.animation_data.action = action
            if previous_action is not None and previous_action != action:
                self.replaced_actions.add(previous_action)
        else:
            strip_start = action.frame_range[0] + self.__nla_offset
            target_track: bpy.types.NlaTrack = target.animation_data.nla_tracks.new()
            target_track.name = action.name
            # Blender 3.6 requires an integer for new(), but supports fractional strip bounds.
            target_strip = target_track.strips.new(action.name, math.floor(strip_start), action)
            if target_strip.frame_start != strip_start:
                target_strip.frame_start_ui = strip_start
            target_strip.blend_type = 'COMBINE'
            end_frame = target_strip.frame_end
        self.motion_end_frame = end_frame if self.motion_end_frame is None else max(self.motion_end_frame, end_frame)
        self.assigned_action_count += 1

    def __assignToArmature(self, armObj, action_name=None):
        boneAnim = self.__vmdFile.boneAnimation
        logging.info('---- bone animations:%5d  target: %s', len(boneAnim), armObj.name)
        if not boneAnim and not self.__ik_names:
            return

        action_name = action_name or armObj.name
        previous = armObj.animation_data.action if armObj.animation_data else None
        preserved = set()
        if (not self.__use_NLA and previous and
                any(not c.data_path.startswith('pose.bones[') for c in previous.fcurves) and
                self.has_data_for(armObj, match_names=True, include_ik=False)):
            # Work on a private copy: object-level keys, modifiers, custom
            # properties and groups survive without retiming or resampling.
            action = previous.copy()
            from ..bake_sources import clear_source
            clear_source(action)
            action.use_fake_user = False
            action.name = action_name
            for curve in list(action.fcurves):
                if curve.data_path.startswith('pose.bones['):
                    action.fcurves.remove(curve)
            preserved = set(action.fcurves)
        else:
            action = bpy.data.actions.new(name=action_name)

        extra_frame = 1 if self.__frame_margin > 1 else 0

        pose_bones = self.__bone_map(armObj)

        _loc = _rot = lambda i: i
        if self.__mirror:
            _loc, _rot = _MirrorMapper.get_location, _MirrorMapper.get_rotation

        prop_rot_map = {'QUATERNION':'rotation_quaternion', 'AXIS_ANGLE':'rotation_axis_angle'}

        bone_name_table = {}
        curve_cut_frames = {}
        curve_sample_holds = {}
        scaled_curves = set()
        repair_cuts = self.__repair_bone_cuts and (self.__bone_cut_targets is None or armObj in self.__bone_cut_targets)
        output_cuts, output_guard = {}, {}
        source_cuts, source_guard = {}, {}
        if repair_cuts and self.__repair_scaled_intervals:
            output_cuts, output_guard = self.__bone_cut_plan(armObj, pose_bones, boneAnim)
        if repair_cuts and self.__cut_source is not None:
            source_cuts, source_guard = self.__bone_cut_plan(armObj, pose_bones, self.__cut_source.boneAnimation, authored=True)
        tracks = []
        for name, keyFrames in boneAnim.items():
            num_frame = len(keyFrames)
            if num_frame < 1:
                continue
            bone = pose_bones.get(name, None)
            if bone is None:
                logging.warning('WARNING: not found bone %s (%d frames)', name, len(keyFrames))
                continue
            logging.info('(bone) frames:%5d  name: %s', len(keyFrames), name)
            assert(bone_name_table.get(bone.name, name) == name)
            bone_name_table[bone.name] = name

            fcurves = []
            data_path_rot = prop_rot_map.get(bone.rotation_mode, 'rotation_euler')
            reference = self.__pose_reference.get(bone.as_pointer())
            bone_rotation = reference[2] if reference else getattr(bone, data_path_rot)
            data_path = 'pose.bones["%s"].location'%bone.name
            for axis_i in range(3):
                fcurves.append(action.fcurves.new(data_path=data_path, index=axis_i, action_group=bone.name))
            data_path = 'pose.bones["%s"].%s'%(bone.name, data_path_rot)
            for axis_i in range(len(bone_rotation)):
                fcurves.append(action.fcurves.new(data_path=data_path, index=axis_i, action_group=bone.name))
            tracks.append((name, keyFrames, bone, fcurves, bone_rotation))

        handles_ready = self.__bridge_result and not preserved and _prepare_dense_handles(action, tracks, self.__frame_margin)
        written_endpoints = set()
        scratch = {}
        for name, keyFrames, bone, fcurves, bone_rotation in tracks:
            num_frame = len(keyFrames)
            reference = self.__pose_reference.get(bone.as_pointer())
            default_values = list(reference[1] if reference else bone.location) + list(bone_rotation)
            data_path = fcurves[-1].data_path
            if name in output_cuts or name in source_cuts:
                margin = self.__frame_margin
                loc_path = fcurves[0].data_path
                # Keep parent/child counter-rotations synchronized while allowing
                # an independently authored translation jump on that bone.
                for path in (loc_path, data_path):
                    imported = output_cuts.get(name, set())
                    authored = source_cuts.get(name, set())
                    if path == data_path:
                        guarded = output_guard.get(name, set()) | source_guard.get(name, set())
                        imported, authored = imported - guarded, authored - guarded
                    if self.__cut_source_rate == 60 and self.__bridge_result:
                        # MMD registers input on its 30 Hz grid. For a real 60 Hz
                        # hard cut, reconstruct the odd sample on the original
                        # side of the switch, keeping the source timestamp.
                        curve_sample_holds[path] = {margin + (tick if tick % 2 else tick - 1) / 2:
                                                   margin + (tick + 1 if tick % 2 else tick - 2) / 2
                                                   for tick in authored}
                    else:
                        curve_cut_frames[path] = {frame + margin for frame in imported | authored}
                if loc_path in curve_cut_frames:
                    curve_cut_frames[bone.path_from_id('mmd_ik_toggle')] = curve_cut_frames[loc_path]

            converter = self.__getBoneConverter(bone)
            indices = tuple(converter.convert_interpolation((0, 16, 32))) + (48,) * len(bone_rotation)
            if isinstance(keyFrames, PackedTrack):
                packed = None
                if (bone.rotation_mode == 'QUATERNION' and not reference and not self.__mirror
                        and self.__bone_util_cls is BoneConverter):
                    packed = converter.packed_values(keyFrames, bone_rotation if extra_frame else None)
                if packed is not None:
                    scale_time = self.__bridge_result and self.__convert_to_60fps and not (
                        output_cuts.get(name) or source_cuts.get(name))
                    if handles_ready and keyFrames.ticks is None and 16 <= num_frame <= 8192:
                        _write_regular_block(fcurves, packed, keyFrames, default_values, indices,
                                             self.__frame_margin, 2 if scale_time else 1, scratch)
                        written_endpoints.update(fcurves)
                    else:
                        _write_bone_channels(fcurves, packed, keyFrames, default_values, indices,
                                             self.__frame_margin, 2 if scale_time else 1, handles_ready=handles_ready)
                    if scale_time:
                        scaled_curves.update(fcurves)
                    continue
                keyFrames = list(keyFrames)
            keyFrames.sort(key=lambda x:x.frame_number)
            def transformed_keys():
                prev_rot = bone_rotation if extra_frame else None
                last_location = last_rotation = None
                for k in keyFrames:
                    # Bridge captures repeat static location/rotation channels on every tick.
                    location, rotation = k.location, k.rotation
                    if location != last_location:
                        loc = converter.convert_location(_loc(location))
                        last_location = location
                    if rotation != last_rotation:
                        curr_rot = converter.convert_rotation(_rot(rotation))
                        if prev_rot is not None:
                            curr_rot = converter.compatible_rotation(prev_rot, curr_rot)
                        prev_rot = curr_rot
                        last_rotation = rotation
                    yield loc, prev_rot

            # A short bridge clip can still have hundreds of thousands
            # of points. Keep its original transform and retiming order.
            if num_frame >= 32 or (self.__bridge_result and num_frame >= 16):
                # Dense bridge curves without an authored cut can be written
                # directly on the destination timeline, handles included.
                scale_time = num_frame >= 32 and self.__bridge_result and self.__convert_to_60fps and not (
                    output_cuts.get(name) or source_cuts.get(name))
                _write_bone_channels(fcurves, transformed_keys(), keyFrames, default_values, indices,
                                     self.__frame_margin, 2 if scale_time else 1, handles_ready=handles_ready)
                if scale_time:
                    scaled_curves.update(fcurves)
                continue
            for i in range(len(default_values)):
                c = fcurves[i]
                c.keyframe_points.add(extra_frame+num_frame)
                kp_iter = iter(c.keyframe_points)
                if extra_frame:
                    kp = next(kp_iter)
                    kp.co = (1, default_values[i])
                    kp.interpolation = 'LINEAR'
                fcurves[i] = kp_iter

            prev_kps = None
            for k, (loc, rot), curr_kps in zip(keyFrames, transformed_keys(), zip(*fcurves)):
                frame = k.frame_number + self.__frame_margin
                for kp, value in zip(curr_kps, (*loc, *rot)):
                    kp.co = (frame, value)
                if prev_kps is not None:
                    interp = k.interp
                    for idx, prev_kp, kp in zip(indices, prev_kps, curr_kps):
                        self.__setInterpolation(interp[idx:idx+16:4], prev_kp, kp)
                prev_kps = curr_kps

        for c in action.fcurves:
            if c not in preserved and c not in written_endpoints:
                self.__fixFcurveHandles(c, 2 if c in scaled_curves else 1)

        has_transforms = len(action.fcurves) > len(preserved)
        switches = {}
        propertyAnim = self.__vmdFile.propertyAnimation
        if len(propertyAnim) > 0:
            logging.info('---- IK animations:%5d  target: %s', len(propertyAnim), armObj.name)
            for keyFrame in propertyAnim:
                logging.debug('(IK) frame:%5d  list: %s', keyFrame.frame_number, keyFrame.ik_states)
                frame = keyFrame.frame_number + self.__frame_margin
                for ikName, enable in keyFrame.ik_states:
                    bone = pose_bones.get(ikName, None)
                    if not bone:
                        continue

                    switches.setdefault(bone.name, {})[frame] = bool(enable)

        for name, track in switches.items():
            curve = action.fcurves.new(armObj.pose.bones[name].path_from_id('mmd_ik_toggle'))
            curve.keyframe_points.add(len(track))
            for key, (frame, enabled) in zip(curve.keyframe_points, sorted(track.items())):
                key.co = (frame, float(enabled))
                key.interpolation = 'CONSTANT'
            curve.update()

        if armObj in self.bridge_targets:
            from ..bake_sources import BRIDGE
            action[BRIDGE] = True
        self.__assign_action(armObj, action, curve_cut_frames=curve_cut_frames,
                             curve_sample_holds=curve_sample_holds, scaled_curves=scaled_curves, preserved=preserved)
        if switches or (has_transforms and not self.__use_NLA):
            self.__sync_ik(armObj, switches, has_transforms)

    def __sync_ik(self, armature, switches, reset_defaults):
        from .import_transaction import current_transaction
        from mmd_tools.properties.bone import ik_control_constraints
        transaction = current_transaction()
        by_target = ik_control_constraints(armature)
        names = set(switches)
        if reset_defaults and not self.__use_NLA:
            names.update(by_target)
        for name in names:
            track = switches.get(name, {})
            bone = armature.pose.bones[name]
            state = track[min(track)] if track else True
            constraints = by_target.get(name, ())
            if transaction:
                for constraint in constraints:
                    transaction.ik_influences.setdefault(constraint, constraint.influence)
            if not self.__use_NLA:
                bone.mmd_ik_toggle = state
            for constraint in constraints:
                path = constraint.path_from_id('influence')
                if armature.animation_data.drivers.find(path):
                    continue
                if self.__use_NLA or len(set(track.values())) > 1:
                    # Scope upstream's IK property drivers to animated chains in 3.6.
                    driver = constraint.driver_add('influence').driver
                    if transaction:
                        transaction.ik_drivers.add(constraint)
                    driver.type = 'AVERAGE'
                    var = driver.variables.new()
                    var.type = 'SINGLE_PROP'
                    var.targets[0].id = armature
                    var.targets[0].data_path = bone.path_from_id('mmd_ik_toggle')
                else:
                    constraint.influence = float(state)

    def __assignToMesh(self, meshObj, action_name=None):
        shapeKeyAnim = self.__morph_tracks(meshObj)
        logging.info('---- morph animations:%5d  target: %s', len(shapeKeyAnim), meshObj.name)
        if len(shapeKeyAnim) < 1:
            return

        action_name = action_name or meshObj.name
        action = bpy.data.actions.new(name=action_name)

        mirror_map = _MirrorMapper(meshObj.data.shape_keys.key_blocks) if self.__mirror else {}
        shapeKeyDict = {k:mirror_map.get(k, v) for k, v in meshObj.data.shape_keys.key_blocks.items()}

        from math import floor, ceil
        curve_cut_frames = {}
        repair_cuts = self.__repair_morph_cuts and (self.__morph_cut_targets is None or meshObj in self.__morph_cut_targets)
        for name, keyFrames in shapeKeyAnim.items():
            if not keyFrames:
                continue
            if name not in shapeKeyDict:
                logging.warning('WARNING: not found shape key %s (%d frames)', name, len(keyFrames))
                continue
            logging.info('(mesh) frames:%5d  name: %s', len(keyFrames), name)
            shapeKey = shapeKeyDict[name]
            if shapeKey.name in self.__morph_blocked.get(meshObj, ()):
                continue
            fcurve = action.fcurves.new(data_path=shapeKey.path_from_id('value'))
            if repair_cuts and self.__repair_scaled_intervals:
                cuts = self.__motion_cut_frames('morph', name, keyFrames)
                if self.__cut_source is not None:
                    original = self.__cut_source.shapeKeyAnimation.get(name, ())
                    cuts = cuts | self.__motion_cut_frames('morph', name, original, authored=True)
                if cuts:
                    curve_cut_frames[fcurve.data_path] = {f + self.__frame_margin for f in cuts}
            fcurve.keyframe_points.add(len(keyFrames))
            keyFrames.sort(key=lambda x:x.frame_number)
            for k, v in zip(keyFrames, fcurve.keyframe_points):
                v.co = (k.frame_number+self.__frame_margin, k.weight)
                v.interpolation = 'LINEAR'
            weights = tuple(i.weight for i in keyFrames)
            self.__extend_default_bound(shapeKey, 'slider_min', floor(min(weights)), min)
            self.__extend_default_bound(shapeKey, 'slider_max', ceil(max(weights)), max)

        self.__assign_action(meshObj.data.shape_keys, action, curve_cut_frames=curve_cut_frames)

    @staticmethod
    def __extend_default_bound(key, attr, extreme, choose):
        current = getattr(key, attr)
        required = choose(current, extreme)
        if required == current:
            return
        owner = key.id_data
        tag = '_mmd_vmd_auto_' + attr
        default = key.bl_rna.properties[attr].default
        if current != default and current != owner.get(tag, {}).get(key.name):
            return
        setattr(key, attr, required)
        if tag not in owner:
            owner[tag] = {}
        owner[tag][key.name] = getattr(key, attr)

    def __assignToRoot(self, rootObj, action_name=None):
        if not self.__display_keys:
            return
        action = bpy.data.actions.new(name=action_name or rootObj.name)
        curve = action.fcurves.new('mmd_root.show_meshes')
        curve.keyframe_points.add(len(self.__display_keys))
        for point, (frame, visible) in zip(curve.keyframe_points, self.__display_keys.items()):
            point.co = (frame + self.__frame_margin, float(visible))
            point.interpolation = 'CONSTANT'
        curve.update()
        self.__assign_action(rootObj, action)


    @staticmethod
    def detectCameraChange(fcurve, threshold=10.0):
        frames = list(fcurve.keyframe_points)
        frameCount = len(frames)
        frames.sort(key=lambda x:x.co[0])
        for i, f in enumerate(frames):
            if i+1 < frameCount:
                n = frames[i+1]
                if n.co[0] - f.co[0] <= 1.0 and abs(f.co[1] - n.co[1]) > threshold:
                    f.interpolation = 'CONSTANT'

    def __assignToCamera(self, cameraObj, action_name=None):
        cameraAnim = self.__vmdFile.cameraAnimation
        if not cameraAnim:
            return
        mmdCameraInstance = MMDCamera.convertToMMDCamera(cameraObj, self.__scale)
        mmdCamera = mmdCameraInstance.object()
        # Keep the actual selected Camera; a root may have multiple camera
        # children, and camera() would silently choose the first one.

        cameraAnim = self.__vmdFile.cameraAnimation
        logging.info('(camera) frames:%5d  name: %s', len(cameraAnim), mmdCamera.name)
        if len(cameraAnim) < 1:
            return

        action_name = action_name or mmdCamera.name
        parent_action = bpy.data.actions.new(name=action_name)
        distance_action = bpy.data.actions.new(name=action_name+'_dis')

        _loc = _rot = lambda i: i
        if self.__mirror:
            _loc, _rot = _MirrorMapper.get_location, _MirrorMapper.get_rotation3

        fcurves = []
        for i in range(3):
            fcurves.append(parent_action.fcurves.new(data_path='location', index=i)) # x, y, z
        for i in range(3):
            fcurves.append(parent_action.fcurves.new(data_path='rotation_euler', index=i)) # rx, ry, rz
        fcurves.append(parent_action.fcurves.new(data_path='mmd_camera.angle')) # fov
        fcurves.append(parent_action.fcurves.new(data_path='mmd_camera.is_perspective')) # persp
        fcurves.append(distance_action.fcurves.new(data_path='location', index=1)) # dis
        for c in fcurves:
            c.keyframe_points.add(len(cameraAnim))

        prev_kps, indices = None, (0, 8, 4, 12, 12, 12, 16, 20) # x, z, y, rx, ry, rz, dis, fov
        cameraAnim.sort(key=lambda x:x.frame_number)
        for k, x, y, z, rx, ry, rz, fov, persp, dis in zip(cameraAnim, *(c.keyframe_points for c in fcurves)):
            frame = k.frame_number + self.__frame_margin
            x.co, z.co, y.co = ((frame, val*self.__scale) for val in _loc(k.location))
            rx.co, rz.co, ry.co = ((frame, val) for val in _rot(k.rotation))
            fov.co = (frame, math.radians(k.angle))
            dis.co = (frame, k.distance*self.__scale)
            persp.co = (frame, k.persp)

            persp.interpolation = 'CONSTANT'
            curr_kps = (x, y, z, rx, ry, rz, dis, fov)
            if prev_kps is not None:
                interp = k.interp
                for idx, prev_kp, kp in zip(indices, prev_kps, curr_kps):
                    self.__setInterpolation(interp[idx:idx+4:2]+interp[idx+1:idx+4:2], prev_kp, kp)
            prev_kps = curr_kps

        for fcurve in fcurves:
            self.__fixFcurveHandles(fcurve)
            if fcurve.data_path == 'rotation_euler':
                self.detectCameraChange(fcurve)

        cuts = ()
        if self.__convert_to_60fps and self.__repair_camera_cuts:
            from .import_options import camera_cut_frames
            cuts = {frame+self.__frame_margin for frame in camera_cut_frames(cameraAnim)}
        self.__assign_action(mmdCamera, parent_action, cuts)
        self.__assign_action(cameraObj, distance_action, cuts)

    @staticmethod
    def detectLampChange(fcurve, threshold=0.1):
        frames = list(fcurve.keyframe_points)
        frameCount = len(frames)
        frames.sort(key=lambda x:x.co[0])
        for i, f in enumerate(frames):
            f.interpolation = 'LINEAR'
            if i+1 < frameCount:
                n = frames[i+1]
                if n.co[0] - f.co[0] <= 1.0 and abs(f.co[1] - n.co[1]) > threshold:
                    f.interpolation = 'CONSTANT'

    def __assignToLamp(self, lampObj, action_name=None):
        lampAnim = self.__vmdFile.lampAnimation
        if not lampAnim:
            return
        mmdLampInstance = MMDLamp.convertToMMDLamp(lampObj, self.__scale)
        mmdLamp = mmdLampInstance.object()
        lampObj = mmdLampInstance.lamp()

        lampAnim = self.__vmdFile.lampAnimation
        logging.info('(lamp) frames:%5d  name: %s', len(lampAnim), mmdLamp.name)
        if len(lampAnim) < 1:
            return

        action_name = action_name or mmdLamp.name
        color_action = bpy.data.actions.new(name=action_name+'_color')
        location_action = bpy.data.actions.new(name=action_name+'_loc')

        _loc = _MirrorMapper.get_location if self.__mirror else lambda i: i
        for keyFrame in lampAnim:
            frame = keyFrame.frame_number + self.__frame_margin
            self.__keyframe_insert(color_action.fcurves, 'color', frame, Vector(keyFrame.color))
            self.__keyframe_insert(location_action.fcurves, 'location', frame, Vector(_loc(keyFrame.direction)).xzy * -1)

        for fcurve in location_action.fcurves:
            self.detectLampChange(fcurve)

        self.__assign_action(lampObj.data, color_action)
        self.__assign_action(lampObj, location_action)


    def assign(self, obj, action_name=None):
        obj = self.resolve_target(obj)
        if not self.has_data_for(obj):
            return False
        previous_count = self.assigned_action_count
        if action_name is None:
            action_name = os.path.splitext(os.path.basename(self.__vmdFile.filepath))[0]

        kind = self.target_kind(obj)
        if kind == 'camera':
            self.__assignToCamera(obj, action_name+'_camera')
        elif kind == 'lamp':
            self.__assignToLamp(obj, action_name+'_lamp')
        elif kind == 'morph':
            self.__assignToMesh(obj, action_name+'_facial')
        elif kind == 'bone':
            self.__assignToArmature(obj, action_name+'_bone')
        elif kind == 'display':
            self.__assignToRoot(obj, action_name+'_display')
        else:
            pass
        return self.assigned_action_count > previous_count

