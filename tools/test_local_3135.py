"""Frame-range regression: a two-person MMD shot on a reused, animated stage."""
from pathlib import Path
from tempfile import TemporaryDirectory
import runpy
import sys

import addon_utils
import bpy
from mmd_tools.core.camera import MMDCamera

fixtures = runpy.run_path(str(Path(__file__).with_name('test_local_3133.py')))
select = fixtures['select']


def test(folder):
    scene = bpy.context.scene
    scene.frame_start = 102
    scene.render.fps = 60
    camera = scene.camera
    MMDCamera.convertToMMDCamera(camera)
    camera.parent.keyframe_insert(data_path='location', frame=718)
    backup = bpy.data.objects.new('B', bpy.data.cameras.new('B'))
    scene.collection.objects.link(backup)
    MMDCamera.convertToMMDCamera(backup)
    backup.parent.keyframe_insert(data_path='location', frame=2052)
    light = scene.objects['Light']
    light.data.keyframe_insert(data_path='energy', frame=6885)
    light.keyframe_insert(data_path='scale', frame=6814)
    helper = bpy.data.objects.new('Support', None)
    scene.collection.objects.link(helper)
    helper.hide_render = True
    helper.keyframe_insert(data_path='location', frame=1107)
    left, left_arm, _ = fixtures['role']('Left')
    right, right_arm, _ = fixtures['role']('Right')
    unused, spare, mesh = fixtures['role']('Previous')
    scene.objects['Cube'].keyframe_insert(data_path='scale', frame=857)
    spare.keyframe_insert(data_path='location', frame=1262)
    mesh.data.shape_keys.key_blocks['blink'].keyframe_insert(data_path='value', frame=1214)
    muted = bpy.data.collections.new('Off-stage')
    scene.collection.children.link(muted)
    for obj in (unused, spare, mesh):
        muted.objects.link(obj)
        for coll in list(obj.users_collection):
            if coll != muted:
                coll.objects.unlink(obj)
    muted.hide_render = True
    bpy.context.view_layer.update()

    def body(name, end):
        source = fixtures['motion'](folder, name, display=[(0, 1), (15, 0), (91, 1)])
        raw = bytearray(source.read_bytes())
        raw[180:184] = end.to_bytes(4, 'little')
        source.write_bytes(raw)
        return source

    def load(target, source, expected, update=True):
        select(target)
        assert bpy.ops.mmd_tools.import_vmd(filepath=str(source), bridge_bake=False,
                  bridge_source_rate='30', convert_to_60fps=True, margin=50,
                  import_motion_audio=False, update_scene_settings=update) == {'FINISHED'}
        assert (scene.frame_start, scene.frame_end, scene.render.fps) == (102, expected, 60), scene.frame_end

    def manual(expected):
        assert bpy.ops.mmd_tools.set_frame_range() == {'FINISHED'}
        assert scene.frame_end == expected and scene.frame_start == 102, scene.frame_end

    first, second = body('one', 266), body('two', 308)
    load(left, first, 718)
    load(right, second, 718)
    assert left_arm.animation_data.action.curve_frame_range[1] == 634
    assert right_arm.animation_data.action.curve_frame_range[1] == 718
    manual(718)
    mark = scene.timeline_markers.new('ShotB', frame=512)
    mark.camera = backup
    manual(2052)
    scene.timeline_markers.remove(mark)
    scene.camera = camera
    manual(718)
    muted.hide_render = False
    manual(1262)
    layer = bpy.context.view_layer.layer_collection.children[muted.name]
    layer.exclude = True
    manual(718)
    layer.exclude = False
    muted.hide_render = True
    # Hiding a performer by a display key is temporary. Keep its other keys.
    load(right_arm, body('long', 4300), 8702)
    scene.frame_set(150)
    load(left, first, 8702)
    load(right, second, 718)
    scene.frame_end = 725
    load(left, first, 725, update=False)
    manual(718)
    assert light.data.animation_data.action.fcurves[0].keyframe_points[0].co.x == 6885
    assert backup.parent.animation_data.action.fcurves[0].keyframe_points[0].co.x == 2052
    print('STAGE_RANGE_3135_PASS', flush=True)


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv and not bpy.data.filepath
    assert bpy.app.version[:2] == (3, 6) and addon_utils.check('mmd_tools')[1]
    with TemporaryDirectory() as temp:
        test(Path(temp))
