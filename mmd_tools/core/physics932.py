"""Offline MMD 9.32 bake. This module samples only a disposable Blender scene."""

import math
from collections import deque

import bpy
import numpy as np
from mathutils import Matrix, Quaternion, Vector

from mmd_tools._vendor.mmd932 import ffi
from mmd_tools.core.model import Model


def _matrix_in_units(matrix, unit):
    position, rotation, _ = matrix.decompose()
    return Matrix.LocRotScale(position / unit, rotation, None)


def _attachment_position(bone, parent_pose):
    options = {}
    if bone.parent:
        options = dict(parent_matrix=parent_pose, parent_matrix_local=bone.parent.bone.matrix_local)
    return bone.bone.convert_local_to_pose(Matrix.Identity(4), bone.bone.matrix_local, **options).translation


def _prepare_first_pose(arm, bones, links, origin_offsets, unit, frames, set_target, step):
    # Preparation time is stored in 30 fps units and simulated at 60 Hz.
    # Interpolate parent-relative transforms so the head, pelvis and limbs turn
    # around their pivots while the dynamic bodies follow through contact.
    followers = [(i, b) for i, (b, mode) in enumerate(links) if b and mode == 0]
    chain = {b.name for _, b in followers}
    chain.update(p.name for _, b in followers for p in b.parent_recursive)
    poses = {}
    inputs = []
    for b in bones:
        posed = b.matrix.copy()
        if b.name in origin_offsets:
            posed.translation += origin_offsets[b.name]
        poses[b.name] = posed
        if b.name not in chain:
            continue
        parent = b.parent
        rest = b.bone.matrix_local
        if parent:
            rest = parent.bone.matrix_local.inverted_safe() @ rest
            posed = poses[parent.name].inverted_safe() @ posed
        inputs.append((b.name, parent.name if parent else None, rest, posed))

    # Bullet starts at the PMX rest transforms. Move collision bodies on
    # every 60 Hz step up to the arrival sample, then hold that exact pose.
    approach = 2 * ((3 * frames) // 4)
    for tick in range(1, approach):
        matrices = {}
        weight = tick / approach
        for name, parent, rest, posed in inputs:
            local = rest.lerp(posed, weight)
            matrices[name] = matrices[parent] @ local if parent else local
        for index, bone in followers:
            set_target(index, _matrix_in_units(arm.matrix_world @ matrices[bone.name], unit))
        step()
    for index, (bone, _) in enumerate(links):
        if bone:
            set_target(index, _matrix_in_units(arm.matrix_world @ poses[bone.name], unit))
    for _ in range(max(1, approach), 2 * frames + 1):
        step()


def _euler(matrix):
    angles = matrix.to_quaternion().to_euler("YXZ")
    return ffi.Vec3(-angles.x, -angles.z, -angles.y)


def _authored(obj):
    return (
        obj.parent.matrix_world @ obj.matrix_parent_inverse @ obj.matrix_basis
        if obj.parent
        else obj.matrix_basis
    )


def _neutralize_stage_placement(root, arm, rig):
    """Evaluate an isolated rig at a consistent horizontal origin in the worker copy."""
    if arm.parent != root or arm.parent_type != 'OBJECT' or root.constraints or arm.constraints:
        return
    if root.rotation_mode != 'XYZ' or any(root.delta_rotation_euler) or any(root.delta_location):
        return
    if not root.parent and not (root.location.x or root.location.y or root.rotation_euler.z):
        return
    stage = root.parent
    if stage:
        if root.parent_type != 'OBJECT':
            return
        parent = stage
        while parent:
            if (parent.type != 'EMPTY' or parent.parent_type != 'OBJECT' or parent.constraints
                    or parent.animation_data or parent.rigid_body or parent.instance_type != 'NONE'):
                return
            parent = parent.parent
        # Keep the effective height and uniform scale, including Keep Transform
        # parenting. Tilt, reflection or shear can change motion relative to gravity.
        mount = stage.matrix_world @ root.matrix_parent_inverse
        scale = mount[2][2]
        x, y = mount[0][0], mount[1][0]
        eps = scale * 1e-6
        if scale <= 0 or any(abs(v) > eps for v in (
            mount[0][2], mount[1][2], mount[2][0], mount[2][1],
            mount[0][1] + y, mount[1][1] - x, math.hypot(x, y) - scale,
        )):
            return
    animation = arm.animation_data
    if root.animation_data or arm.data.animation_data or (animation and animation.drivers):
        return
    action = animation.action if animation else None
    has_nla = bool(animation and animation.use_nla and animation.nla_tracks)
    local_spaces = {'LOCAL', 'LOCAL_WITH_PARENT', 'POSE'}
    for bone in arm.pose.bones:
        for constraint in bone.constraints:
            if constraint.mute and not has_nla and (not action or not action.fcurves.find(constraint.path_from_id('mute'))):
                continue
            if constraint.type == 'IK':
                if constraint.target != arm or constraint.pole_target not in (None, arm):
                    return
            elif constraint.type == 'DAMPED_TRACK' and constraint.target == arm and (
                constraint.owner_space == constraint.target_space == 'WORLD'
            ):
                continue
            elif constraint.type in {'LIMIT_LOCATION', 'LIMIT_ROTATION', 'LIMIT_SCALE'} and constraint.owner_space in local_spaces:
                continue
            elif not (getattr(constraint, 'target', None) == arm
                      and constraint.owner_space in local_spaces and constraint.target_space in local_spaces):
                return
    # Authored body/joint matrices are read from their parent and local basis.
    # A custom parent or driven physics object may still depend on world space.
    parents = set()
    for objects in (rig.rigidBodies(), rig.joints()):
        for obj in objects:
            if obj.animation_data or obj.parent_type != 'OBJECT':
                return
            parents.add(obj.parent)
    for parent in parents:
        while parent != root:
            if not parent or parent.constraints or parent.animation_data or parent.parent_type != 'OBJECT':
                return
            parent = parent.parent
    if stage:
        # Detach only this rig in the disposable simulation scene. A shared
        # stage may also parent cameras, lights or other characters.
        root.parent = None
        root.matrix_parent_inverse = Matrix.Identity(4)
        root.location.z = mount.translation.z + scale * root.location.z
        root.scale = root.scale * scale
    root.location.x = root.location.y = 0.0
    root.rotation_euler.z = 0.0
    bpy.context.view_layer.update()


def _limits(constraint, kind, side, factor=1):
    # Bullet treats lower > upper as a free axis. Keep angular sentinels within ±pi.
    free = 1.0 if side == "lower" else -1.0
    return ffi.Vec3(*(
        getattr(constraint, f"limit_{kind}_{axis}_{side}") * factor
        if getattr(constraint, f"use_limit_{kind}_{axis}") else free
        for axis in "xyz"
    ))


def _springs(constraint, switch, stiffness):
    return ffi.Vec3(*(
        strength if getattr(constraint, switch + axis) else 0.0
        for axis, strength in zip("xyz", stiffness)
    ))


def _active_joints(rig):
    active = []
    for obj in sorted(rig.joints(), key=lambda obj: obj.name):
        constraint = obj.rigid_body_constraint
        if constraint is None:
            raise ValueError("关节缺少刚体约束：" + obj.name)
        if constraint.enabled:
            active.append(obj)
    return active


def _set_kinematic_pose(solver, index, pose, offset):
    # The ABI's motion-state entry point takes Bullet coordinates. Preserve the
    # previous simulation transform so Bullet can derive the contact velocity.
    body = pose @ offset
    axes = (0, 2, 1)
    solver.set_body_target_basis(
        index, body.translation.xzy, [body[row][col] for row in axes for col in axes]
    )


def _descriptors(rig, arm, unit, active_joints):
    bodies = sorted(rig.rigidBodies(), key=lambda o: o.name)
    indices = {obj: i for i, obj in enumerate(bodies)}
    links, descriptors, joints, rotations, joint_rotations = [], [], [], [], []
    kinematic_offsets = {}
    for obj in bodies:
        rigid, data = obj.mmd_rigid, obj.rigid_body
        if data is None:
            raise ValueError("刚体缺少物理参数：" + obj.name)
        bone = arm.pose.bones.get(rigid.bone)
        if rigid.bone and bone is None:
            raise ValueError("找不到刚体绑定骨骼：" + rigid.bone)
        world = _authored(obj)
        scales = world.to_scale()
        if min(scales) <= 0 or max(scales) - min(scales) > max(scales) * 1e-4:
            raise ValueError("刚体含非均匀缩放，请先校正：" + obj.name)
        rest = arm.matrix_world @ bone.bone.matrix_local if bone else world
        mask = sum(1 << n for n, disabled in enumerate(rigid.collision_group_mask) if not disabled)
        mode = int(rigid.type)
        body_rest = _matrix_in_units(world, unit)
        bone_rest = _matrix_in_units(rest, unit)
        if bone and mode == 0:
            kinematic_offsets[len(descriptors)] = bone_rest.inverted() @ body_rest
        descriptors.append(
            ffi.BodyDesc(
                mode,
                {"SPHERE": 0, "BOX": 1, "CAPSULE": 2}[rigid.shape],
                ffi.matrix_to_transform(body_rest),
                ffi.matrix_to_transform(bone_rest),
                # Kinematic targets are submitted through the motion state.
                # Otherwise the native bone path overwrites the previous position.
                int(bone is not None and mode != 0),
                ffi.Vec3.from_value(Vector(rigid.size) * (scales.x / unit)),
                data.mass,
                data.linear_damping,
                data.angular_damping,
                data.restitution,
                data.friction,
                rigid.collision_group_number,
                mask,
            )
        )
        rotations.append(_euler(world))
        links.append((bone, mode))
    for obj in active_joints:
        c = obj.rigid_body_constraint
        if c.object1 not in indices or c.object2 not in indices:
            raise ValueError("关节两端没有完整连接到此角色：" + obj.name)
        world = _authored(obj)
        factor = world.to_scale().x / unit
        joints.append(
            ffi.JointDesc(
                indices[c.object1],
                indices[c.object2],
                ffi.matrix_to_transform(_matrix_in_units(world, unit)),
                _limits(c, "lin", "lower", factor),
                _limits(c, "lin", "upper", factor),
                _limits(c, "ang", "lower"),
                _limits(c, "ang", "upper"),
                _springs(c, "use_spring_", obj.mmd_joint.spring_linear),
                _springs(c, "use_spring_ang_", obj.mmd_joint.spring_angular),
            )
        )
        joint_rotations.append(_euler(world))
    if not any(b and mode for b, mode in links):
        raise ValueError("角色没有绑定到骨骼的动态刚体")
    return (
        ffi.Solver(
            descriptors, joints, 1.0, body_source_eulers=rotations, joint_source_eulers=joint_rotations
        ),
        links,
        kinematic_offsets,
    )


def _frame(scene, value):
    frame = math.floor(value + 1e-8)
    sub = max(0.0, value - frame)
    if scene.frame_current != frame or abs(scene.frame_subframe - sub) > 1e-7:
        scene.frame_set(frame, subframe=sub)


def _history_start(arm, start):
    """Include external controllers that move the character before a cropped bake."""
    first = start
    pending = [arm]
    seen = set()
    while pending:
        obj = pending.pop()
        if obj in seen:
            continue
        seen.add(obj)
        if obj.parent:
            pending.append(obj.parent)
        constraints = list(obj.constraints)
        if obj.pose:
            constraints.extend(c for bone in obj.pose.bones for c in bone.constraints)
        for constraint in constraints:
            target = getattr(constraint, 'target', None)
            if isinstance(target, bpy.types.Object):
                pending.append(target)
            pole = getattr(constraint, 'pole_target', None)
            if pole:
                pending.append(pole)
            if constraint.type == 'ARMATURE':
                pending.extend(item.target for item in constraint.targets if item.target)
        ad = obj.animation_data
        if not ad:
            continue
        if ad.action and ad.action.fcurves:
            first = min(first, math.floor(ad.action.curve_frame_range[0]))
        if ad.use_nla:
            tracks = [track for track in ad.nla_tracks if not track.mute]
            solo = [track for track in tracks if track.is_solo]
            for track in solo or tracks:
                for strip in track.strips:
                    if not strip.mute:
                        first = min(first, math.floor(strip.frame_start))
        for curve in ad.drivers:
            if not curve.mute:
                for variable in curve.driver.variables:
                    pending.extend(t.id for t in variable.targets if isinstance(t.id, bpy.types.Object))
    return first


def _chain_guard(rig, unit, joints):
    """Limit gross separation only on pendant branches of an anchored joint graph."""
    bodies = sorted(rig.rigidBodies(), key=lambda obj: obj.name)
    body_index = {obj: i for i, obj in enumerate(bodies)}
    neighbors = [set() for obj in bodies]
    anchored = {i for i, obj in enumerate(bodies) if obj.mmd_rigid.type != "1" or obj.rigid_body.mass <= 0}
    protected = set(anchored)
    for index, joint in enumerate(joints):
        c = joint.rigid_body_constraint
        a, b = body_index[c.object1], body_index[c.object2]
        if a == b:
            protected.add(a)
        neighbors[a].add((index, b))
        neighbors[b].add((index, a))
    reachable = set(anchored)
    pending = list(anchored)
    while pending:
        for _, other in neighbors[pending.pop()]:
            if other not in reachable:
                reachable.add(other)
                pending.append(other)

    leaves = deque(i for i in sorted(reachable - protected) if len(neighbors[i]) == 1)
    children = [[] for obj in bodies]
    watched, branches, signs, tolerances = [], [], [], []
    while leaves:
        child = leaves.popleft()
        index, parent = neighbors[child].pop()
        neighbors[parent].remove((index, child))
        children[parent].append(child)
        if parent not in protected and len(neighbors[parent]) == 1:
            leaves.append(parent)
        c = joints[index].rigid_body_constraint
        if not all(getattr(c, "use_limit_lin_" + axis) for axis in "xyz"):
            continue
        if any(
            getattr(c, "limit_lin_%s_%s" % (axis, side)) != 0 for axis in "xyz" for side in ("lower", "upper")
        ):
            continue
        a, b = c.object1, c.object2
        anchor = _authored(joints[index]).translation
        ma, mb = _authored(a), _authored(b)
        arms = (anchor - ma.translation).length + (anchor - mb.translation).length
        size = min(max(o.mmd_rigid.size) * m.to_scale().x for o, m in ((a, ma), (b, mb)))
        span = max(arms, size) / unit
        if span > 0:
            watched.append(index)
            branches.append(child)
            signs.append(1 if bodies[child] == b else -1)
            tolerances.append(span)
    watched = np.asarray(watched, dtype=np.intp)
    limits = np.asarray(tolerances)
    limits_squared = limits**2

    def stabilize(solver):
        # Native joint frames include two (position xyz, quaternion xyzw) records.
        states = np.frombuffer(solver.joint_states(), dtype=np.float32).reshape(-1, 14)
        delta = states[watched, :3] - states[watched, 7:10]
        lengths_squared = np.einsum("ij,ij->i", delta, delta)
        for k in np.flatnonzero(lengths_squared > limits_squared):
            excess = 1 - limits[k] / math.sqrt(lengths_squared[k])
            offset = Matrix.Translation(Vector(delta[k]) * (signs[k] * excess))
            branch = [branches[k]]
            while branch:
                i = branch.pop()
                solver.apply_world_delta(i, 1, offset)
                branch.extend(children[i])

    return stabilize if watched.size else None


def sample_reference(scene, root, start, end, directory, reference):
    """Read a recorded take on the disposable rig, keeping the live source action intact."""
    from mmd_tools.core.vmd.importer import VMDImporter

    rig = Model(root)
    arm = rig.armature()
    lookup = {}
    for bone in arm.pose.bones:
        if bone.is_mmd_shadow_bone:
            continue
        for name in {bone.name, bone.mmd_bone.name_j} - {''}:
            lookup[name] = bone if name not in lookup else None
    scale = root.get("mmd932_import_scale", root.empty_display_size * 0.2)
    importer = VMDImporter(filepath=reference["path"], scale=scale, frame_margin=0,
                           bone_mapper=lambda _: lookup)
    arm.animation_data_create().action = None
    if not importer.assign(arm) or not arm.animation_data.action:
        raise ValueError("文件中没有可匹配到当前角色的骨骼动作")
    action = arm.animation_data.action
    channels = {(fc.data_path, fc.array_index): fc for fc in action.fcurves}
    driven = {}
    for obj in sorted(rig.rigidBodies(), key=lambda obj: obj.name):
        rigid = obj.mmd_rigid
        if rigid.type != '0' and rigid.bone in arm.pose.bones:
            driven[rigid.bone] = int(rigid.type)
    tracks = []
    for name, mode in driven.items():
        bone = arm.pose.bones[name]
        rotation = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}.get(
            bone.rotation_mode, "rotation_euler")
        props = [(bone.path_from_id("location"), 3), (bone.path_from_id(rotation), len(getattr(bone, rotation)))]
        curves = [channels.get((path, axis)) for path, count in props for axis in range(count)]
        if all(curves):
            tracks.append((bone, mode, curves))
    if not tracks:
        raise ValueError("烘焙 VMD 没有匹配到当前角色的动态物理骨")
    fps = scene.render.fps / scene.render.fps_base
    spacing = fps / reference["rate"]
    origin = reference["origin"]
    # The standard importer puts VMD sample zero at Blender frame one.
    last_tick = int(round(action.curve_frame_range[1] - 1))
    first, last = max(start, origin), min(end, origin + last_tick * spacing)
    if last < first:
        raise ValueError("选定工程区间与这段 VMD 没有重叠，请检查文件采样率与起始帧")
    ticks = np.arange(math.ceil((first-origin)/spacing), math.floor((last-origin)/spacing)+1)
    frames = np.unique(np.concatenate(([first, last], origin + ticks * spacing,
                                      np.arange(math.ceil(first), math.floor(last)+1))).astype(np.float32))
    samples = 1 + (frames.astype(np.float64) - origin) / spacing
    values = np.zeros((len(frames), len(tracks), 7), dtype=np.float32)
    for index, (_, _, curves) in enumerate(tracks):
        for axis, fc in enumerate(curves):
            values[:, index, axis] = [fc.evaluate(t) for t in samples]
    if not np.isfinite(values).all():
        raise ValueError("烘焙 VMD 含非有限的骨骼变换")
    names = [b.name for b, _, _ in tracks]
    np.savez(directory / "curves.npz", frames=frames, values=values, names=names,
             modes=[b.rotation_mode for b, _, _ in tracks], body_modes=[m for _, m, _ in tracks],
             pinned_locations=[b.name for b, _, _ in tracks if not b.bone.use_connect])
    (directory / "matched.txt").write_text("已匹配 %d / %d 根动态骨" % (len(tracks), len(driven)), "utf8")


