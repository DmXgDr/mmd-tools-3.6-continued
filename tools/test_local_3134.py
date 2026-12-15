"""Run in Blender 3.6 factory startup after enabling this build in a disposable profile."""
import hashlib
import math
import os
from pathlib import Path
import runpy
import struct
import sys
from tempfile import TemporaryDirectory

import addon_utils
import bpy
from mmd_tools.core import vmd
from mmd_tools.core.model import Model
from mmd_tools.core.vmd import bridge_timing as timing
from mmd_tools.operators import bridge_bake as bridge
from mmd_tools.operators.bridge_motion_names import normalize

fixtures = runpy.run_path(str(Path(__file__).with_name('test_local_3133.py')))
select = fixtures['select']


def check_names(rig, folder):
    field = struct.Struct('<15s')
    p = fixtures['motion'](folder, 'renamed', b'old', face=[(4, .75)])
    ik = struct.pack('<IIBI20sB', 1, 7, 1, 1, b'old', 1)
    raw = p.read_bytes()[:-4] + ik + b'extra'
    p.write_bytes(raw)
    aliases = {'old': {'body'}}
    target = normalize(p, folder, rig, aliases, {}, require_match=True)
    assert p.read_bytes() == raw and target != p
    assert target.read_bytes() == raw.replace(field.pack(b'old'), field.pack(b'body'))
    # The wire name must match the mapper used on the return trip.
    target = normalize(p, folder, rig, aliases, {'use_mirror': True}, {'private': 'body'}, require_match=True)
    assert target.read_bytes() == raw.replace(field.pack(b'old'), field.pack(b'private'))
    assert p.read_bytes() == raw

    def reject(data, table, message):
        try:
            normalize(p, folder, rig, table, {}, raw=data, require_match=True)
        except ValueError as exc:
            assert message in str(exc), str(exc)
        else:
            raise AssertionError(message)

    reject(raw, {}, '没有匹配')
    reject(raw[:-7], aliases, '不完整')
    reject(raw, {'old': {'body', 'other'}}, '多个骨骼')
    reject(raw[:165] + field.pack(b'body') + raw[180:], aliases, '新旧两种名称')
    reject(raw, {'old': {'A' * 16}}, '缩短名称')
    only_bones = raw[:54 + 2 * 111]
    res = normalize(p, folder, rig, aliases, {}, raw=only_bones, require_match=True)
    assert res.read_bytes() == only_bones.replace(field.pack(b'old'), field.pack(b'body'))
    print('NAMES_IK_WIRE_COLLISIONS_OK')


