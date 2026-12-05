"""Editable perspective-camera conversion for Blender 3.6 Actions."""
import math

import bpy
from mathutils import Matrix

from .vmd.morph_limits import _compress


def _write_curve(action, path, axis, samples):
    curve = action.fcurves.new(path, index=axis)
    points = curve.keyframe_points
    points.add(len(samples))
    for point, coords in zip(points, samples):
        point.co = coords
        point.interpolation = 'LINEAR'
    curve.update()
    return curve


def _fit_lens(action, path, source, samples, convert, tolerance):
    """Fit the nonlinear FOV conversion between the existing focal-length keys."""
    def value(t):
        return convert(source.evaluate(t))
    if not all(abs(value(f) - v) <= 1e-6 for f, v in samples):
        return False
    if any(p.interpolation not in {'LINEAR', 'BEZIER'} for p in source.keyframe_points):
        return False
    start, end = samples[0][0], samples[-1][0]
    knots = sorted({start, end} | {p.co.x for p in source.keyframe_points if start < p.co.x < end})
    todo = list(zip(knots, knots[1:]))
    segments = []
    while todo:
        a, b = todo.pop()
        width = b - a
        y0, y3 = value(a), value(b)
        # Solve the two Bezier control ordinates at t=1/3 and t=2/3.
        u = 27*value(a + width/3) - 8*y0 - y3
        v = 27*value(b - width/3) - y0 - 8*y3
        y1, y2 = (2*u-v)/18, (2*v-u)/18
        worst, split = tolerance, None
        for half in range(math.floor(2*a)+1, math.ceil(2*b)):
            f = half/2
            t = (f-a)/width
            q = 1-t
            fitted = q*q*q*y0 + 3*q*q*t*y1 + 3*q*t*t*y2 + t*t*t*y3
            error = abs(fitted - value(f))
            if error > worst:
                worst, split = error, f
        first, last = math.floor(a)+1, math.ceil(b)-1
        if split is None or first > last:
            segments.append((a,b,y0,y1,y2,y3))
        else:
            split = min(last, max(first, round(split)))
            todo.extend(((a,split),(split,b)))
    if not segments:
        return False
    segments.sort()
    vertices = [(s[0],s[2]) for s in segments] + [(end,segments[-1][-1])]
    curve = _write_curve(action, path, 0, vertices)
    for i,(a,b,_,y1,y2,_) in enumerate(segments):
        left, right = curve.keyframe_points[i:i+2]
        left.interpolation = 'BEZIER'
        left.handle_right_type = right.handle_left_type = 'FREE'
        left.handle_right = (a+(b-a)/3, y1)
        right.handle_left = (b-(b-a)/3, y2)
    curve.update()
    return True


def _copy_curve(source, action, path, index, convert, derivative):
    curve = action.fcurves.new(path, index=index)
    curve.extrapolation = source.extrapolation
    curve.keyframe_points.add(len(source.keyframe_points))
    for before, after in zip(source.keyframe_points, curve.keyframe_points):
        after.co = (before.co.x, convert(before.co.y))
        after.interpolation = before.interpolation
        after.easing = before.easing
        after.amplitude, after.back, after.period = before.amplitude, before.back, before.period
        after.handle_left_type, after.handle_right_type = before.handle_left_type, before.handle_right_type
        after.handle_left = (before.handle_left.x, convert(before.handle_left.y))
        after.handle_right = (before.handle_right.x, convert(before.handle_right.y))
    if derivative is not None:
        # Focal length -> FOV is nonlinear. Preserve endpoint tangents, then
        # check the resulting curve against every evaluated source frame.
        for i, (a, b) in enumerate(zip(source.keyframe_points, list(source.keyframe_points)[1:])):
            if a.interpolation not in {'BEZIER', 'LINEAR'}:
                continue
            left, right = curve.keyframe_points[i:i+2]
            left.interpolation = 'BEZIER'
            left.handle_right_type = right.handle_left_type = 'FREE'
            h0, h1 = a.handle_right, b.handle_left
            if a.interpolation == 'LINEAR':
                h0 = a.co.lerp(b.co, 1/3)
                h1 = b.co.lerp(a.co, 1/3)
            left.handle_right = (h0.x, convert(a.co.y) + (h0.y-a.co.y)*derivative(a.co.y))
            right.handle_left = (h1.x, convert(b.co.y) + (h1.y-b.co.y)*derivative(b.co.y))
    curve.update()
    return curve