def sample(scene, root, start, end, directory, preview_stride=0):
    rig = Model(root)
    arm = rig.armature()
    if scene.rigidbody_world:
        scene.rigidbody_world.enabled = False
    if root.mmd_root.is_built:
        rig.clean()
    if any(c.name == "mmd_tools_rigid_track" and not c.mute for b in arm.pose.bones for c in b.constraints):
        raise ValueError("角色仍有旧物理跟踪约束，请先检查旧装配")
    origin = _history_start(arm, start) if root.mmd_root.physics932_use_history else start
    scene.frame_set(origin)
    _neutralize_stage_placement(root, arm, rig)
    unit = root.get("mmd932_import_scale", root.empty_display_size * 0.2) * arm.matrix_world.to_scale().x
    if not math.isfinite(unit) or unit <= 0:
        raise ValueError("模型导入缩放无效")
    joints = _active_joints(rig)
    solver, links, kinematic_offsets = _descriptors(rig, arm, unit, joints)
    try:
        solver.set_gravity((0, 0, -9.8))
        drivers = {bone.name: (i, mode) for i, (bone, mode) in enumerate(links) if bone and mode}
        bones = sorted(arm.pose.bones, key=lambda b: len(b.parent_recursive))
        names = list(drivers)
        order = {name: i for i, name in enumerate(names)}
        modes = [arm.pose.bones[n].rotation_mode for n in names]
        action = arm.animation_data.action if arm.animation_data else None
        animated_paths = {fc.data_path for fc in action.fcurves} if action else set()
        pinned = {
            b.name for b in bones if b.name in drivers and drivers[b.name][1] == 2
            and not b.bone.use_connect
            and (any(b.location) or b.path_from_id("location") in animated_paths)
        }
        count = min(end - start + 1, preview_stride + 1) if preview_stride else end - start + 1
        values = np.empty((count, len(names), 7), dtype=np.float32)
        block_start = start
        metadata = dict(names=names, modes=modes, body_modes=[drivers[n][1] for n in names],
                        pinned_locations=sorted(pinned))
        previous = {}
        fps = scene.render.fps / scene.render.fps_base

        stabilize = _chain_guard(rig, unit, joints) if root.mmd_root.physics932_stabilize_joints else None

        def step():
            solver.step(1 / 60, 1)
            if stabilize is not None:
                stabilize(solver)

        def set_target(index, posed):
            if index in kinematic_offsets:
                _set_kinematic_pose(solver, index, posed, kinematic_offsets[index])
            else:
                solver.set_bone_target(index, posed)

        # A displaced mode-2 bone at frame one also moves its children's
        # initial rigid bodies. Starting them there gives the chain a false impulse.
        origin_offsets = {}
        if any(any(arm.pose.bones[n].location) for n in pinned):
            for b in bones:
                offset = origin_offsets.get(b.parent.name) if b.parent else None
                if b.name in pinned and any(b.location):
                    attachment = _attachment_position(b, b.parent.matrix if b.parent else None)
                    own_offset = attachment - b.matrix.translation
                    offset = own_offset if offset is None else offset + own_offset
                if offset is not None:
                    origin_offsets[b.name] = offset
        options = root.mmd_root
        preroll = options.physics932_preroll_frames if options.physics932_use_rest_transition else 0
        if preroll:
            _prepare_first_pose(arm, bones, links, origin_offsets, unit, preroll, set_target, step)
        else:
            for i, (bone, mode) in enumerate(links):
                if bone:
                    pose = bone.matrix.copy()
                    if bone.name in origin_offsets:
                        pose.translation += origin_offsets[bone.name]
                    posed = _matrix_in_units(arm.matrix_world @ pose, unit)
                    rest = _matrix_in_units(arm.matrix_world @ bone.bone.matrix_local, unit)
                    solver.apply_world_delta(i, 1, posed @ rest.inverted())
                    set_target(i, posed)

        def targets():
            transforms = solver.bone_transforms()
            out = {}
            for name, (i, mode) in drivers.items():
                position, rotation = ffi.transform_to_components(transforms[i])
                out[name] = Matrix.LocRotScale(Vector(position) * unit, Quaternion(rotation), None)
            return out

        # Keep the authored pose fixed before the first output sample. Use the
        # same 60 Hz clock for every scene frame rate.
        warmup_steps = 0 if options.physics932_use_rest_transition else math.floor(options.physics932_warmup_seconds * 60 + 0.5)
        for _ in range(warmup_steps):
            step()

        current = targets()
        last = current
        tick = 0
        for frame in range(start, end + 1):
            tick_time = (frame - origin) * 60.0 / fps
            output_tick = math.ceil(tick_time - 1e-8)
            while tick < output_tick:
                tick += 1
                time = origin + tick * fps / 60.0
                _frame(scene, time)
                for i, (bone, mode) in enumerate(links):
                    if bone:
                        set_target(i, _matrix_in_units(arm.matrix_world @ bone.matrix, unit))
                step()
                if tick >= output_tick - 1:
                    last, current = current, targets()
                elif frame == start and tick % 120 == 0:
                    (directory / "history").write_text(str(math.floor(time)), "ascii")
            _frame(scene, frame)
            fraction = min(1.0, max(0.0, 1 + tick_time - tick))
            inv = arm.matrix_world.inverted()
            resolved = {}
            for bone in bones:
                parent = bone.parent
                matrix = bone.matrix.copy()
                if parent:
                    matrix = resolved[parent.name] @ parent.matrix.inverted_safe() @ matrix
                name = bone.name
                if name in drivers:
                    physical = (
                        current[name] if fraction >= 1 - 1e-7 else last[name].lerp(current[name], fraction)
                    )
                    physical = inv @ physical
                    # Connected heads follow their parent's tail on playback. Children
                    # must be converted relative to that same reachable parent pose.
                    args = (
                        dict(
                            parent_matrix=resolved[parent.name], parent_matrix_local=parent.bone.matrix_local
                        )
                        if parent
                        else {}
                    )
                    loc = matrix.translation if bone.bone.use_connect or drivers[name][1] == 2 else physical.translation
                    if name in pinned and any(bone.location):
                        # MMD's physics + bone alignment mode discards the bone's
                        # own displacement. Keep its rest attachment on the posed parent.
                        loc = _attachment_position(bone, resolved[parent.name] if parent else None)
                    matrix = Matrix.LocRotScale(loc, physical.to_quaternion(), matrix.to_scale())
                    basis = bone.bone.convert_local_to_pose(
                        matrix, bone.bone.matrix_local, invert=True, **args
                    )
                    loc, rot, _ = basis.decompose()
                    if name in pinned:
                        loc.zero()
                    if bone.rotation_mode == "QUATERNION":
                        if name in previous:
                            rot.make_compatible(previous[name])
                        previous[name] = rot.copy()
                        channels = tuple(rot)
                    elif bone.rotation_mode == "AXIS_ANGLE":
                        if name in previous:
                            rot.make_compatible(previous[name])
                        previous[name] = rot.copy()
                        axis, angle = rot.to_axis_angle()
                        channels = (angle, *axis)
                    else:
                        eu = (
                            rot.to_euler(bone.rotation_mode, previous[name])
                            if name in previous
                            else rot.to_euler(bone.rotation_mode)
                        )
                        previous[name] = eu.copy()
                        channels = (*eu, 0)
                    values[frame - block_start, order[name]] = (*loc, *channels)
                resolved[name] = matrix
            if preview_stride and (frame - block_start == preview_stride or frame == end):
                block = values[: frame - block_start + 1]
                if not np.isfinite(block).all():
                    raise ValueError("物理结果含非有限数值")
                pending = directory / "pending.npz"
                np.savez(pending, values=block, **metadata)
                pending.replace(directory / ("frames-%d.npz" % (block_start - start)))
                # One shared frame preserves interpolation across block boundaries.
                values[0] = block[-1]
                block_start = frame
            if frame % 10 == 0:
                (directory / "progress").write_text(str(frame), "ascii")
        if not preview_stride:
            if not np.isfinite(values).all():
                raise ValueError("物理结果含非有限数值")
            np.savez(directory / "curves.npz", values=values, **metadata)
    finally:
        solver.close()
