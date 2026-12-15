"""Build editable vertex keys from PMX bone and group morphs."""
from contextlib import contextmanager, ExitStack
from uuid import uuid4
from mmd_tools.utils import uniqueName

import bpy
import numpy as np
from mathutils import Matrix

from mmd_tools.properties.morph import rename_morph
from mmd_tools.bpyutils import activate_layer_collection


def _coords(points):
    result = np.empty((len(points), 3), dtype=np.float32)
    points.foreach_get('co', result.ravel())
    return result


def _remove_new_key(obj, key):
    # Blender 3.6 keeps a driver's F-Curve when the driven key is removed.
    key.driver_remove('value')
    obj.shape_key_remove(key)


@contextmanager
def _bone_sampler(context, rig, meshes):
    """Evaluate a neutral armature in mesh-local coordinates without stopping a live Action."""
    source = rig.armature()
    with ExitStack() as cleanup:
        def link_copy(obj):
            copy = obj.copy()
            cleanup.callback(bpy.data.objects.remove, copy, do_unlink=True)
            copy.animation_data_clear()
            copy.parent = None
            for con in list(copy.constraints):
                copy.constraints.remove(con)
            copy.matrix_world = obj.matrix_world.copy()
            copy.hide_viewport = False
            copy.hide_render = True
            context.scene.collection.objects.link(copy)
            return copy

        arm_data = source.data.copy()
        cleanup.callback(bpy.data.armatures.remove, arm_data)
        arm = link_copy(source)
        arm.data = arm_data
        arm_data.pose_position = 'POSE'
        for pb in arm.pose.bones:
            pb.matrix_basis = Matrix.Identity(4)
            for con in list(pb.constraints):
                if con.name.startswith('mmd_bind'):
                    pb.constraints.remove(con)
                    continue
                for prop in ('target', 'pole_target'):
                    target = getattr(con, prop, None)
                    if target == source:
                        setattr(con, prop, arm)
                    elif target is not None:
                        con.mute = True
        copies = []
        for mesh in meshes:
            mod = next((m for m in mesh.modifiers if m.type == 'ARMATURE' and m.object == source), None)
            if mod is None:
                continue
            copy = link_copy(mesh)
            copy.show_only_shape_key = True
            copy.active_shape_key_index = 0
            for m in list(copy.modifiers):
                if m.name == mod.name:
                    m.object = arm
                    m.show_viewport = True
                else:
                    copy.modifiers.remove(m)
            copies.append((mesh, copy))
        if not copies:
            raise ValueError('模型没有使用角色骨架修改器的网格。')
        def evaluated():
            context.view_layer.update()
            dg = context.evaluated_depsgraph_get()
            return {mesh: _coords(copy.evaluated_get(dg).data.vertices) for mesh, copy in copies}
        neutral = evaluated()
        def sample(morph):
            posed = []
            try:
                for offset in morph.data:
                    pb = arm.pose.bones.get(offset.bone)
                    if pb is not None:
                        pb.matrix_basis = pb.matrix_basis @ offset.rotation.to_matrix().to_4x4()
                        pb.location += offset.location
                        posed.append(pb)
                if not posed:
                    raise ValueError('表情没有匹配到骨骼：' + morph.name)
                return {mesh: xyz - neutral[mesh] for mesh, xyz in evaluated().items()}
            finally:
                for pb in posed:
                    pb.matrix_basis = Matrix.Identity(4)
        yield sample


def _group_offsets(meshes, morph):
    result = {}
    # Upstream sets each child slider to its factor before making the mixed
    # key. Blender clamps assignments to the slider range. A repeated child
    # therefore uses the last factor.
    factors = {ref.name: ref.factor for ref in morph.data if ref.morph_type == 'vertex_morphs'}
    for obj in meshes:
        keys = obj.data.shape_keys
        if not keys:
            continue
        delta = np.zeros((len(obj.data.vertices), 3), dtype=np.float32)
        for name, factor in factors.items():
            key = keys.key_blocks.get(name)
            if key is None or key.mute:
                continue
            displacement = _coords(key.data) - _coords(key.relative_key.data)
            group = obj.vertex_groups.get(key.vertex_group)
            if group:
                weights = np.fromiter((next((g.weight for g in v.groups if g.group == group.index), 0.0)
                                       for v in obj.data.vertices), dtype=np.float32)
                displacement *= weights[:, None]
            delta += min(key.slider_max, max(key.slider_min, factor)) * displacement
        result[obj] = delta
    return result


_PAIR = '_mmd_vertex_conversion_pair_v1'


def _plan_names(root, meshes, kind, names, suffix):
    sources = getattr(root, kind)
    existing = {m.name for m in root.vertex_morphs}
    existing.update(k.name for o in meshes if o.data.shape_keys for k in o.data.shape_keys.key_blocks)
    reserved = existing | {m.name for attr in ('bone_morphs', 'group_morphs', 'material_morphs', 'uv_morphs')
                           for m in getattr(root, attr)}
    planned, skipped = [], []
    for name in names:
        source = sources[name]
        token = source.get(_PAIR)
        if token:
            # A recognizable suffix is never proof of an earlier conversion.
            matches = [m for m in root.vertex_morphs if m.get(_PAIR) == token]
            if (len(matches) != 1 or sum(m.get(_PAIR) == token for m in sources) != 1
                    or matches[0].name == name):
                skipped.append(name)
                continue
            planned.append((name, matches[0].name, None))
        else:
            if not name or name in existing or len(name.encode('utf8')) > 63:
                skipped.append(name)
                continue
            renamed = uniqueName(name + suffix, reserved)
            reserved.add(renamed)
            existing.add(name)
            planned.append((name, name, renamed))
    return planned, skipped


