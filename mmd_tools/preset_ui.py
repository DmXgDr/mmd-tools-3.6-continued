"""Named operator choices shared by the file browser, drop dialog and redo UI."""
import json
import sqlite3
import uuid
import bpy
from . import diagnostics as diag
from . import preset_store as lib

# No references to Blender operators are retained after a popup is dismissed.
_sessions = {}
_choices = {}
_errors = (ValueError, OSError, sqlite3.Error)
_SKIP = {'rna_type','filepath','files','directory','filter_glob','check_existing',
         'motion_audio_choice','pose_index','convert_to_60fps','motion_timeline_fps',
         'mmd_preset','mmd_preset_token'}


# The generic file picker can change family on every filename selection.
# Store both banks on that operator instance, not in a global active category.
CAM_FIELDS = ('scale','margin','use_mirror','use_NLA','update_scene_settings',
              'bridge_source_rate','repair_camera_cuts','convert_to_60fps',
              'motion_timeline_fps','timeline_rate_explicit')
class CameraBank:
    def __init__(self,owner):
        object.__setattr__(self,'owner',owner)
    def __getattr__(self,k):
        if k=='mmd_preset_token':
            token=self.owner.mmd_preset_token
            return (token or 'rna:'+str(props(self.owner).as_pointer()))+':cam'
        if k=='_mmd_session_key':return self.owner._mmd_camera_session
        return getattr(self.owner,'cam_'+k if k in CAM_FIELDS else k)
    def __setattr__(self,k,v):
        setattr(self.owner,'cam_'+k if k in CAM_FIELDS else k,v)
    def field(self,k):return 'cam_'+k if k in CAM_FIELDS else k


def camera_annotations(original):
    result={}
    for k in CAM_FIELDS:
        decl=original[k]
        kw=dict(decl.keywords,options={'HIDDEN','SKIP_SAVE'})
        if k=='motion_timeline_fps':
            def get(op):return 60 if op.cam_convert_to_60fps else 30
            def set_(op,v):
                op.cam_convert_to_60fps=(v==60)
                op.cam_timeline_rate_explicit=True
            kw.update(get=get,set=set_)
        result['cam_'+k]=decl.function(**kw)
    result['cam_bank_ready']=bpy.props.BoolProperty(options={'HIDDEN','SKIP_SAVE'})
    return result


def props(op):
    return getattr(op,'properties',op)


def options(op):
    return [p for p in props(op).bl_rna.properties
            if p.identifier not in _SKIP and not p.is_readonly and not p.is_hidden
            and (not isinstance(op,CameraBank) or p.identifier in CAM_FIELDS)
            and not (p.identifier=='repair_camera_cuts' and hasattr(op,'cam_bank_ready') and not isinstance(op,CameraBank))
            and not p.is_skip_save and p.type not in {'POINTER','COLLECTION'}]


def snapshot(op):
    out={}
    for p in options(op):
        k=p.identifier
        v=getattr(op,k)
        if isinstance(v,set):
            v=sorted(v)
        elif getattr(p,'is_array',False):
            v=list(v)
        if v != '' or p.type != 'ENUM':
            out[k]=v
    if getattr(op,'timeline_rate_explicit',False):
        out['motion_timeline_fps']=op.motion_timeline_fps
    return out


def apply(op, values):
    fields={p.identifier:p for p in options(op)}
    for k,v in values.items():
        p=fields.get(k)
        if not p:
            continue
        try:
            if p.type=='ENUM' and p.is_enum_flag:
                v=set(v)
            setattr(op,k,v)
        except (ValueError,TypeError,OverflowError):
            continue  # obsolete/dynamic option in a legacy preset
    if hasattr(op,'motion_timeline_fps'):
        fps=values.get('motion_timeline_fps')
        if fps is None and 'convert_to_60fps' in values:
            fps='60' if values['convert_to_60fps'] else '30'
        if fps in ('30','60'):
            op.motion_timeline_fps=fps


def reset(op,context):
    r=props(op)
    for p in options(op):
        r.property_unset(op.field(p.identifier) if isinstance(op,CameraBank) else p.identifier)
    if hasattr(op,'convert_to_60fps'):
        from .operators.vmd_profiles import preferred_fps
        op.convert_to_60fps=preferred_fps(context)==60
        op.timeline_rate_explicit=False


def state(op):
    # Also supports the redo panel of an operator run without INVOKE.
    token=op.mmd_preset_token or 'rna:'+str(props(op).as_pointer())
    return token,_choices.get(token,0)


