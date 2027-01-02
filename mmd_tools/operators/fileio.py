# -*- coding: utf-8 -*-

from bpy.app.translations import pgettext_iface as iface_
import gc
import logging
import re
import traceback
import os
import time
import math

import bpy
from .. import diagnostics as diag
from bpy.types import Operator
from bpy.types import OperatorFileListElement
from bpy_extras.io_utils import ImportHelper, ExportHelper

from mmd_tools import auto_scene_setup
from mmd_tools.utils import makePmxBoneMap
from mmd_tools.core.camera import MMDCamera
from mmd_tools.core.lamp import MMDLamp
from mmd_tools.translations import DictionaryEnum
from mmd_tools.audio_transfer import motion_audio_items

import mmd_tools.core.pmd.importer as pmd_importer
import mmd_tools.core.pmx.importer as pmx_importer
import mmd_tools.core.pmx.exporter as pmx_exporter
import mmd_tools.core.vmd.importer as vmd_importer
import mmd_tools.core.vmd.exporter as vmd_exporter
import mmd_tools.core.vpd.importer as vpd_importer
import mmd_tools.core.vpd.exporter as vpd_exporter
import mmd_tools.core.model as mmd_model
from mmd_tools.core import pmx, pmd
from . import vmd_profiles
from .. import preset_ui



LOG_LEVEL_ITEMS = [
    ('DEBUG', '4. DEBUG', '', 1),
    ('INFO', '3. INFO', '', 2),
    ('WARNING', '2. WARNING', '', 3),
    ('ERROR', '1. ERROR', '', 4),
    ]

def log_handler(log_level, filepath=None):
    if filepath is None:
        handler = logging.StreamHandler()
    else:
        handler = logging.FileHandler(filepath, mode='w', encoding='utf-8')
    formatter = logging.Formatter('%(message)s')
    handler.setFormatter(formatter)
    return handler


def _update_types(cls, prop):
    types = cls.types.copy()

    if 'PHYSICS' in types:
        types.add('ARMATURE')
    if 'DISPLAY' in types:
        types.add('ARMATURE')
    if 'MORPHS' in types:
        types.add('ARMATURE')
        types.add('MESH')

    if types != cls.types:
        cls.types = types # trigger update

def get_addon_package_name():
    """Get the root package name for addon preferences"""
    current_package = __package__
    parts = current_package.split(".")
    try:
        index = parts.index("mmd_tools")
        return ".".join(parts[: index + 1])
    except ValueError:
        pass
    return current_package

def initialize_vmd_timing(operator, context, explicit=None):
    """Refresh the scene-dependent default on every INVOKE, not from history."""
    rate = vmd_profiles.preferred_fps(context)
    if explicit is not None or not operator.timeline_rate_explicit:
        operator.convert_to_60fps = (rate == 60) if explicit is None else explicit


class PreferencesMixin:
    def load_preferences_on_invoke(self, context, preset_property_name):
        preset_ui.begin(self,context,preset_property_name)

    def restore_preferences_on_cancel(self):
        preset_ui.finish(self,False)


