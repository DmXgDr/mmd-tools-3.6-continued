import datetime
from pathlib import Path
import bpy
from . import diagnostics as diag


class MMD_TOOLS_OT_ExportLog(bpy.types.Operator):
    bl_idname=diag.OP
    bl_label="导出错误日志"
    bl_description="保存最近一次错误的环境、步骤和错误码，不包含模型、动作和原始路径，不会自动上传"

    filepath: bpy.props.StringProperty(name="保存到",subtype='FILE_PATH',options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*.log',options={'HIDDEN'})
    check_existing: bpy.props.BoolProperty(default=True,options={'HIDDEN'})

    @classmethod
    def poll(cls,context):
        return bool(diag._text)

    def invoke(self,context,event):
        self._snapshot=diag._text
        filename=diag.PREFIX+'-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S')+'.log'
        try:self.filepath=str(Path.home()/filename)
        except (OSError,RuntimeError):self.filepath=filename
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def check(self,context):
        if self.filepath and not Path(self.filepath).suffix:
            self.filepath+='.log'
            return True
        return False

    def execute(self,context):
        try:
            if not self.filepath:raise ValueError()
            path=Path(bpy.path.abspath(self.filepath))
            if not path.suffix:path=path.with_suffix('.log')
            diag.save(path,getattr(self,'_snapshot',None) or diag._text)
        except (OSError,ValueError):
            self.report({'ERROR'},'无法保存，请换一个可写目录并使用 .log 后缀')
            return {'CANCELLED'}
        self.report({'INFO'},'错误日志已导出')
        return {'FINISHED'}


class MMD_TOOLS_OT_DismissLog(bpy.types.Operator):
    bl_idname=diag.OP+'_dismiss'
    bl_label='收起错误提示'
    bl_description='收起后仍可在插件偏好设置中导出最近一次错误日志'
    bl_options={'INTERNAL'}

    def execute(self,context):
        diag.clear(diag._group)
        return {'FINISHED'}
