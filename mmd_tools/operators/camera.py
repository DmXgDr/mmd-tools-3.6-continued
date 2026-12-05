# -*- coding: utf-8 -*-

from bpy.props import FloatProperty
from bpy.props import BoolProperty
from bpy.props import EnumProperty
from bpy.types import Operator

from mmd_tools.core.camera import MMDCamera

class ConvertToMMDCamera(Operator):
    bl_idname = 'mmd_tools.convert_to_mmd_camera'
    bl_label = 'Convert to MMD Camera'
    bl_description = 'Create a camera rig for MMD'
    bl_options = {'REGISTER', 'UNDO'}

    scale: FloatProperty(
        name='Scale',
        description='Scaling factor for initializing the camera',
        default=0.08,
        )

    bake_animation: BoolProperty(
        name='Bake Animation',
        description='Bake camera animation to a new MMD camera rig',
        default=False,
        options={'SKIP_SAVE'},
        )

    camera_source: EnumProperty(
        name='Camera Source',
        description='Select camera source to bake animation (camera target is the selected or DoF object)',
        items = [
            ('CURRENT', 'Current', 'Current active camera object', 0),
            ('SCENE', 'Scene', 'Scene camera object', 1),
            ],
        default='CURRENT',
        )

    curve_mode: EnumProperty(
        name='动画转换方式',
        items=[('ALL', '完整烘焙', '按场景帧范围烘焙所有相机通道'),
               ('ROT', '保留可编辑曲线', '保留可用的位置曲线，将焦距转换为视角，按实际朝向记录旋转')],
        default='ALL',
        )

    def draw(self, context):
        self.layout.prop(self, 'scale')
        self.layout.prop(self, 'bake_animation')
        if self.bake_animation:
            self.layout.prop(self, 'camera_source')
            self.layout.prop(self, 'curve_mode')
            self.layout.prop(self, 'min_distance')

    min_distance: FloatProperty(
        name='Min Distance',
        description='Minimum distance to camera target when baking animation',
        default=0.1,
        )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj and obj.type == 'CAMERA'

    def invoke(self, context, event):
        vm = context.window_manager
        return vm.invoke_props_dialog(self)

    def execute(self, context):
        if self.bake_animation:
            from mmd_tools.bpyutils import SceneOp
            obj = context.active_object
            targets = [x for x in context.selected_objects if x != obj]
            target = targets[0] if len(targets) == 1 else None
            if self.camera_source == 'SCENE':
                obj = None
            camera = MMDCamera.newMMDCameraAnimation(obj, target, self.scale, self.min_distance, self.curve_mode).camera()
            SceneOp(context).active_object = camera
        else:
            MMDCamera.convertToMMDCamera(context.active_object, self.scale)
        return {'FINISHED'}