def convert(context, rig, kind, names):
    root = rig.rootObject().mmd_root
    sources = getattr(root, kind)
    bone = kind == 'bone_morphs'
    suffix = 'B' if bone else 'G'
    meshes = list(rig.meshes())
    mesh_set = set(meshes)
    data_set = {o.data for o in meshes}
    if any(o.type == 'MESH' and o.data in data_set and o not in mesh_set for o in bpy.data.objects):
        raise ValueError('此模型与其他角色共享网格。请先将网格设为单用户，再转换表情。')
    if any(data.library for data in [rig.rootObject(), *meshes, *data_set]):
        raise ValueError('链接的模型数据只读。')
    targets, skipped = _plan_names(root, meshes, kind, names, suffix)
    if not targets:
        return skipped
    bound = rig.morph_slider.placeholder(binded=True)
    settings = root.morph_panel_show_settings
    def refresh_binding():
        with activate_layer_collection(rig.rootObject()):
            rig.morph_slider.bind()

    plans = []
    # Finish validation and sample every shape before changing the original rig.
    with ExitStack() as scratch:
        sample = scratch.enter_context(_bone_sampler(context, rig, meshes)) if bone else None
        for name, target, renamed in targets:
            source = sources[name]
            offsets = sample(source) if bone else _group_offsets(meshes, source)
            if not offsets:
                raise ValueError('表情没有可转换的网格：' + name)
            unique = {}
            for obj, delta in offsets.items():
                keys = obj.data.shape_keys
                if keys and (not keys.use_relative or keys.reference_key.name == target):
                    raise ValueError('目标网格使用绝对形态键或目标与基础形态键同名：' + obj.name)
                if obj.data in unique:
                    if not np.allclose(unique[obj.data][1], delta, rtol=0, atol=1e-6):
                        raise ValueError('共享网格的实例产生了不同的变形：' + obj.name)
                else:
                    unique[obj.data] = (obj, delta)
            plans.append((name, target, renamed, list(unique.values())))

    old_type, old_index = root.active_morph_type, root.active_morph
    frame = root.display_item_frames.get('表情')
    # Binding can add sliders and change a mesh's active shape display.
    old_sliders = {k.as_pointer() for k in bound.data.shape_keys.key_blocks} if bound else set()
    old_display = [(obj, obj.show_only_shape_key, obj.active_shape_key_index) for obj in meshes]
    with ExitStack() as undo:
        if frame:
            undo.callback(setattr, frame, 'active_item', frame.active_item)
            undo.callback(setattr, root, 'active_display_item_frame', root.active_display_item_frame)
        undo.callback(setattr, root, 'active_morph', old_index)
        undo.callback(setattr, root, 'active_morph_type', old_type)
        try:
            for name, target, renamed, changes in plans:
                source = sources[name]
                mixed = not bone and any(ref.morph_type != 'vertex_morphs' for ref in source.data)
                if renamed is not None:
                    # Pure morphs can keep using the original animated slider.
                    # Mixed groups retain the full animated group on the suffixed slider.
                    rename_morph(source, renamed, rename_slider=mixed)
                    undo.callback(rename_morph, source, name, rename_slider=mixed)
                for obj, delta in changes:
                    if not obj.data.shape_keys:
                        basis = obj.shape_key_add(name='Basis', from_mix=False)
                        undo.callback(obj.shape_key_remove, basis)
                    keys = obj.data.shape_keys
                    key = keys.key_blocks.get(target)
                    if key is None:
                        key = obj.shape_key_add(name=target, from_mix=False)
                        undo.callback(_remove_new_key, obj, key)
                        if key.name != target:
                            raise ValueError('无法保留表情原名：' + target)
                    else:
                        undo.callback(key.data.foreach_set, 'co', _coords(key.data).ravel())
                    xyz = _coords(key.relative_key.data) + delta
                    key.data.foreach_set('co', xyz.ravel())
                    obj.data.update()
                if target not in root.vertex_morphs:
                    index = len(root.vertex_morphs)
                    meta = root.vertex_morphs.add()
                    undo.callback(root.vertex_morphs.remove, index)
                    meta.name, meta.name_e, meta.category = target, source.name_e, source.category
                    if renamed is not None:
                        source[_PAIR] = meta[_PAIR] = uuid4().hex
                        undo.callback(source.__delitem__, _PAIR)
                if frame and not any(i.type == 'MORPH' and i.morph_type == 'vertex_morphs'
                                     and i.name == target for i in frame.data):
                    idx = len(frame.data)
                    item = frame.data.add()
                    undo.callback(frame.data.remove, idx)
                    item.type, item.morph_type, item.name = 'MORPH', 'vertex_morphs', target
            if bound:
                refresh_binding()
            target = plans[-1][1]
            root.active_morph_type = 'vertex_morphs'
            root.active_morph = root.vertex_morphs.find(target)
            if frame:
                frame.active_item = next(i for i, item in enumerate(frame.data) if item.type == 'MORPH'
                                         and item.morph_type == 'vertex_morphs' and item.name == target)
                root.active_display_item_frame = root.display_item_frames.find(frame.name)
        except Exception:
            if bound:
                for key in list(bound.data.shape_keys.key_blocks)[::-1]:
                    if key.as_pointer() not in old_sliders:
                        bound.shape_key_remove(key)
            undo.close()
            if bound:
                refresh_binding()
            raise
        finally:
            root.morph_panel_show_settings = settings
            for obj, show_only, active_key in old_display:
                obj.active_shape_key_index = active_key
                obj.show_only_shape_key = show_only
        undo.pop_all()
    context.view_layer.update()
    return skipped