def choose(op,g,ident,context):
    token,_=state(op)
    if ident==1:
        reset(op,context)
    elif ident>1:
        row=lib.entry(g,ident-1)
        if not row:
            ident=0
        else:
            reset(op,context)
            apply(op,row[1])
    _choices[token]=ident
    redraw(context)


def annotations(g, camera=False):
    def enum_items(_,context):
        return lib.items(g,True)
    def get(op):
        _,v=state(CameraBank(op) if camera else op)
        return v if v<2 or lib.entry(g,v-1) else 0
    def set_(op,v):
        if camera:op.cam_bank_ready=True
        choose(CameraBank(op) if camera else op,g,v,bpy.context)
    return {'mmd_preset_token': bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'}),
            'mmd_preset': bpy.props.EnumProperty(name='操作预设',items=enum_items,get=get,set=set_,
                                                default=0,options={'HIDDEN','SKIP_SAVE'})}


def begin(op,context,pref=None):
    original=op.__class__.bl_idname.replace('mmd_tools_drop.','mmd_tools.')
    g=lib.group(original)
    from .operators.vmd_profiles import preferred_fps
    slot=g+('@60' if g in (lib.GENERAL,lib.CAMERA) and preferred_fps(context)==60 else '')
    default=lib.default_id(slot) if pref else 0
    # Capture explicit call parameters, not Blender's remembered ("ghost") values.
    r=props(op)
    explicit={k:v for k,v in snapshot(op).items() if r.is_property_set(k,ghost=False)}
    session=(g,slot,default)
    token=uuid.uuid4().hex
    op.mmd_preset_token=token
    op._mmd_session_key=session
    load_bank(op,context,g,default,session,explicit)
    if hasattr(op,'cam_bank_ready'):
        cam=CameraBank(op)
        slot=lib.CAMERA+('@60' if preferred_fps(context)==60 else '')
        default=lib.default_id(slot)
        session=(lib.CAMERA,slot,default)
        op._mmd_camera_session=session
        load_bank(cam,context,lib.CAMERA,default,session,{k:v for k,v in explicit.items() if k in CAM_FIELDS})
        op.cam_bank_ready=True


def load_bank(op,context,g,default,session,explicit):
    saved=_sessions.get(session)
    token,_=state(op)
    current=1+default
    if saved and (saved[0]<2 or lib.entry(g,saved[0]-1)):
        current,fields=saved
        reset(op,context)
        apply(op,fields)
    else:
        reset(op,context)
        if default:
            rec=lib.entry(g,default)
            if rec:apply(op,rec[1])
    apply(op,explicit)
    _choices[token]=current


def finish(op,success):
    if not isinstance(op,CameraBank) and getattr(op,'cam_bank_ready',False) and hasattr(op,'_mmd_camera_session'):
        finish(CameraBank(op),success)
    token=op.mmd_preset_token
    if token and hasattr(op,'_mmd_session_key') and success:
        _sessions[op._mmd_session_key]=(_choices.get(token,0),snapshot(op))
    # Keep the last operator's label for the redo panel, without retaining RNA.
    if not success:_choices.pop(token,None)
    if len(_choices)>512:
        for k in list(_choices)[:128]:_choices.pop(k,None)


def redraw(context):
    if context.region:
        context.region.tag_redraw()
    wm=context.window_manager
    if wm:
        for win in wm.windows:
            for area in win.screen.areas:
                area.tag_redraw()


def bar(op,context,g):
    row=op.layout.row(align=True)
    if lib.read_error:
        op.layout.label(text='预设库不可用；仍可使用本次设置',icon='ERROR')
    camera=isinstance(op,CameraBank)
    owner=op.owner if camera else op
    label='镜头预设' if g==lib.CAMERA else '动作预设' if g==lib.GENERAL else '预设'
    if g in (lib.GENERAL,lib.CAMERA):
        # Blender's auto label width truncates both names in the narrow file panel.
        split=row.split(factor=0.27,align=True)
        split.label(text=label)
        row=split.row(align=True)
        label=''
    row.context_pointer_set('mmd_preset_owner',owner)
    row.prop(owner,'cam_preset' if camera else 'mmd_preset',text=label,translate=False)
    token,sel=state(op)
    add_row=row.row(align=True)
    add_row.enabled=not lib.read_error
    add=add_row.operator('mmd_tools.named_preset_add',text='',icon='ADD')
    add.group=g;add.token=token
    add.payload=json.dumps(snapshot(op),ensure_ascii=False)
    remove=row.row(align=True)
    remove.enabled=sel>1 and bool(lib.entry(g,sel-1))
    ctl=remove.operator('mmd_tools.named_preset_remove',text='',icon='REMOVE')
    ctl.group=g;ctl.ident=max(0,sel-1);ctl.token=token


