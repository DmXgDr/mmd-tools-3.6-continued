"""Run inside a disposable factory-startup Blender 3.6 process with mmd_tools enabled."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sys


def run():
    import bpy, addon_utils
    from mmd_tools.core import vmd
    from mmd_tools.core.model import Model

    assert bpy.app.background and '--factory-startup' in sys.argv and not bpy.data.filepath
    assert addon_utils.check('mmd_tools')[1]
    ctx=bpy.context
    rig=Model.create('MixedTimelineQA',add_root_bone=True)
    root,arm,cam=rig.rootObject(),rig.armature(),ctx.scene.camera
    bone=next(b for b in arm.pose.bones if not b.is_mmd_shadow_bone)
    pref=ctx.preferences.addons['mmd_tools'].preferences
    before=pref.vmd_frame_preference
    try:
        with TemporaryDirectory() as directory:
            folder=Path(directory)
            for camera in (False,True):
                f=vmd.File();f.header=vmd.Header();f.header.model_name='MixedTimelineQA'
                if camera:f.cameraAnimation=vmd.CameraAnimation()
                else:f.boneAnimation=vmd.BoneAnimation()
                for t in (0,15,60 if camera else 30):
                    if camera:
                        k=vmd.CameraKeyFrameKey();k.frame_number=t;k.location=(0,0,0);k.rotation=(0,0,0)
                        k.distance=-30-t;k.angle=45;k.persp=True;k.interp=[20,107,20,107]*6
                        f.cameraAnimation.append(k)
                    else:
                        k=vmd.BoneFrameKey();k.frame_number=t;k.location=(t*.1,0,0);k.rotation=(0,0,0,1)
                        k.interp=([20]*8+[107]*8)*4
                        f.boneAnimation[bone.mmd_bone.name_j or bone.name].append(k)
                f.save(filepath=str(folder/('shot.vmd' if camera else 'role.vmd')))
            for initial,preference,body,shot,update,expected in [
                    (30,'SCENE',30,60,True,30),(60,'SCENE',30,60,True,60),
                    (60,'30',60,30,True,30),(30,'60',30,60,False,60),
                    (60,'60',30,30,True,30),(30,'30',60,60,True,60)]:
                for names in [('role.vmd','shot.vmd'),('shot.vmd','role.vmd')]:
                    for o in list(ctx.selected_objects):o.select_set(False)
                    root.select_set(True);ctx.view_layer.objects.active=root
                    ctx.scene.render.fps=initial;ctx.scene.frame_end=199
                    pref.vmd_frame_preference=preference
                    result=bpy.ops.mmd_tools.import_vmd(directory=directory,files=[{'name':n} for n in names],
                        cam_bank_ready=True,margin=0,cam_margin=0,bridge_source_rate='30',cam_bridge_source_rate='60',
                        convert_to_60fps=body==60,cam_convert_to_60fps=shot==60,
                        update_scene_settings=update,cam_update_scene_settings=update)
                    assert result=={'FINISHED'}
                    start=expected/30
                    assert cam.animation_data.action.frame_range[:]==arm.animation_data.action.frame_range[:]==(start,start+expected)
                    assert ctx.scene.render.fps==(expected if update else initial)
                    assert ctx.scene.frame_end==(start+expected if update else 199)
                    assert json.loads(root['_bridge_import_options'])['convert_to_60fps']==(expected==60)
    finally:
        pref.vmd_frame_preference=before
    print('MIXED_TIMELINE_REGRESSION_PASS',flush=True)


if __name__=='__main__':run()
