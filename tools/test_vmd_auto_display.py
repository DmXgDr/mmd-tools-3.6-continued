"""Blender 3.6 background regression; enable mmd_tools before running this script."""
from pathlib import Path
import struct
import tempfile
import bpy
from mmd_tools.core.model import Model

def exercise(folder):
    rig = Model.create('Display test', add_root_bone=True)
    arm, root = rig.armature(), rig.rootObject()
    bone = arm.pose.bones[0]
    bone.mmd_bone.name_j = bone.name = 'test'
    mesh = bpy.data.objects.new('test mesh', bpy.data.meshes.new('mesh'))
    bpy.context.collection.objects.link(mesh)
    mesh.parent = arm

    def load(states):
        path = folder / 'test.vmd'
        bone_rec = struct.pack('<15sI7f64s', b'test', 0, 0, 0, 0, 0, 0, 0, 1, bytes(64))
        path.write_bytes(b'Vocaloid Motion Data 0002'.ljust(50, bytes(1)) + struct.pack('<I', 1)
                         + bone_rec + bytes(16) + struct.pack('<I', len(states))
                         + b''.join(struct.pack('<IBI', t, v, 0) for t, v in states))
        bpy.ops.object.select_all(action='DESELECT')
        root.select_set(True)
        bpy.context.view_layer.objects.active = root
        assert bpy.ops.mmd_tools.import_vmd(filepath=str(path), margin=0, convert_to_60fps=False,
                                           update_scene_settings=False, import_motion_audio=False) == {'FINISHED'}

    for states, switch, visible in [([(0, 1), (4, 0)], True, False), ([], False, True),
                                    ([(0, 0)], False, False), ([(0, 1), (4, 1)], True, True)]:
        load(states)
        bpy.context.scene.frame_set(5)
        bpy.context.view_layer.update()
        assert root.mmd_root.use_property_driver == switch and mesh.visible_get() == visible
        assert mesh.hide_render != visible
    print('VMD_AUTO_DISPLAY_PASS')

if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp))
