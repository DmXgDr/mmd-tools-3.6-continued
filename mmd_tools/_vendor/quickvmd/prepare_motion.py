"""Export a snapshot without moving the interactive Blender timeline."""
import json
from pathlib import Path
import sys

import addon_utils
import bpy

job = Path(sys.argv[-1])
request = json.loads((job/'request.json').read_text('utf-8'))
settings = request['edit']
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
assert addon_utils.enable('mmd_tools',default_set=True)
from mmd_tools.core.vmd.bridge_snapshot import export
bpy.ops.wm.open_mainfile(filepath=str(job/'scene.blend'),load_ui=False,use_scripts=False)
scene = bpy.data.scenes[settings['scene']]
layer = scene.view_layers[settings['layer']]
with bpy.context.temp_override(scene=scene,view_layer=layer):
    if request.get('name_map'):
        from mmd_tools.core.model import Model
        private={v:k for k,v in request['name_map'].items()}
        for pb in Model(scene.objects[settings['root']]).armature().pose.bones:
            n=pb.mmd_bone.name_j or pb.name
            if n in private:pb.mmd_bone.name_j=private[n]
    end = export(bpy.context,scene.objects[settings['root']],request['input'],
                 settings['origin'],request['source_rate'],settings['scale'],settings['action_fps'])
(job/'snapshot-end.json').write_text(json.dumps(end),'utf-8')