def managed(cls):
    g=lib.group(cls.bl_idname)
    cls.__annotations__={**getattr(cls,'__annotations__',{}),**annotations(g)}
    if cls.bl_idname==lib.GENERAL:
        cls.__annotations__.update(camera_annotations(cls.__annotations__))
        cls.__annotations__['cam_preset']=annotations(lib.CAMERA,True)['mmd_preset']
    orig_draw=getattr(cls,'draw',None)
    def draw(self,context):
        if g not in (lib.GENERAL,lib.CAMERA):bar(self,context,g)
        if orig_draw:orig_draw(self,context)
        else:
            for p in props(self).bl_rna.properties:
                if not p.is_hidden and p.identifier not in _SKIP and not p.is_readonly:
                    self.layout.prop(self,p.identifier)
    cls.draw=draw
    orig_exec=cls.execute
    def execute(self,context):
        result=orig_exec(self,context)
        finish(self,'FINISHED' in result)
        return result
    cls.execute=execute
    return cls


class MMD_OT_NamedPresetAdd(bpy.types.Operator):
    bl_idname='mmd_tools.named_preset_add'
    bl_label='添加预设'
    bl_description='将当前窗口的设置另存为预设；不会覆盖同名预设'
    bl_options={'INTERNAL'}
    group:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    token:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    payload:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    name:bpy.props.StringProperty(name='名称',maxlen=128,options={'SKIP_SAVE'})
    def invoke(self,context,event):
        owner=getattr(context,'mmd_preset_owner',None)
        if owner is not None and self.group==lib.CAMERA and hasattr(owner,'cam_bank_ready'):
            owner=CameraBank(owner)
        if owner is not None and state(owner)[0]==self.token:
            self.payload=json.dumps(snapshot(owner),ensure_ascii=False)
        if not self.payload:
            self.report({'ERROR'},'找不到发起操作的预设窗口');return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self)
    @diag.operation('管理预设','preset')
    def execute(self,context):
        try:
            ident=lib.add(self.group,self.name,json.loads(self.payload))
        except _errors as exc:
            diag.record('保存预设',exc,group='preset')
            self.report({'ERROR'},str(exc));return {'CANCELLED'}
        _choices[self.token]=1+ident
        lib.report_cleanup(self)
        redraw(context)
        return {'FINISHED'}


class MMD_OT_NamedPresetRemove(bpy.types.Operator):
    bl_idname='mmd_tools.named_preset_remove'
    bl_label='删除选中预设'
    bl_description='删除该名称，并清除引用它的默认选择；保留窗口中当前参数'
    bl_options={'INTERNAL'}
    group:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    token:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    ident:bpy.props.IntProperty(options={'HIDDEN','SKIP_SAVE'})
    def draw(self,context):
        row=lib.entry(self.group,self.ident)
        self.layout.label(text='删除「%s」？'%(row[0] if row else '已删除'))
    def invoke(self,context,event):
        return context.window_manager.invoke_props_dialog(self)
    @diag.operation('管理预设','preset')
    def execute(self,context):
        try:
            lib.remove(self.group,self.ident)
        except _errors as exc:
            diag.record('删除预设',exc,group='preset')
            self.report({'ERROR'},str(exc));return {'CANCELLED'}
        for k,(sel,_) in list(_sessions.items()):
            if sel==self.ident+1:_sessions.pop(k,None)
        _choices[self.token]=0
        lib.report_cleanup(self)
        redraw(context)
        return {'FINISHED'}


class MMD_OT_RecoverLegacyPresets(bpy.types.Operator):
    bl_idname='mmd_tools.recover_legacy_presets'
    bl_label='从旧目录和备份找回预设'
    bl_description='仅在你确认时扫描旧拖放、表情、镜头目录及默认备份；跳过已有名称，不覆盖当前设置'
    def invoke(self,context,event):
        return context.window_manager.invoke_confirm(self,event)
    @diag.operation('管理预设','preset')
    def execute(self,context):
        try:
            count=lib.recover()
        except _errors as exc:
            diag.record('恢复预设',exc,group='preset')
            self.report({'ERROR'},str(exc));return {'CANCELLED'}
        self.report({'INFO'},'找回 %d 个预设，已有的同名预设未改动'%count)
        lib.report_cleanup(self)
        redraw(context)
        return {'FINISHED'}


def unregister():
    _choices.clear()
    _sessions.clear()
    lib.close()