@preset_ui.managed
class ImportPmx(Operator, ImportHelper, PreferencesMixin):
    bl_idname = 'mmd_tools.import_model'
    bl_label = 'Import Model File (.pmd, .pmx)'
    bl_description = 'Import model file(s) (.pmd, .pmx)'
    bl_options = {'REGISTER', 'UNDO'}

    files: bpy.props.CollectionProperty(type=OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    directory: bpy.props.StringProperty(maxlen=1024, subtype='FILE_PATH', options={'HIDDEN', 'SKIP_SAVE'})

    filename_ext = '.pmx'
    filter_glob: bpy.props.StringProperty(default='*.pmx;*.pmd', options={'HIDDEN'})

    types: bpy.props.EnumProperty(
        name='Types',
        description='Select which parts will be imported',
        options={'ENUM_FLAG'},
        items = [
            ('MESH', 'Mesh', 'Mesh', 1),
            ('ARMATURE', 'Armature', 'Armature', 2),
            ('PHYSICS', 'Physics', 'Rigidbodies and joints (include Armature)', 4),
            ('DISPLAY', 'Display', 'Display frames (include Armature)', 8),
            ('MORPHS', 'Morphs', 'Morphs (include Armature and Mesh)', 16),
            ],
        default={'MESH', 'ARMATURE', 'PHYSICS', 'DISPLAY', 'MORPHS',},
        update=_update_types,
        )
    scale: bpy.props.FloatProperty(
        name='Scale',
        description='Scaling factor for importing the model',
        default=0.08,
        )
    clean_model: bpy.props.BoolProperty(
        name='Clean Model',
        description='Remove unused vertices and duplicated/invalid faces',
        default=True,
        )
    fast_physics: bpy.props.BoolProperty(
        name='加速物理对象导入',
        description='减少刚体和关节复制时的场景更新；关闭可使用原版复制流程',
        default=True,
        )
    remove_doubles: bpy.props.BoolProperty(
        name='Remove Doubles',
        description='Merge duplicated vertices and faces',
        default=False,
        )
    fix_IK_links: bpy.props.BoolProperty(
        name='Fix IK Links',
        description='Fix IK links to be blender suitable',
        default=False,
        )
    ik_loop_factor: bpy.props.IntProperty(
        name='IK Loop Factor',
        description='Scaling factor of MMD IK loop',
        min=1,
        soft_max=10, max=100,
        default=5,
        )
    apply_bone_fixed_axis: bpy.props.BoolProperty(
        name='Apply Bone Fixed Axis',
        description="Apply bone's fixed axis to be blender suitable",
        default=False,
        )
    rename_bones: bpy.props.BoolProperty(
        name='Rename Bones - L / R Suffix',
        description='Use Blender naming conventions for Left / Right paired bones',
        default=True,
        )
    use_underscore: bpy.props.BoolProperty(
        name="Rename Bones - Use Underscore",
        description='Will not use dot, e.g. if renaming bones, will use _R instead of .R',
        default=False,
        )
    dictionary: bpy.props.EnumProperty(
        name='Rename Bones To English',
        items=DictionaryEnum.get_dictionary_items,
        description='Translate bone names from Japanese to English using selected dictionary',
        )
    use_mipmap: bpy.props.BoolProperty(
        name='use MIP maps for UV textures',
        description='Specify if mipmaps will be generated',
        default=True,
        )
    sph_blend_factor: bpy.props.FloatProperty(
        name='influence of .sph textures',
        description='The diffuse color factor of texture slot for .sph textures',
        default=1.0,
        )
    spa_blend_factor: bpy.props.FloatProperty(
        name='influence of .spa textures',
        description='The diffuse color factor of texture slot for .spa textures',
        default=1.0,
        )
    log_level: bpy.props.EnumProperty(
        name='Log level',
        description='Select log level',
        items=LOG_LEVEL_ITEMS,
        default='INFO',
        )
    save_log: bpy.props.BoolProperty(
        name='Create a log file',
        description='Create a log file',
        default=False,
        )

    @diag.operation('导入 PMX / PMD 模型','model_in')
    def execute(self, context):
        try:
            self.__translator = DictionaryEnum.get_translator(self.dictionary)
            if self.directory:
                for f in self.files:
                    self.filepath = os.path.join(self.directory, f.name)
                    self._do_execute(context)
            elif self.filepath:
                self._do_execute(context)
        except (pmx.InvalidFileError, pmx.UnsupportedVersionError, pmd.InvalidFileError, pmd.UnsupportedVersionError) as e:
            diag.record('导入 PMX / PMD 模型',group='model_in')
            self.report({'ERROR'}, '模型文件无法读取：%s：%s' % (os.path.basename(self.filepath), e))
            return {'CANCELLED'}
        except Exception as e:
            err_msg = traceback.format_exc()
            diag.record('导入 PMX / PMD 模型',group='model_in')
            self.report({'ERROR'}, err_msg)
            return {'CANCELLED'}
        return {'FINISHED'}

    def _do_execute(self, context):
        logger = logging.getLogger()
        logger.setLevel(self.log_level)
        if self.save_log:
            handler = log_handler(self.log_level, filepath=self.filepath + '.mmd_tools.import.log')
            logger.addHandler(handler)
        try:
            importer_cls = pmx_importer.PMXImporter
            if re.search(r'\.pmd$', self.filepath, flags=re.I):
                importer_cls = pmd_importer.PMDImporter

            importer_cls().execute(
                filepath=self.filepath,
                types=self.types,
                scale=self.scale,
                clean_model=self.clean_model,
                fast_physics=self.fast_physics,
                remove_doubles=self.remove_doubles,
                fix_IK_links=self.fix_IK_links,
                ik_loop_factor=self.ik_loop_factor,
                apply_bone_fixed_axis=self.apply_bone_fixed_axis,
                rename_LR_bones=self.rename_bones,
                use_underscore=self.use_underscore,
                translator=self.__translator,
                use_mipmap=self.use_mipmap,
                sph_blend_factor=self.sph_blend_factor,
                spa_blend_factor=self.spa_blend_factor,
                )
            self.report({'INFO'}, iface_('Imported MMD model from "%s"')%self.filepath)
        except Exception as e:
            err_msg = traceback.format_exc()
            logging.error(err_msg)
            raise
        finally:
            if self.save_log:
                logger.removeHandler(handler)

        return {'FINISHED'}

    def invoke(self, context, event):
        self.load_preferences_on_invoke(context, "default_pmx_import_preset")
        return ImportHelper.invoke(self, context, event)

    def cancel(self, context):
        self.restore_preferences_on_cancel()

def motion_cut_selection(context):
    """Capabilities of the explicitly selected import targets, not ancestors."""
    bone = morph = False
    for obj in context.selected_objects:
        if getattr(obj, 'mmd_type', None) == 'ROOT':
            bone = morph = True
        elif obj.type == 'ARMATURE':
            bone = True
        elif obj.type == 'MESH' and getattr(obj, 'mmd_type', None) == 'PLACEHOLDER':
            morph = True
    return bone, morph


def vmd_bone_mapper(mode, rename_bones=True, use_underscore=False, dictionary=''):
    if mode == 'PMX':
        return makePmxBoneMap
    if mode == 'RENAMED_BONES':
        return vmd_importer.RenamedBoneMapper(
            rename_LR_bones=rename_bones, use_underscore=use_underscore,
            translator=DictionaryEnum.get_translator(dictionary)).init
    return None


def bridge_wire_mapper(names):
    def mapper(arm):
        table=makePmxBoneMap(arm)
        table.update({alias:table[name] for alias,name in names.items() if name in table})
        return table
    return mapper


def _get_timeline_fps(properties):
    return 60 if properties.convert_to_60fps else 30


def _set_timeline_fps(properties, fps):
    properties.convert_to_60fps = fps == 60
    properties.timeline_rate_explicit = True


class VmdImport:
    bl_idname = 'mmd_tools.import_vmd'
    bl_label = 'Import VMD File (.vmd)'
    bl_description = 'Import a VMD file to selected objects (.vmd)'
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = '.vmd'
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'HIDDEN', 'SKIP_SAVE'})
    typed_motion: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'}, default=False)
    from_vmd_browser: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    # Older .py presets may still assign this property. Selection now determines the tracks.
    include_file_morphs: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bridge_bake: bpy.props.BoolProperty(name='导入时用桥烘焙物理', default=False,
        description='后台用 MMDBridge 烘焙衣裙、头发等物理，再将动作载入选定角色')
    bridge_show_settings: bpy.props.BoolProperty(
        name='烘焙设置', default=False, options={'HIDDEN', 'SKIP_SAVE'})
    bridge_name_map: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    bridge_result_file: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bridge_keep_morphs: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bridge_result_rate: bpy.props.IntProperty(default=30, options={'HIDDEN', 'SKIP_SAVE'})
    bridge_cut_source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bridge_cut_source_rate: bpy.props.IntProperty(default=30, options={'HIDDEN', 'SKIP_SAVE'})
    bridge_nla_at: bpy.props.FloatProperty(default=-1048574, options={'HIDDEN','SKIP_SAVE'})
    bridge_frame_origin: bpy.props.FloatProperty(default=-1, options={'HIDDEN','SKIP_SAVE'})
    bridge_audio_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bridge_pose_frame: bpy.props.FloatProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bridge_source_rate: bpy.props.EnumProperty(name='原 VMD 帧率', items=[('30','30 fps','标准 MMD 动作'),('60','60 fps','按 60 fps 采样的 VMD')], default='30')
    filter_glob: bpy.props.StringProperty(default='*.vmd', options={'HIDDEN'})

    scale: bpy.props.FloatProperty(
        name='Scale',
        description='Scaling factor for importing the motion',
        default=0.08,
        )
    margin: bpy.props.IntProperty(
        name='Margin',
        description='How many frames added before motion starting',
        min=0,
        default=5,
        )
    bone_mapper: bpy.props.EnumProperty(
        name='Bone Mapper',
        description='Select bone mapper',
        items=[
            ('BLENDER', 'Blender', 'Use blender bone name', 0),
            ('PMX', 'PMX', 'Use japanese name of MMD bone', 1),
            ('RENAMED_BONES', 'Renamed bones', 'Rename the bone of motion data to be blender suitable', 2),
            ],
        default='PMX',
        )
    rename_bones: bpy.props.BoolProperty(
        name='Rename Bones - L / R Suffix',
        description='Use Blender naming conventions for Left / Right paired bones',
        default=True,
        )
    use_underscore: bpy.props.BoolProperty(
        name="Rename Bones - Use Underscore",
        description='Will not use dot, e.g. if renaming bones, will use _R instead of .R',
        default=False,
        )
    dictionary: bpy.props.EnumProperty(
        name='Rename Bones To English',
        items=DictionaryEnum.get_dictionary_items,
        description='Translate bone names from Japanese to English using selected dictionary',
        )
    use_pose_mode: bpy.props.BoolProperty(
        name='Treat Current Pose as Rest Pose',
        description='You can pose the model to fit the original pose of a motion data, such as T-Pose or A-Pose',
        default=False,
        options={'SKIP_SAVE'},
        )
    use_mirror: bpy.props.BoolProperty(
        name='Mirror Motion',
        description='Import the motion by using X-Axis mirror',
        default=False,
        )
    update_scene_settings: bpy.props.BoolProperty(
        name='Update scene settings',
        description='设置场景帧率，并将场景和刚体缓存的结束帧设为本次导入动作的末帧（含起始偏移和烘焙补帧）',
        default=True,
        )
    use_NLA: bpy.props.BoolProperty(
        name='Use NLA',
        description='Import the motion as NLA strips',
        default=False,
        )
    convert_to_60fps: bpy.props.BoolProperty(
        name='按 60 fps 排列动作', default=False, options={'SKIP_SAVE'},
        description='每秒动作在 Blender 中占 60 帧。标准 30 fps 动作直接导入时帧距翻倍')
    # The UI and existing presets/scripts share the original timing property.
    motion_timeline_fps: bpy.props.EnumProperty(name='动作时间轴',
        items=[('30', '30 fps', '一秒动作占 30 个 Blender 帧', 30),
               ('60', '60 fps', '一秒动作占 60 个 Blender 帧', 60)],
        get=_get_timeline_fps, set=_set_timeline_fps, options={'HIDDEN', 'SKIP_SAVE'})
    timeline_rate_explicit: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    repair_camera_cuts: bpy.props.BoolProperty(
        name='修正翻倍后的镜头切换间隔', default=False,
        description='只在时间翻倍时生效；独立相邻帧对按间隔处理，连续关键帧簇及烘焙段识别明显跳变，将切镜后一关键帧前移 1 帧；可能误判，请检查结果')
    repair_bone_cuts: bpy.props.BoolProperty(
        name='保留骨骼瞬切', default=False,
        description='30 帧转 60 帧时，骨骼瞬切和模型显隐都在新增的中间帧切换。原生 60 帧动作不提前')
    repair_morph_cuts: bpy.props.BoolProperty(
        name='保留表情瞬切', default=False,
        description='30 fps 原表情在相邻帧突然切换时，让新增的中间帧直接进入新表情。60 fps 原动作经过桥烘焙后，按原切换帧恢复表情')
    clear_previous_motion: bpy.props.BoolProperty(
        name='旧动画自动清理（旧参数兼容）', default=True, options={'HIDDEN', 'SKIP_SAVE'},
        description='旧参数仅供历史预设和脚本兼容；根对象或骨架导入匹配动作时始终清理，传入 False 也不会关闭')
    import_motion_audio: bpy.props.BoolProperty(name='导入动作音频', default=False,
        description='仅选择角色根空物体时生效；查找 VMD 同目录音频，新增音轨并对齐动作起点')
    replace_motion_audio: bpy.props.BoolProperty(name='替换已有音频', default=False,
        description='成功读取新音频后删除当前场景所有声音条带（含配音、音效和元条带内音频）；关闭时保留并新增音轨')
    motion_audio_choice: bpy.props.EnumProperty(name='动作音频', items=motion_audio_items,
        options={'SKIP_SAVE'})
    files: bpy.props.CollectionProperty(
        type=OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'},
        )
    directory: bpy.props.StringProperty(subtype='DIR_PATH', options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return context.scene is not None

    def draw(self, context):
        layout = self.layout
        from . import bridge_bake
        paths = [bpy.path.abspath(p) for p in bridge_bake.selected_vmd_paths(context, self)
                 if p and p.lower().endswith('.vmd') and os.path.isfile(bpy.path.abspath(p))]
        requested = vmd_profiles.operator_mode(self)
        modes, channels = (vmd_profiles.import_channels(context, paths, requested) if paths
                           else vmd_profiles.preview_channels(context, requested))
        # Show no editable preset for a file that cannot be imported.
        for path in paths:
            if not vmd_profiles.route(context,path,requested):
                if len(paths)>1:layout.label(text=os.path.basename(path),icon='FILE')
                for i,line in enumerate(vmd_profiles.mismatch_lines(context,path,requested)):
                    layout.label(text=line,icon='ERROR' if i==0 else 'BLANK1')
        # No speculation on opening a file browser, browsing cameras,
        # importing expressions, multiple files, redoing, or ordinary VMD import.
        if (getattr(self,'bridge_bake',False) and not getattr(self,'bridge_result_file','')
                and len(paths)==1 and 'bone' in channels and 'MOTION' in modes):
            bridge_bake.preview_import(bridge_bake.eligible_target(context,self,paths))
        else:
            bridge_bake.dismiss_import_preview()
        if paths and not modes:return
        if not paths and not modes:
            layout.label(text='请先选中角色或相机；以下为通用设置', icon='INFO')
        camera_settings = preset_ui.CameraBank(self) if hasattr(self,'cam_bank_ready') else self
        mixed = bool(paths and 'CAMERA' in modes and modes & {'MOTION','MORPH'})
        common_60 = vmd_profiles.batch_timeline_60(context,modes,self,camera_settings) if mixed else None
        will_update = self.update_scene_settings or camera_settings.update_scene_settings if mixed else None
        if mixed and self.convert_to_60fps != camera_settings.convert_to_60fps:
            layout.label(text=f'时间轴不同，本次统一按 {60 if common_60 else 30} fps 导入',icon='INFO')
        for camera in (False,True):
            selected_modes=modes & {'CAMERA'} if camera else modes-{'CAMERA'}
            if not selected_modes and (modes or camera):continue
            # Mixed batches retain both editable banks, applied per file.
            bank=camera_settings if camera else self
            preset_ui.bar(bank,context,preset_ui.lib.CAMERA if camera else preset_ui.lib.GENERAL)
            tracks={'camera','lamp'} if camera else {'bone','property','morph'}
            VmdImport.draw_settings(bank,context,layout,selected_modes,channels & tracks,paths,common_60,will_update)

    def draw_settings(self,context,layout,modes,channels,paths,common_60=None,will_update=None):
        target_60 = self.convert_to_60fps if common_60 is None else common_60
        from . import bridge_bake
        def prop(row,k,**kwargs):
            if isinstance(self,preset_ui.CameraBank):row.prop(self.owner,self.field(k),**kwargs)
            else:row.prop(self,k,**kwargs)
        label = '、'.join(vmd_profiles.LABELS[m] for m in vmd_profiles.LABELS if m in modes)
        allow_bone = 'bone' in channels
        allow_morph = 'morph' in channels
        title = '动作和表情' if modes == {'MOTION'} and allow_bone and allow_morph else label
        layout.label(text=('导入' + title + ' VMD') if title else 'VMD 通用导入设置')
        if 'camera' in channels and not any('camera' in vmd_profiles.capabilities(o) for o in context.selected_objects):
            camera = context.scene.camera
            if camera:
                layout.label(text='导入到活动相机：' + camera.name, icon='CAMERA_DATA')
        if allow_bone or channels.intersection({'camera', 'lamp'}):
            prop(layout, 'scale')
        prop(layout, 'margin')
        target = None
        if allow_bone:
            target = (bridge_bake.eligible_target(context, self, paths) if paths else
                      bridge_bake.import_target(context) if bridge_bake.supported() else None)
        source = layout.row()
        source.label(text='原 VMD 帧率')
        prop(source, 'bridge_source_rate', text='')
        timing = layout.row()
        timing.label(text='预设时间轴' if common_60 is not None else (label if len(modes) == 1 else '导入') + '时间轴')
        prop(timing, 'motion_timeline_fps', expand=True)
        if target:
            prop(layout, 'bridge_bake')
            if bridge_bake._job and self.bridge_bake:
                layout.label(text='内置桥正忙，取消勾选可直接导入动作', icon='INFO')
        if target and self.bridge_bake:
            model = target.mmd_root
            layout.label(text=bridge_bake.import_rate_summary(target_60, bake_setting=model.bridge_rate))
            prop(layout, 'bridge_show_settings', text='烘焙设置',
                        icon='TRIA_DOWN' if self.bridge_show_settings else 'TRIA_RIGHT', emboss=False)
            if self.bridge_show_settings:
                layout.prop(model, 'bridge_rate')
                layout.prop(model, 'bridge_preroll')
                layout.prop(model, 'bridge_tail')
                layout.prop(model, 'bridge_cut_buffer')
        else:
            source_rate = self.bridge_source_rate
            layout.label(text=bridge_bake.import_rate_summary(target_60, source_rate=source_rate))
        if target_60:
            if 'camera' in channels and self.bridge_source_rate == '30':
                prop(layout, 'repair_camera_cuts')
            native_60_direct = (self.bridge_source_rate == '60'
                                and not (target and self.bridge_bake))
            if not native_60_direct:
                if allow_bone or 'property' in channels:
                    prop(layout, 'repair_bone_cuts')
                if allow_morph:
                    prop(layout, 'repair_morph_cuts')
        time_scale = 2 if target_60 else 1
        start = (self.margin + 1) * time_scale
        if self.use_NLA:
            start += vmd_importer.nla_frame_offset(context.scene, time_scale)
        layout.label(text=f'VMD 第 0 帧导入位置：第 {start:.10g} 帧')
        from ..core.vmd.import_options import selected_model_roots
        if allow_bone and selected_model_roots(context):
            prop(layout, 'import_motion_audio')
            if self.import_motion_audio:
                prop(layout, 'replace_motion_audio')
                if self.replace_motion_audio:
                    layout.label(text='将替换当前场景所有声音条带', icon='INFO')
                from ..audio_transfer import audio_label, candidates, resolve_motion_audio, AudioError
                if paths:
                    files = candidates(self, paths)
                    if len(files) > 1:prop(layout, 'motion_audio_choice')
                    try:
                        audio = resolve_motion_audio(self, paths)
                        layout.label(text=audio_label(audio, len(files) > 1))
                    except AudioError:
                        layout.label(text='同目录有多个音频，请选择。', icon='INFO')
        prop(layout, 'use_NLA')

        if allow_bone:
            prop(layout, 'bone_mapper')
            if self.bone_mapper == 'RENAMED_BONES':
                prop(layout, 'rename_bones')
                prop(layout, 'use_underscore')
                prop(layout, 'dictionary')
            prop(layout, 'use_pose_mode')
        prop(layout, 'use_mirror', text='镜像' + label)

        target_fps = 60 if target_60 else 30
        prop(layout, 'update_scene_settings', text=f'更新场景设置（{target_fps} fps）')
        if not (self.update_scene_settings if will_update is None else will_update):
            render = context.scene.render
            scene_fps = render.fps / render.fps_base
            if abs(scene_fps - target_fps) > .0001:
                layout.label(text=f'场景 {scene_fps:.4g} fps，播放速度 {scene_fps / target_fps:.4g} 倍', icon='INFO')

    @diag.operation('导入 VMD','motion_in')
    def execute(self, context):
        from ..core.vmd.import_transaction import ImportTransaction
        from . import bridge_bake
        requested = vmd_profiles.operator_mode(self)
        paths = [os.path.join(self.directory, f.name) for f in self.files] or [self.filepath]
        try:
            plans = [(path, vmd_profiles.route(context, self.bridge_result_file or path, requested, strict=True))
                     for path in paths]
        except (ValueError,OSError) as error:
            bridge_bake.dismiss_import_preview()
            diag.record('识别 VMD 内容',error,group='motion_in')
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        if not any(mode for _, mode in plans):
            bridge_bake.dismiss_import_preview()
            self.report({'WARNING'}, vmd_profiles.unmatched_message(context, paths, requested))
            return {'CANCELLED'}
        if (self.bridge_bake and not self.bridge_result_file and len(plans) == 1 and plans[0][1] == 'MOTION'
                and bridge_bake.eligible_target(context, self, paths)):
            try:
                paths = [os.path.join(self.directory, f.name) for f in self.files] or [self.filepath]
                if len(paths) != 1:
                    raise ValueError('一次请选择一个角色动作 VMD')
                if not self.properties.is_property_set('convert_to_60fps'):
                    initialize_vmd_timing(self, context)
                started=bridge_bake.start_import(context, paths[0], self)
                self.report({'INFO'}, '已开始后台烘焙，可在 MMD 侧栏查看进度' if started else '请选择原模型，随后继续本次导入')
                return {'FINISHED'}
            except Exception as error:
                if not getattr(error,'_mmd_reported',False):
                    diag.record('从 VMD 启动烘焙',error)
                self.report({'ERROR'}, str(error))
                return {'CANCELLED'}
            finally:
                bridge_bake.dismiss_import_preview()
        bridge_bake.dismiss_import_preview()
        transaction = None
        pending_sources = {}
        display_policies = {}
        # Dense bridge captures hold hundreds of thousands of acyclic Python
        # records until the Blender curves are written. Resume cyclic collection
        # after those temporary records leave _execute_motion's scope.
        defer_gc = bool(self.bridge_result_file) and gc.isenabled()
        try:
            modes = {mode for _, mode in plans if mode}
            participants = set().union(*(vmd_profiles.selection_for(context, mode) for mode in modes))
            participants.update(r for obj in tuple(participants) if obj.type == 'ARMATURE'
                                for r in (mmd_model.Model.findRoot(obj),) if r)
            # Only a real, committed face-only import can advance the in-flight
            # guard. Never clear an earlier edit by taking a fresh snapshot.
            face_job = bridge_bake.before_face_import(participants) if 'MORPH' in modes and 'MOTION' not in modes else None
            imported_faces = set()
            previous_fps = (context.scene.render.fps, context.scene.render.fps_base)
            transaction = ImportTransaction(context, participants, include_armatures='MOTION' in modes)
            with transaction:
                if defer_gc:
                    gc.disable()
                result = self._execute_motion(context, pending_sources, plans, display_policies, imported_faces)
                if result == {'FINISHED'}:
                    transaction.commit()
        except Exception as error:
            diag.record('回导烘焙 VMD' if self.bridge_result_file else '导入 VMD',error,
                        group='bridge' if self.bridge_result_file else 'motion_in')
            logging.exception('VMD import failed; restoring the previous animation')
            message = '动作导入失败，已恢复导入前状态' if transaction and transaction.restored else '动作导入失败，可在 MMD 侧栏导出错误日志'
            self.report({'ERROR'}, '%s：%s' % (message, error))
            return {'CANCELLED'}
        finally:
            if defer_gc:
                gc.enable()
        if result == {'FINISHED'}:
            # A rejected or partly failed import must not change this switch.
            from ..core.vmd.display_import import apply_policy
            for root, policy in display_policies.items():
                apply_policy(root, policy)
            if display_policies:
                context.scene.frame_set(context.scene.frame_current, subframe=context.scene.frame_subframe)
            # Commit removes retired strips. Compare future edits with the
            # finished animation, including the NLA state Blender actually kept.
            for root, (source_path, composite, target_60, digest) in pending_sources.items():
                bridge_bake.remember_source(root, source_path, self, target_60, digest)
                root['_bridge_composite'] = composite
            if not self.bridge_result_file and previous_fps != (context.scene.render.fps, context.scene.render.fps_base):
                bridge_bake.accept_import_fps(context.scene, previous_fps)
            if face_job and face_job['root'] in imported_faces:
                bridge_bake.after_face_import(face_job)
        return result

    def _execute_motion(self, context, pending_sources, plans, display_policies, imported_faces):
        from ..core.vmd.import_options import selected_model_roots, clear_model_motion, clear_armature_motion, remove_unused_replaced_actions
        modes = {mode for _, mode in plans if mode}
        if not self.properties.is_property_set('convert_to_60fps'):
            initialize_vmd_timing(self, context)
        audio_roots = set(selected_model_roots(context))
        roots = set()
        cleared_arms, cleared_faces = set(), set()
        pose_reference = {}

        bone_mapper = (vmd_bone_mapper(self.bone_mapper, self.rename_bones, self.use_underscore, self.dictionary)
                       if 'MOTION' in modes else None)

        if self.bridge_result_file and self.bridge_name_map and 'MOTION' in modes:
            import json
            bone_mapper=bridge_wire_mapper(json.loads(self.bridge_name_map))
        imported_any = False
        # EXEC_DEFAULT callers can provide a single generic settings bank. Do
        # not replace it with uninitialized cam_* defaults in that case.
        # In 3.6 the virtual cam_motion_timeline_fps enum always reports
        # is_property_set=True. Its setter writes the two real flags below.
        separate_camera = getattr(self, 'cam_bank_ready', False) or (
            hasattr(self, 'cam_bank_ready') and any(
                self.properties.is_property_set('cam_' + k, ghost=False)
                for k in preset_ui.CAM_FIELDS if k != 'motion_timeline_fps'))
        camera_settings = preset_ui.CameraBank(self) if separate_camera else self
        target_60 = vmd_profiles.batch_timeline_60(context,modes,self,camera_settings)
        update_scene = False
        imported_targets = set()
        retired_actions = set()
        motion_audio_paths = []
        motion_audio_start = None
        motion_sources = {}
        source_digests = {}
        assigned_paths = {}
        group = False
        for filepath, mode in plans:
            if mode is None:
                self.report({'WARNING'}, '跳过 ' + os.path.basename(filepath) + '：' + ''.join(vmd_profiles.mismatch_lines(context,filepath,vmd_profiles.operator_mode(self))))
                continue
            settings = camera_settings if mode == 'CAMERA' else self
            start_time = time.time()
            tracks = vmd_profiles.file_sections(self.bridge_result_file or filepath)
            selected_objects = vmd_profiles.selection_for(context, mode)
            target_tracks = {track for obj in selected_objects for track in vmd_profiles.capabilities(obj)}
            selected_roots = [obj for obj in selected_objects if obj.mmd_type == 'ROOT']
            include_face = mode == 'MORPH' or (mode == 'MOTION' and 'morph' in tracks and bool(selected_roots)
                                                and not (self.bridge_result_file and self.bridge_keep_morphs))
            root_members = {}
            morph_blocked = {}
            for root in selected_roots:
                rig = mmd_model.Model(root)
                members = set()
                if include_face:
                    meshes = list(rig.meshes())
                    controller = rig.morph_slider.placeholder(binded=True)
                    members.update(meshes)
                    if controller:
                        members.add(controller)
                    morph_blocked.update(rig.morph_slider.vmd_blocked_keys(meshes, controller))
                if mode == 'MOTION' and rig.armature():
                    members.add(rig.armature())
                root_members[root] = members
                selected_objects.update(members)
                if mode == 'MORPH':
                    selected_objects.discard(root)
            roots.update(root_members)
            camera_redirects = {o: vmd_importer.VMDImporter.resolve_target(o) for o in selected_objects
                                if o.type == 'EMPTY' and o.mmd_type == 'CAMERA'}
            for root, camera in camera_redirects.items():
                if camera is not None:
                    selected_objects.discard(root)
                    selected_objects.add(camera)
            bone_cut_targets = {o for o in selected_objects if o.type == 'ARMATURE'}
            morph_cut_targets = {o for o in selected_objects if o.type == 'MESH'} if include_face else set()
            sections = ({'camera', 'lamp'} & target_tracks if mode == 'CAMERA'
                        else {'bone', 'property'} if mode == 'MOTION' else set())
            if include_face:
                sections.add('morph')
            importer = vmd_importer.VMDImporter(
                filepath=self.bridge_result_file or filepath,
                sections=sections,
                fingerprint=mode == 'MOTION' and not self.bridge_result_file,
                nla_at=self.bridge_nla_at if self.bridge_result_file and self.bridge_nla_at!=-1048574 else None,
                frame_origin=(self.bridge_frame_origin/(2 if target_60 else 1)
                              if self.bridge_result_file and self.bridge_frame_origin>=0 else None),
                source_rate=(self.bridge_result_rate if self.bridge_result_file else
                             int(settings.bridge_source_rate)),
                cut_source_path=self.bridge_cut_source if self.bridge_result_file else None,
                cut_source_rate=self.bridge_cut_source_rate,
                scale=settings.scale,
                bone_mapper=bone_mapper,
                use_pose_mode=self.use_pose_mode,
                frame_margin=settings.margin,
                use_mirror=settings.use_mirror,
                use_NLA=settings.use_NLA,
                convert_to_60fps=target_60,
                repair_camera_cuts=target_60 and settings.repair_camera_cuts and mode == 'CAMERA' and settings.bridge_source_rate == '30',
                repair_bone_cuts=target_60 and self.repair_bone_cuts and bool(bone_cut_targets),
                repair_morph_cuts=target_60 and self.repair_morph_cuts and bool(morph_cut_targets),
                bone_cut_targets=bone_cut_targets,
                morph_cut_targets=morph_cut_targets,
                morph_blocked=morph_blocked,
                )

            if importer.source_digest:
                source_digests[filepath] = importer.source_digest

            # Parse and match actual bone/morph names before destructive cleanup.
            # A camera-only/unmatched file must not clear a selected character.
            # Reset each root once, at its first compatible file in this batch.
            compatible_armatures = {obj for obj in bone_cut_targets
                                    if importer.has_data_for(obj, match_names=True, include_ik=False)}
            compatible_roots = {root for root, members in root_members.items() if members & compatible_armatures}
            if importer.property_only:
                compatible_roots.clear()
                compatible_armatures.clear()
            if compatible_armatures:
                from . import bridge_bake
                for armature in compatible_armatures:
                    owner = mmd_model.Model.findRoot(armature)
                    if owner and (self.bridge_result_file or
                                  bridge_bake._same_source(filepath, owner.get('_bridge_last_file'))):
                        bridge_bake._check_local_physics(owner, replace=not (self.use_NLA or self.use_pose_mode))
                        importer.bridge_targets.add(armature)
            display_targets = set()
            if mode == 'MOTION':
                # A selected root describes the intended receivers, not blanket
                # permission to write display flags from a different skeleton.
                selected_objects.difference_update(selected_roots)
                if 'bone' in tracks:
                    selected_objects.difference_update(bone_cut_targets - compatible_armatures)
                display_targets = {root for arm in compatible_armatures for root in (mmd_model.Model.findRoot(arm),) if root}
                if importer.property_only and 'bone' not in tracks and importer.display_policy[2]:
                    display_targets.update(selected_roots)
                    display_targets.update(root for arm in bone_cut_targets for root in (mmd_model.Model.findRoot(arm),) if root)
                # On armature-only import, route the model display track to the
                # root, not facial tracks or any other unexpected target.
                if importer.display_policy[2]:
                    selected_objects.update(display_targets)
            if self.use_pose_mode and mode == 'MOTION':
                # Keep the explicitly requested pose as the import reference,
                # even though old channels and the live pose are reset below.
                scene = context.scene
                frame, subframe = scene.frame_current, scene.frame_subframe
                revisit_pose = self.bridge_result_file and self.properties.is_property_set('bridge_pose_frame')
                try:
                    if revisit_pose:
                        at = self.bridge_pose_frame
                        scene.frame_set(math.floor(at), subframe=at-math.floor(at))
                    for armature in bone_cut_targets:
                        importer.prepare_pose_reference(armature, pose_reference)
                finally:
                    if revisit_pose:
                        scene.frame_set(frame, subframe=subframe)
            # Defer intermediate updates only for one plain bridge result.
            from ..core.vmd.import_options import can_group_pose_reset
            group = (bool(self.bridge_result_file) and not self.use_NLA and not self.use_pose_mode
                     and len(plans) == 1 and len(compatible_armatures) == 1 and len(root_members) <= 1
                     and can_group_pose_reset(context, next(iter(compatible_armatures))))
            for root, members in root_members.items():
                if include_face and root not in cleared_faces and any(
                        importer.has_data_for(o, match_names=True) for o in members & morph_cut_targets):
                    retired_actions.update(clear_model_motion(context, root, bones=False, group=group))
                    cleared_faces.add(root)
            for armature in compatible_armatures - cleared_arms:
                retired_actions.update(clear_armature_motion(context, armature, group=group))
            cleared_arms.update(compatible_armatures)
            # Redirect the selection only after a valid camera VMD is parsed.
            # Wrong/empty files and a cancelled dialog leave selection alone.
            for root, camera in camera_redirects.items():
                if camera is not None and importer.has_data_for(camera):
                    camera.select_set(True)
                    root.select_set(False)
                    if context.view_layer.objects.active == root:
                        context.view_layer.objects.active = camera
            assigned_targets = set()
            # If two selected meshes share one Key datablock, prefer the
            # explicitly allowed repair target before deduplicating that data.
            for i in sorted(selected_objects, key=lambda obj: (obj not in morph_cut_targets, obj.name)):
                target_key = importer.target_key(i)
                if target_key in assigned_targets:
                    continue
                assigned_targets.add(target_key)
                assigned = importer.assign(i)
                if assigned:
                    imported_targets.add(i)
                    if i in morph_cut_targets:
                        imported_faces.add(mmd_model.Model.findRoot(i))
                if assigned and (i in display_targets or i in compatible_armatures):
                    owner = i if i in display_targets else mmd_model.Model.findRoot(i)
                    if owner:
                        display_policies[owner] = importer.display_policy
                        if not importer.display_policy[2] and not self.use_NLA:
                            from ..core.vmd.display_import import retire_visibility
                            retire_visibility(owner, retired_actions)
                if assigned and (i in compatible_armatures or i in display_targets or i in morph_cut_targets):
                    # Remember every file that actually contributed to this
                    # character. A face-only clip must not become the body
                    # source or disappear when the sidebar bakes the result.
                    assigned_root = i if i in display_targets else mmd_model.Model.findRoot(i)
                    if assigned_root:
                        if i in compatible_armatures:
                            motion_sources[assigned_root] = filepath
                        assigned_paths.setdefault(assigned_root, set()).add(filepath)
            if importer.assigned_action_count:
                imported_any = True
                update_scene |= settings.update_scene_settings
            retired_actions.update(importer.replaced_actions)
            if compatible_roots & audio_roots and importer.assigned_action_count:
                motion_audio_paths.append(filepath)
                motion_audio_start = importer.motion_start_frame
            if mode == 'MOTION' and importer.assigned_action_count and not importer.property_only:
                for root in compatible_roots:
                    motion_sources[root] = filepath
                for arm in compatible_armatures:
                    root = mmd_model.Model.findRoot(arm)
                    if root:
                        motion_sources[root] = filepath
            if target_60 and (self.repair_bone_cuts or self.repair_morph_cuts):
                logging.info(' Motion cut repair: %s', importer.cut_repair_summary())
            logging.info(' Finished importing motion in %f seconds.', time.time() - start_time)

        if not imported_any:
            if any(obj.type == 'EMPTY' and obj.mmd_type == 'CAMERA' for obj in selected_objects):
                self.report({'WARNING'}, 'MMD_Camera 下没有唯一的 Camera，相机缺失时请先补全；有多个时请直接选中要导入的 Camera。')
            else:
                families={m for _,m in plans if m}
                why=('文件里有表情，但名称与所选角色的表情不匹配。' if families=={'MORPH'} else
                     '文件里有模型动作，但没有匹配的骨骼、表情或 IK。' if 'MOTION' in families else
                     '文件里有镜头或灯光动画，但未找到对应的相机或灯光。')
                self.report({'WARNING'}, why+'没有更改原动画。')
            return {'CANCELLED'}
        remove_unused_replaced_actions(retired_actions)
        if update_scene:
            auto_scene_setup.setupFrameRanges(imported=imported_targets)
            auto_scene_setup.setupFps(preserve_60=False,convert_to_60fps=target_60)
        # A successful single bridge import with a display policy always
        # evaluates the scene just after applying that policy in execute().
        # Don't evaluate the same frame twice before returning to Blender.
        if not (group and display_policies and not self.import_motion_audio):
            context.scene.frame_set(context.scene.frame_current, subframe=context.scene.frame_subframe)
        audio_path = None
        if self.import_motion_audio and motion_audio_paths:
            from ..audio_transfer import resolve_motion_audio, AudioError
            try:
                audio_path = (self.bridge_audio_path if self.bridge_result_file and
                              self.properties.is_property_set('bridge_audio_path') else
                              resolve_motion_audio(self, paths=motion_audio_paths))
            except (AudioError, OSError) as exc:
                self.report({'WARNING'}, '跳过音频，继续导入动作：' + str(exc))
        if audio_path:
            from ..audio_transfer import AudioReplacement
            replacement = AudioReplacement(context.scene, replace_existing=self.replace_motion_audio)
            try:
                replacement.stage_file(audio_path, motion_audio_start)
                replacement.commit()
                diag.clear('audio')
            except Exception as exc:
                diag.record('导入动作的配套音频',exc,group='audio')
                replacement.rollback()
                self.report({'WARNING'}, '动作已导入，音频未导入：' + str(exc))
        for root, source_path in motion_sources.items():
            composite = (root not in roots or self.use_NLA or len(assigned_paths.get(root, ())) > 1)
            pending_sources[root] = (source_path, composite, target_60, source_digests.get(source_path, ''))
        return {'FINISHED'}

    def invoke(self, context, event):
        explicit = self.convert_to_60fps if self.properties.is_property_set('convert_to_60fps') else None
        preset = vmd_profiles.default_preset(self, context)
        self.load_preferences_on_invoke(context, preset)
        initialize_vmd_timing(self, context, explicit)
        return ImportHelper.invoke(self, context, event)

    def cancel(self, context):
        from . import bridge_bake
        bridge_bake.dismiss_import_preview()
        self.restore_preferences_on_cancel()

_common_vmd_settings = {'margin', 'use_mirror', 'use_NLA', 'update_scene_settings', 'convert_to_60fps'}


def _vmd_properties(mode):
    settings = (_common_vmd_settings | {'bridge_source_rate', 'repair_morph_cuts'} if mode == 'MORPH'
                else _common_vmd_settings | {'scale', 'bridge_source_rate', 'repair_camera_cuts'})
    props = {}
    for name, prop in VmdImport.__annotations__.items():
        if name in settings or name in {'filepath', 'files', 'directory', 'filter_glob'}:
            props[name] = prop
        else:
            props[name] = prop.function(**dict(prop.keywords, options={'HIDDEN', 'SKIP_SAVE'}))
    return props


@preset_ui.managed
class ImportVmd(VmdImport, Operator, ImportHelper, PreferencesMixin):
    bl_idname = 'mmd_tools.import_vmd'
    bl_label = '导入 VMD'
    __annotations__ = dict(VmdImport.__annotations__)


@preset_ui.managed
class ImportVmdMorph(VmdImport, Operator, ImportHelper, PreferencesMixin):
    bl_idname = 'mmd_tools.import_vmd_morph'
    bl_label = '导入表情 VMD'
    bl_options = VmdImport.bl_options | {'INTERNAL'}
    __annotations__ = _vmd_properties('MORPH')

    @classmethod
    def poll(cls, context):
        return 'morph' in vmd_profiles.selection_channels(context)


@preset_ui.managed
class ImportVmdCamera(VmdImport, Operator, ImportHelper, PreferencesMixin):
    bl_idname = 'mmd_tools.import_vmd_camera'
    bl_label = '导入镜头 VMD'
    bl_options = VmdImport.bl_options | {'INTERNAL'}
    __annotations__ = _vmd_properties('CAMERA')

    @classmethod
    def poll(cls, context):
        return bool(vmd_profiles.selection_channels(context) & {'camera', 'lamp'})


@preset_ui.managed
class ImportVpd(Operator, ImportHelper, PreferencesMixin):
    bl_idname = 'mmd_tools.import_vpd'
    bl_label = 'Import VPD File (.vpd)'
    bl_description = "Import VPD file(s) to selected rig's pose library (.vpd)"
    bl_options = {'REGISTER', 'UNDO'}

    files: bpy.props.CollectionProperty(type=OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    directory: bpy.props.StringProperty(maxlen=1024, subtype='FILE_PATH', options={'HIDDEN', 'SKIP_SAVE'})

    filename_ext = '.vpd'
    filter_glob: bpy.props.StringProperty(default='*.vpd', options={'HIDDEN'})

    scale: bpy.props.FloatProperty(
        name='Scale',
        description='Scaling factor for importing the pose',
        default=0.08,
        )
    bone_mapper: bpy.props.EnumProperty(
        name='Bone Mapper',
        description='Select bone mapper',
        items=[
            ('BLENDER', 'Blender', 'Use blender bone name', 0),
            ('PMX', 'PMX', 'Use japanese name of MMD bone', 1),
            ('RENAMED_BONES', 'Renamed bones', 'Rename the bone of pose data to be blender suitable', 2),
            ],
        default='PMX',
        )
    rename_bones: bpy.props.BoolProperty(
        name='Rename Bones - L / R Suffix',
        description='Use Blender naming conventions for Left / Right paired bones',
        default=True,
        )
    use_underscore: bpy.props.BoolProperty(
        name="Rename Bones - Use Underscore",
        description='Will not use dot, e.g. if renaming bones, will use _R instead of .R',
        default=False,
        )
    dictionary: bpy.props.EnumProperty(
        name='Rename Bones To English',
        items=DictionaryEnum.get_dictionary_items,
        description='Translate bone names from Japanese to English using selected dictionary',
        )
    use_pose_mode: bpy.props.BoolProperty(
        name='Treat Current Pose as Rest Pose',
        description='You can pose the model to fit the original pose of a pose data, such as T-Pose or A-Pose',
        default=False,
        options={'SKIP_SAVE'},
        )

    @classmethod
    def poll(cls, context):
        return len(context.selected_objects) > 0

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'scale')

        layout.prop(self, 'bone_mapper')
        if self.bone_mapper == 'RENAMED_BONES':
            layout.prop(self, 'rename_bones')
            layout.prop(self, 'use_underscore')
            layout.prop(self, 'dictionary')
        layout.prop(self, 'use_pose_mode')

    @diag.operation('导入 VPD 姿势','pose_in')
    def execute(self, context):
        selected_objects = set(context.selected_objects)
        for i in frozenset(selected_objects):
            root = mmd_model.Model.findRoot(i)
            if root == i:
                rig = mmd_model.Model(root)
                selected_objects.add(rig.armature())
                selected_objects.add(rig.morph_slider.placeholder())
                selected_objects |= set(rig.meshes())

        bone_mapper = None
        if self.bone_mapper == 'PMX':
            bone_mapper = makePmxBoneMap
        elif self.bone_mapper == 'RENAMED_BONES':
            bone_mapper = vmd_importer.RenamedBoneMapper(
                rename_LR_bones=self.rename_bones,
                use_underscore=self.use_underscore,
                translator=DictionaryEnum.get_translator(self.dictionary),
                ).init

        for f in self.files:
            importer = vpd_importer.VPDImporter(
                filepath=os.path.join(self.directory, f.name),
                scale=self.scale,
                bone_mapper=bone_mapper,
                use_pose_mode=self.use_pose_mode,
                )
            for i in selected_objects:
                importer.assign(i)
        return {'FINISHED'}

    def invoke(self, context, event):
        self.load_preferences_on_invoke(context, "default_vpd_import_preset")
        return ImportHelper.invoke(self, context, event)

    def cancel(self, context):
        self.restore_preferences_on_cancel()

@preset_ui.managed
class ExportPmx(Operator, ExportHelper, PreferencesMixin):
    auto_texture_rel_path_depth: bpy.props.IntProperty(
        name='贴图子目录层数', description='复制贴图且材质未指定路径时：0 只保留文件名，1 保留上一级，-1 保留全部子目录',
        default=1, min=-1, soft_max=4)
    bl_idname = 'mmd_tools.export_pmx'
    bl_label = 'Export PMX File (.pmx)'
    bl_description = 'Export selected MMD model(s) to PMX file(s) (.pmx)'
    bl_options = set()

    filename_ext = '.pmx'
    filter_glob: bpy.props.StringProperty(default='*.pmx', options={'HIDDEN'})

    scale: bpy.props.FloatProperty(
        name='Scale',
        description='Scaling factor for exporting the model',
        default=12.5,
        )
    copy_textures: bpy.props.BoolProperty(
        name='Copy textures',
        description='Copy textures',
        default=True,
        )
    sort_materials: bpy.props.BoolProperty(
        name='Sort Materials',
        description=('Sort materials for alpha blending. '
                     'WARNING: Will not work if you have ' +
                     'transparent meshes inside the model. ' +
                     'E.g. blush meshes'),
        default=False,
        )
    disable_specular: bpy.props.BoolProperty(
        name='Disable SPH/SPA',
        description='Disables all the Specular Map textures. It is required for some MME Shaders.',
        default=False,
        )
    visible_meshes_only: bpy.props.BoolProperty(
        name='Visible Meshes Only',
        description='Export visible meshes only',
        default=False,
        )
    overwrite_bone_morphs_from_pose_library: bpy.props.BoolProperty(
        name='Overwrite Bone Morphs',
        description='Overwrite the bone morphs from active pose library before exporting.',
        default=False,
        )
    translate_in_presets: bpy.props.BoolProperty(
        name='(Experimental) Translate in Presets',
        description='Translate in presets before exporting.',
        default=False,
        )
    sort_vertices: bpy.props.EnumProperty(
        name='Sort Vertices',
        description='Choose the method to sort vertices',
        items=[
            ('NONE', 'None', 'No sorting', 0),
            ('BLENDER', 'Blender', "Use blender's internal vertex order", 1),
            ('CUSTOM', 'Custom', 'Use custom vertex weight of vertex group "mmd_vertex_order"', 2),
            ],
        default='NONE',
        )
    log_level: bpy.props.EnumProperty(
        name='Log level',
        description='Select log level',
        items=LOG_LEVEL_ITEMS,
        default='DEBUG',
        )
    save_log: bpy.props.BoolProperty(
        name='Create a log file',
        description='Create a log file',
        default=False,
        )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj in context.selected_objects and mmd_model.Model.findRoot(obj)

    @diag.operation('导出 PMX 模型','model_out')
    def execute(self, context):
        requested = self.filepath
        folder = os.path.dirname(requested)
        models = {mmd_model.Model.findRoot(i) for i in context.selected_objects}
        models.discard(None)
        if not models:
            return {'CANCELLED'}
        try:
            plan = []
            reserved = set()
            for root in sorted(models, key=lambda obj: (obj.name.casefold(), obj.name)):
                target = requested
                if len(models) > 1:
                    base = bpy.path.clean_name(root.name).rstrip(' .') or 'model'
                    if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', base, re.I):
                        base = '_' + base
                    name = base
                    index = 1
                    while True:
                        directory = os.path.join(folder, name)
                        target = os.path.join(directory, name + '.pmx')
                        key = os.path.normcase(os.path.realpath(directory)).casefold()
                        # The file picker never confirmed replacement of derived files.
                        if key not in reserved and not os.path.lexists(directory):
                            reserved.add(key)
                            break
                        index += 1
                        name = '%s_%d' % (base, index)
                plan.append((root, target))
            for root, target in plan:
                if len(plan) > 1:
                    os.makedirs(os.path.dirname(target), exist_ok=False)
                self.filepath = target
                if self._do_execute(context, root) == {'CANCELLED'}:
                    return {'CANCELLED'}
        except Exception:
            diag.record('导出 PMX 模型',group='model_out')
            self.report({'ERROR'}, traceback.format_exc())
            return {'CANCELLED'}
        finally:
            self.filepath = requested
        return {'FINISHED'}

    def _do_execute(self, context, root):
        logger = logging.getLogger()
        logger.setLevel(self.log_level)
        if self.save_log:
            handler = log_handler(self.log_level, filepath=self.filepath + '.mmd_tools.export.log')
            logger.addHandler(handler)

        rig = mmd_model.Model(root)
        arm = rig.armature()
        if arm is None:
            self.report({'ERROR'}, iface_('[Skipped] The armature object of MMD model "%s" can\'t be found')%root.name)
            return {'CANCELLED'}
        orig_pose_position = None
        if not root.mmd_root.is_built: # use 'REST' pose when the model is not built
            orig_pose_position = arm.data.pose_position
            arm.data.pose_position = 'REST'
            arm.update_tag()
            context.scene.frame_set(context.scene.frame_current)

        try:
            meshes = rig.meshes()
            if self.visible_meshes_only:
                meshes = (x for x in meshes if x in context.visible_objects)
            pmx_exporter.export(
                filepath=self.filepath,
                scale=self.scale,
                root=rig.rootObject(),
                armature=rig.armature(),
                meshes=meshes,
                rigid_bodies=rig.rigidBodies(),
                joints=rig.joints(),
                copy_textures=self.copy_textures,
                auto_texture_rel_path_depth=self.auto_texture_rel_path_depth,
                overwrite_bone_morphs_from_pose_library=self.overwrite_bone_morphs_from_pose_library,
                translate_in_presets=self.translate_in_presets,
                sort_materials=self.sort_materials,
                sort_vertices=self.sort_vertices,
                disable_specular=self.disable_specular,
                )
            self.report({'INFO'}, iface_('Exported MMD model "%s" to "%s"')%(root.name, self.filepath))
        except Exception as e:
            err_msg = traceback.format_exc()
            logging.error(err_msg)
            raise
        finally:
            if orig_pose_position:
                arm.data.pose_position = orig_pose_position
            if self.save_log:
                logger.removeHandler(handler)

        return {'FINISHED'}

    def invoke(self, context, event):
        self.load_preferences_on_invoke(context, "default_pmx_export_preset")
        return ExportHelper.invoke(self, context, event)

    def cancel(self, context):
        self.restore_preferences_on_cancel()

@preset_ui.managed
class ExportVmd(Operator, ExportHelper, PreferencesMixin):
    bl_idname = 'mmd_tools.export_vmd'
    bl_label = 'Export VMD File (.vmd)'
    bl_description = 'Export motion data of active object to a VMD file (.vmd)'
    bl_options = set()

    filename_ext = '.vmd'
    filter_glob: bpy.props.StringProperty(default='*.vmd', options={'HIDDEN'})

    scale: bpy.props.FloatProperty(
        name='Scale',
        description='Scaling factor for exporting the motion',
        default=12.5,
        )
    use_pose_mode: bpy.props.BoolProperty(
        name='Treat Current Pose as Rest Pose',
        description='You can pose the model to export a motion data to different pose base, such as T-Pose or A-Pose',
        default=False,
        options={'SKIP_SAVE'},
        )
    use_frame_range: bpy.props.BoolProperty(
        name='Use Frame Range',
        description = 'Export frames only in the frame range of context scene',
        default = False,
        )
    use_morph_limits: bpy.props.BoolProperty(
        name='Apply Morph Limits',
        description='Export shape key limits and curve modifiers with sparse VMD keys',
        default=False,
        )

    def draw(self, context):
        for prop in ('scale', 'use_pose_mode', 'use_frame_range'):
            self.layout.prop(self, prop)
        obj = context.active_object
        if obj and (obj.mmd_type == 'ROOT' or getattr(obj.data, 'shape_keys', None)):
            self.layout.prop(self, 'use_morph_limits')

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if obj is None:
            return False

        if obj.mmd_type == 'PLACEHOLDER' and obj.type == 'MESH':
            keys = obj.data.shape_keys
            return bool(keys and keys.key_blocks and not keys.key_blocks[0].mute)
        if obj.mmd_type == 'ROOT':
            return True
        if obj.mmd_type == 'NONE' and (obj.type == 'ARMATURE' or getattr(obj.data, 'shape_keys', None)):
            return True
        if MMDCamera.isMMDCamera(obj) or MMDLamp.isMMDLamp(obj):
            return True

        return False

    @diag.operation('导出 VMD','motion_out')
    def execute(self, context):
        params = {
            'filepath':self.filepath,
            'scale':self.scale,
            'use_pose_mode':self.use_pose_mode,
            'use_frame_range':self.use_frame_range,
            'use_morph_limits':self.use_morph_limits,
            }

        obj = context.active_object
        if obj.mmd_type == 'ROOT':
            rig = mmd_model.Model(obj)
            bound = rig.morph_slider.placeholder(binded=True)
            meshes = list(rig.meshes())
            params['morph_meshes'] = ([bound] if bound else []) + meshes
            params['morph_blocked'] = rig.morph_slider.vmd_blocked_keys(meshes, bound)
            params['armature'] = rig.armature()
            params['model_name'] = obj.mmd_root.name or obj.name
        elif getattr(obj.data, 'shape_keys', None):
            params['mesh'] = obj
            if obj.mmd_type != 'PLACEHOLDER':
                root = mmd_model.Model.findRoot(obj)
                if root:
                    rig = mmd_model.Model(root)
                    bound = rig.morph_slider.placeholder(binded=True)
                    if bound:
                        params['morph_meshes'] = [bound, obj]
                        params['morph_blocked'] = rig.morph_slider.vmd_blocked_keys(list(rig.meshes()), bound)
            params['model_name'] = obj.name
        elif obj.type == 'ARMATURE':
            params['armature'] = obj
            params['model_name'] = obj.name
        else:
            for i in context.selected_objects:
                if MMDCamera.isMMDCamera(i):
                    params['camera'] = i
                elif MMDLamp.isMMDLamp(i):
                    params['lamp'] = i

        try:
            start_time = time.time()
            vmd_exporter.VMDExporter().export(**params)
            logging.info(' Finished exporting motion in %f seconds.', time.time() - start_time)
        except ValueError as exc:
            diag.record('导出 VMD',group='motion_out')
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        except Exception as e:
            err_msg = traceback.format_exc()
            logging.error(err_msg)
            diag.record('导出 VMD',group='motion_out')
            self.report({'ERROR'}, err_msg)
            return {'CANCELLED'}

        return {'FINISHED'}

    def invoke(self, context, event):
        self.load_preferences_on_invoke(context, "default_vmd_export_preset")
        return ExportHelper.invoke(self, context, event)

    def cancel(self, context):
        self.restore_preferences_on_cancel()

_vpd_pose_items_cache = {}


def _vpd_export_armature(context):
    obj = context.active_object
    root = mmd_model.Model.findRoot(obj)
    return mmd_model.Model(root).armature() if root else (obj if obj and obj.type == 'ARMATURE' else None)


def _vpd_pose_items(self, context):
    from ..core.pose_library import get_library
    library = get_library(_vpd_export_armature(context)) if context else None
    items = [('-1', '姿态库当前选中项', '使用姿态库中的活动姿态')]
    if library:
        items += [(str(i), marker.name, '第 %d 帧' % marker.frame) for i, marker in enumerate(library.pose_markers)]
    return _vpd_pose_items_cache.setdefault(tuple(items), items)


@preset_ui.managed
class ExportVpd(Operator, ExportHelper, PreferencesMixin):
    bl_idname = 'mmd_tools.export_vpd'
    bl_label = 'Export VPD File (.vpd)'
    bl_description = 'Export to VPD file(s) (.vpd)'
    bl_description = "Export active rig's pose library to VPD file(s) (.vpd)"
    bl_options = set()

    filename_ext = '.vpd'
    filter_glob: bpy.props.StringProperty(default='*.vpd', options={'HIDDEN'})

    scale: bpy.props.FloatProperty(
        name='Scale',
        description='Scaling factor for exporting the pose',
        default=12.5,
        )
    pose_type: bpy.props.EnumProperty(
        name='Pose Type',
        description='Choose the pose type to export',
        items=[
            ('CURRENT', 'Current Pose', 'Current pose of the rig', 0),
            ('ACTIVE', 'Active Pose', "Active pose of the rig's pose library", 1),
            ('ALL', 'All Poses', "All poses of the rig's pose library (the pose name will be the file name)", 2),
            ],
        default='CURRENT',
        )
    pose_index: bpy.props.EnumProperty(name='导出姿态', items=_vpd_pose_items, options={'SKIP_SAVE'})
    use_pose_mode: bpy.props.BoolProperty(
        name='Treat Current Pose as Rest Pose',
        description='You can pose the model to export a pose data to different pose base, such as T-Pose or A-Pose',
        default=False,
        options={'SKIP_SAVE'},
        )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if obj is None:
            return False

        if obj.mmd_type == 'ROOT':
            return True
        if obj.mmd_type == 'NONE' and (obj.type == 'ARMATURE' or getattr(obj.data, 'shape_keys', None)):
            return True

        return False

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'scale')
        layout.prop(self, 'pose_type', expand=True)
        if self.pose_type != 'CURRENT':
            layout.prop(self, 'use_pose_mode')
            armature = _vpd_export_armature(context)
            if armature:
                layout.prop(armature, 'mmd_pose_library')
            if self.pose_type == 'ACTIVE':
                layout.prop(self, 'pose_index')

    @diag.operation('导出 VPD 姿势','pose_out')
    def execute(self, context):
        params = {
            'filepath':self.filepath,
            'scale':self.scale,
            'pose_type':self.pose_type,
            'pose_index':int(self.pose_index or '-1'),
            'use_pose_mode':self.use_pose_mode,
            }

        obj = context.active_object
        if obj.mmd_type == 'ROOT':
            rig = mmd_model.Model(obj)
            params['mesh'] = rig.morph_slider.placeholder(binded=True) or rig.firstMesh()
            params['armature'] = rig.armature()
            params['model_name'] = obj.mmd_root.name or obj.name
        elif getattr(obj.data, 'shape_keys', None):
            params['mesh'] = obj
            params['model_name'] = obj.name
        elif obj.type == 'ARMATURE':
            params['armature'] = obj
            params['model_name'] = obj.name

        try:
            vpd_exporter.VPDExporter().export(**params)
        except Exception as e:
            err_msg = traceback.format_exc()
            logging.error(err_msg)
            diag.record('导出 VPD 姿势',group='pose_out')
            self.report({'ERROR'}, err_msg)
            return {'CANCELLED'}
        return {'FINISHED'}

    def invoke(self, context, event):
        self.load_preferences_on_invoke(context, "default_vpd_export_preset")
        return ExportHelper.invoke(self, context, event)

    def cancel(self, context):
        self.restore_preferences_on_cancel()
