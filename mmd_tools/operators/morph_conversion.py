import bpy

from mmd_tools.core.model import Model
from mmd_tools.core.morph_conversion import convert


class _ConvertMorph:
    bl_options = {'REGISTER', 'UNDO'}
    batch = False

    @classmethod
    def _names(cls, root):
        morphs = getattr(root, cls.kind)
        if cls.batch:
            items = morphs
        elif 0 <= root.active_morph < len(morphs):
            items = (morphs[root.active_morph],)
        else:
            items = ()
        return [item.name for item in items if item.data and
                (cls.kind == 'bone_morphs' or any(ref.morph_type == 'vertex_morphs' for ref in item.data))]

    @classmethod
    def poll(cls, context):
        obj = Model.findRoot(context.active_object)
        return (obj is not None and obj.mmd_root.active_morph_type == cls.kind
                and bool(cls._names(obj.mmd_root)) and context.mode == 'OBJECT')

    def execute(self, context):
        root = Model.findRoot(context.active_object)
        names = self._names(root.mmd_root)
        if not names:
            return {'CANCELLED'}
        active, selected = context.active_object, set(context.selected_objects)
        try:
            skipped = convert(context, Model(root), self.kind, names)
        except (ValueError, RuntimeError, KeyError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        finally:
            for obj in set(context.selected_objects) ^ selected:
                obj.select_set(obj in selected)
            context.view_layer.objects.active = active
        if skipped:
            self.report({'WARNING'}, '已跳过重名或无法确认来源的表情：' + '、'.join(skipped[:4]))
            if len(skipped) == len(names):
                return {'CANCELLED'}
        self.report({'INFO'}, '已转换为顶点表情：%d' % (len(names) - len(skipped)))
        return {'FINISHED'}


class ConvertBoneMorphToVertexMorph(_ConvertMorph, bpy.types.Operator):
    bl_idname = 'mmd_tools.convert_bone_morph_to_vertex_morph'
    bl_label = 'Convert To Vertex Morph'
    bl_description = 'Convert the selected bone morph to a vertex morph'
    kind = 'bone_morphs'


class ConvertBoneMorphToVertexMorphBatch(_ConvertMorph, bpy.types.Operator):
    bl_idname = 'mmd_tools.batch_convert_bone_morph_to_vertex_morph'
    bl_label = 'Batch Convert To Vertex Morph'
    bl_description = 'Convert all bone morphs to vertex morphs'
    kind = 'bone_morphs'
    batch = True


class ConvertGroupMorphToVertexMorph(_ConvertMorph, bpy.types.Operator):
    bl_idname = 'mmd_tools.convert_group_morph_to_vertex_morph'
    bl_label = 'Convert To Vertex Morph'
    bl_description = 'Convert the vertex offsets of the selected group morph'
    kind = 'group_morphs'


class ConvertGroupMorphToVertexMorphBatch(_ConvertMorph, bpy.types.Operator):
    bl_idname = 'mmd_tools.batch_convert_group_morph_to_vertex_morph'
    bl_label = 'Batch Convert To Vertex Morph'
    bl_description = 'Convert the vertex offsets of all group morphs'
    kind = 'group_morphs'
    batch = True