def check_motion(root, folder):
    p = fixtures['motion'](folder, 'body', face=[(0, 1), (4, 0)])
    raw = p.read_bytes()
    # Hash skipped morph records and any trailing bytes, not just the parsed tracks.
    clip = vmd.File()
    clip.load(filepath=str(p), sections={'bone'}, fingerprint=True)
    assert clip.source_digest == timing.motion_hash(raw).hexdigest()
    assert not clip.shapeKeyAnimation
    select(root)
    assert bpy.ops.mmd_tools.import_vmd(filepath=str(p), margin=0, bridge_bake=False,
                                        import_motion_audio=False) == {'FINISHED'}
    assert root['_bridge_source_digest'] == clip.source_digest
    payload = {}
    assert bridge._sidebar_input(root, p, payload=payload).kind == 'file'
    assert payload['raw'] == raw
    assert normalize(p, folder, Model(root), {}, {}, raw=payload['raw'], require_match=True) == p
    assert not (folder/'names.vmd').exists()
    stamp = p.stat()
    p.write_bytes(raw[:73] + struct.pack('<f', 123) + raw[77:])
    os.utime(p, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert bridge._sidebar_input(root, p, payload={}).kind == 'current'
    other = fixtures['motion'](folder, 'selected')
    assert bridge._sidebar_input(root, other).kind == 'file'
    p.write_bytes(raw)
    assert bridge._sidebar_input(root, p).kind == 'file'
    # Legacy edit cache paths used SHA-256; damaged and missing caches are not reused.
    legacy = folder/(hashlib.sha256(raw).hexdigest() + '.vmd')
    legacy.write_bytes(raw)
    root['_bridge_cached_input'] = str(legacy)
    assert bridge._sidebar_input(root, p).kind == 'cache'
    legacy.write_bytes(raw[:-4])
    assert bridge._sidebar_input(root, p).kind == 'current'
    legacy.unlink()
    assert bridge._sidebar_input(root, p).kind == 'current'
    print('SOURCE_CONTENT_AND_CACHE_OK')


def check_camera(root, folder):
    scene = bpy.context.scene
    cam = scene.camera
    clip = vmd.File()
    clip.header = vmd.Header()
    clip.header.model_name = 'camera'
    clip.cameraAnimation = vmd.CameraAnimation()
    for frame, angle in ((0, 30), (15, 60), (30, 45)):
        k = vmd.CameraKeyFrameKey()
        k.frame_number, k.angle, k.distance = frame, angle, -100
        k.location = k.rotation = (0, 0, 0)
        k.persp = True
        k.interp = [20, 107, 20, 107] * 6
        clip.cameraAnimation.append(k)
    p = folder/'camera.vmd'
    clip.save(filepath=str(p))

    def run(operator, expected, **kwargs):
        assert operator(filepath=str(p), **kwargs) == {'FINISHED'}
        assert scene.camera == cam
        curve = cam.parent.animation_data.action.fcurves.find('mmd_camera.angle')
        frames = [key.co.x for key in curve.keyframe_points]
        assert frames == expected[0] and scene.render.fps == expected[1], (operator, frames, scene.render.fps)
        for frame, deg in zip(frames, (30, 60, 45)):
            scene.frame_set(int(frame))
            assert abs(cam.location.y - expected[2]) < .0001, cam.location.y
            target = cam.data.sensor_height / (2 * math.tan(math.radians(deg)/2))
            assert abs(cam.data.lens - target) < .0001 and not cam.data.dof.use_dof
            driver = cam.data.animation_data.drivers.find('lens').driver
            assert driver.is_valid and driver.variables['sensor_height'].targets[0].id == cam.parent

    select(root)
    need = ([46, 61, 76], 60, -10)
    args = dict(scale=.1, margin=22, bridge_source_rate='60', convert_to_60fps=True)
    run(bpy.ops.mmd_tools.import_vmd, need, **args)
    run(bpy.ops.mmd_tools_drop.import_vmd, need, **args)
    run(bpy.ops.mmd_tools.import_vmd, ([1, 16, 31], 30, -9), **args,
        cam_scale=.09, cam_margin=0, cam_bridge_source_rate='30', cam_convert_to_60fps=False)
    run(bpy.ops.mmd_tools.import_vmd, need, cam_scale=.1, cam_margin=22,
        cam_bridge_source_rate='60', cam_motion_timeline_fps='60')
    run(bpy.ops.mmd_tools_drop.import_vmd, need, cam_bank_ready=True,
        cam_scale=.1, cam_margin=22, cam_bridge_source_rate='60', cam_motion_timeline_fps='60')
    select(cam)
    run(bpy.ops.mmd_tools.import_vmd_camera, need, **args)
    run(bpy.ops.mmd_tools.import_vmd, ([2, 32, 62], 60, -10),
        scale=.1, margin=0, bridge_source_rate='30', convert_to_60fps=True)
    print('CAMERA_GENERIC_INDEPENDENT_DROP_FPS_OK')


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv and not bpy.data.filepath
    assert bpy.app.version[:2] == (3, 6) and addon_utils.check('mmd_tools')[1]
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        root, arm, mesh = fixtures['role']('QA3134')
        check_motion(root, folder)
        check_names(Model(root), folder)
        check_camera(root, folder)
    print('LOCAL_3134_REGRESSIONS_PASS', flush=True)
