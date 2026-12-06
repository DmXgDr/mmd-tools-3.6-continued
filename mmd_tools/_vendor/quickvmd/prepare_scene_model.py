"""Export only the physical rig, from an isolated snapshot, never the live scene."""
from pathlib import Path
import json
import sys
if __name__=='__main__':
    import bpy,addon_utils
    job=Path(sys.argv[-1])
    request=json.loads((job/'request.json').read_text('utf8'))
    s=request['model_export']
    sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
    addon=addon_utils.enable('mmd_tools',default_set=True)
    assert addon and Path(addon.__file__).resolve().parent==Path(__file__).resolve().parents[2]
    bpy.ops.wm.open_mainfile(filepath=str(job/'scene.blend'),load_ui=False,use_scripts=False)
    from mmd_tools.core.model import Model
    from mmd_tools.core.pmx import exporter
    from mmd_tools.operators.bridge_model import match
    from mmd_tools.core.pmx.bake_mesh import physics_only
    scene=bpy.data.scenes[s['scene']];layer=scene.view_layers[s['layer']];root=scene.objects[s['root']]
    rig=Model(root);arm=rig.armature()
    if root.mmd_root.is_built:raise ValueError('请先关闭角色的实时物理再从工程导出')
    with bpy.context.temp_override(scene=scene,view_layer=layer):
        from mathutils import Matrix
        # Export in the character's own rest space, independent of scene placement.
        private={v:k for k,v in request.get('name_map',{}).items()}
        for pb in arm.pose.bones:
            n=pb.mmd_bone.name_j or pb.name
            if n in private:pb.mmd_bone.name_j=private[n]
        root.matrix_world=Matrix.Identity(4)
        arm.data.pose_position='REST';layer.update()
        out=Path(request['model'])
        exporter.export(filepath=str(out),scale=1.0/s['scale'],root=root,armature=arm,
                        meshes=[],rigid_bodies=rig.rigidBodies(),joints=rig.joints(),copy_textures=False)
        info={}
        if not physics_only(out,info):raise ValueError('工程物理导出失败')
        if len(info['rigids'])!=len(list(rig.rigidBodies())) or len(info['joints'])!=len(list(rig.joints())):
            raise ValueError('导出的物理不完整')
        match(root,info)