def _channel(action, path, index, samples, source=None, convert=float, tolerance=1e-5, derivative=None):
    if source and source.keyframe_points and not source.modifiers and not source.mute:
        first, last = source.range()
        if samples[0][0] <= first and last <= samples[-1][0]:
            copied = _copy_curve(source, action, path, index, convert, derivative)
            if all(abs(copied.evaluate(f) - value) <= tolerance for f, value in samples):
                return
            action.fcurves.remove(copied)
        if derivative is not None and _fit_lens(action, path, source, samples, convert, tolerance):
            return
    sparse = list(_compress(samples, tolerance))
    if len(sparse) == 2 and sparse[0][1] == sparse[1][1]:
        sparse.pop()
    _write_curve(action, path, index, sparse)


def _action_curve(owner, path, axis=0):
    anim = owner.animation_data
    if anim and anim.action:
        return anim.action.fcurves.find(path, index=axis)
    return None


def vertical_angle(data, factor, lens):
    # AUTO fits the sensor width, even for portrait renders.
    if data.sensor_fit == 'VERTICAL':
        sensor = data.sensor_height
    elif data.sensor_fit == 'HORIZONTAL' or factor <= 1:
        sensor = factor * data.sensor_width
    else:
        sensor = data.sensor_width
    return 2 * math.atan(sensor / (2 * max(lens, 1e-6)))


def editable_animation(source, scale):
    """Return None for projections that require an animated MMD distance."""
    from .camera import MMDCamera
    from mmd_tools.bpyutils import SceneOp
    scene = bpy.context.scene
    render = scene.render
    factor = render.resolution_y * render.pixel_aspect_y / (render.resolution_x * render.pixel_aspect_x)
    basis = Matrix(((1,0,0), (0,0,1), (0,-1,0)))
    positions = [[], [], []]
    rotations = [[], [], []]
    angles = []
    previous = None
    for frame in range(scene.frame_start, scene.frame_end + 1):
        scene.frame_set(frame)
        camera = source.evaluated_get(bpy.context.evaluated_depsgraph_get())
        if camera.data.type != 'PERSP':
            return None
        world = camera.matrix_world
        rotation = world.to_quaternion().to_matrix() @ basis
        previous = rotation.to_euler('YXZ', previous) if previous is not None else rotation.to_euler('YXZ')
        for axis in range(3):
            positions[axis].append((frame, world.translation[axis]))
            rotations[axis].append((frame, previous[axis]))
        angles.append((frame, vertical_angle(camera.data, factor, camera.data.lens)))

    camera = bpy.data.objects.new('Camera', bpy.data.cameras.new('Camera'))
    SceneOp(bpy.context).link_object(camera)
    rig = MMDCamera.convertToMMDCamera(camera, scale)
    root = rig.object()
    camera.location = (0, 0, 0)
    data = source.data
    camera.data.clip_start, camera.data.clip_end = data.clip_start, data.clip_end
    # DOF is a Blender camera setting; VMD carries position, rotation, distance and FOV.
    for prop in ('use_dof','focus_object','focus_subtarget','focus_distance','aperture_fstop',
                 'aperture_blades','aperture_rotation','aperture_ratio'):
        if hasattr(data.dof, prop):
            setattr(camera.data.dof, prop, getattr(data.dof, prop))
    action = bpy.data.actions.new(root.name)
    for axis in range(3):
        src = None if source.parent or source.constraints else _action_curve(source, 'location', axis)
        _channel(action, 'location', axis, positions[axis], src)
        _channel(action, 'rotation_euler', axis, rotations[axis])
    def angle(lens):
        return vertical_angle(data, factor, lens)
    def angle_derivative(lens):
        return -math.sin(angle(lens)) / max(lens, 1e-6)
    _channel(action, 'mmd_camera.angle', 0, angles, _action_curve(data, 'lens'),
             angle, tolerance=0.00002, derivative=angle_derivative)
    root.animation_data_create().action = action
    return rig
