"""Factory-startup Blender 3.6 regression. Run after enabling this add-on in a disposable profile."""
import sys
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import bpy
import addon_utils
from mmd_tools.core import pmx
from mmd_tools.core.model import Model
from mmd_tools.core.vmd import bridge_timing as t
from mmd_tools.operators import bridge_bake
from mmd_tools.operators.fileio import ExportPmx


def motion(folder, name, bone=b'body', face=(), display=()):
    b = b''.join(struct.pack('<15sI7f64s', bone, frame, frame * 0.1, 0, 0, 0, 0, 0, 1, t._LINEAR_ON)
                 for frame in (0, 100)) if bone else b''
    m = b''.join(struct.pack('<15sIf', b'blink', f, w) for f, w in face)
    d = b''.join(struct.pack('<IBI', f, flag, 0) for f, flag in display)
    p = folder / (name + '.vmd')
    p.write_bytes(b'Vocaloid Motion Data 0002'.ljust(50, bytes(1)) +
                  t.counted(b, 111) + t.counted(m, 23) + bytes(12) + t.counted(d, 9))
    return p


def role(name):
    rig = Model.create(name, add_root_bone=True)
    arm, root = rig.armature(), rig.rootObject()
    bone = arm.pose.bones[0]
    bone.name = bone.mmd_bone.name_j = 'body'
    mesh = bpy.data.objects['Cube'].copy()
    mesh.data = mesh.data.copy()
    bpy.context.collection.objects.link(mesh)
    mesh.parent = arm
    mesh.shape_key_add(name='Basis')
    mesh.shape_key_add(name='blink').data[0].co.x += .2
    root.mmd_root.vertex_morphs.add().name = 'blink'
    return root, arm, mesh


def select(obj, *others):
    for current in bpy.context.selected_objects:
        current.select_set(False)
    for item in (obj, *others):
        item.select_set(True)
    bpy.context.view_layer.objects.active = obj


def run(folder):
    scene = bpy.context.scene
    body = motion(folder, 'body', face=[(0, 1), (12, 0)], display=[(0, 1), (6, 0), (9, 1)])
    face = motion(folder, 'face', None, [(0, .75), (10, .25)])
    wrong = motion(folder, 'other', b'unrelated', display=[(0, 1)])
    root, arm, mesh = role('A:B')
    extra = mesh.copy()
    extra.data = mesh.data.copy()
    bpy.context.collection.objects.link(extra)
    extra.hide_render = extra.hide_viewport = True
    other, _, _ = role('A?B')
    select(root)

    def load(*files, **options):
        return bpy.ops.mmd_tools.import_vmd(
            directory=str(folder), files=[{'name': f.name} for f in files], filepath=str(files[0]),
            use_NLA=options.get('nla', False), convert_to_60fps=options.get('double', False),
            bridge_source_rate='30', margin=0, update_scene_settings=True, bridge_bake=False,
            import_motion_audio=False, use_pose_mode=False, bridge_result_file='', bridge_cut_source='')

    arm.location.y = 1.
    arm.keyframe_insert(data_path='location', index=1, frame=4)
    arm.location.y = 4.
    arm.keyframe_insert(data_path='location', index=1, frame=40)
    assert load(body, face, double=True) == {'FINISHED'}
    assert bridge_bake._sidebar_input(root, body).kind == 'current'
    fc = arm.animation_data.action.fcurves.find('location', index=1)
    assert [k.co.x for k in fc.keyframe_points] == [4, 40]
    scene.frame_set(2)
    assert extra.hide_render and extra.hide_viewport and not mesh.hide_render
    old = root.animation_data.action
    assert load(wrong) == {'CANCELLED'} and root.animation_data.action == old
    assert load(body) == {'FINISHED'} and load(face) == {'FINISHED'} and scene.frame_end == 101
    assert load(motion(folder, 'plain')) == {'FINISHED'}
    assert extra.hide_render and extra.hide_viewport and not mesh.hide_render

    props = root.mmd_root
    props.active_morph_type = 'group_morphs'
    group = props.group_morphs.add()
    group.name = 'SMILING'
    ref = group.data.add()
    ref.morph_type, ref.name, ref.factor = 'vertex_morphs', 'blink', .5
    props.active_morph = 0
    assert bpy.ops.mmd_tools.convert_group_morph_to_vertex_morph() == {'FINISHED'}
    assert 'SMILING' in props.vertex_morphs and 'SMILIN' not in props.vertex_morphs

    roots = []
    def capture(op, context, item):
        roots.append(Path(op.filepath))
        return {'FINISHED'}
    select(root, other)
    with patch.object(ExportPmx, '_do_execute', capture):
        assert bpy.ops.mmd_tools.export_pmx(filepath=str(folder/'batch.pmx')) == {'FINISHED'}
    assert len(set(roots)) == 2
    dst = folder / 'guard.pmx'
    dst.write_bytes(b'KEEP')
    with patch.object(pmx.Model, 'save', side_effect=OSError('mock write failure')):
        try:
            pmx.save(str(dst), pmx.Model())
        except OSError:
            pass
        else:
            raise AssertionError('failure not simulated')
    assert dst.read_bytes() == b'KEEP'

    select(other)
    dest = folder/'nla.vmd'
    dest.write_bytes(b'KEEP')
    try:
        assert bpy.ops.mmd_tools.export_vmd(filepath=str(dest)) == {'CANCELLED'}
    except RuntimeError as error:
        assert '关键帧' in str(error)
    assert dest.read_bytes() == b'KEEP'
    scene.frame_set(1)
    assert load(body, nla=True) == {'FINISHED'}
    scene.frame_set(8, subframe=.25)
    assert bpy.ops.mmd_tools.export_vmd(filepath=str(dest), use_frame_range=False) == {'FINISHED'}
    blocks, props = t.split_character(dest.read_bytes())
    assert blocks[0] and blocks[1] and props
    assert scene.frame_current == 8 and scene.frame_subframe == .25
    print('LOCAL_3133_EIGHT_REGRESSIONS_PASS', flush=True)


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv and not bpy.data.filepath
    assert bpy.app.version[:2] == (3, 6) and addon_utils.check('mmd_tools')[1]
    with TemporaryDirectory() as temp:
        run(Path(temp))
