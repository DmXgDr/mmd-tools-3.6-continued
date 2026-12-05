"""Shared VMD target and file routing for import, drag/drop and the sidebar."""
from .. import auto_scene_setup
from ..core.model import Model
from ..core.lamp import MMDLamp
from ..core.vmd.bridge_timing import file_sections


LABELS = {'MOTION': '动作', 'MORPH': '表情', 'CAMERA': '镜头'}
OPERATORS = {'MOTION': 'import_vmd', 'MORPH': 'import_vmd_morph', 'CAMERA': 'import_vmd_camera'}
PREFERENCES = {'MOTION': 'default_vmd_import_preset', 'MORPH': 'default_vmd_morph_import_preset',
               'CAMERA': 'default_vmd_camera_import_preset'}


def capabilities(obj):
    if obj is None:
        return ()
    kind = obj.mmd_type
    if obj.type == 'CAMERA' or kind == 'CAMERA':
        return ('camera',)
    if obj.type in {'LIGHT', 'LAMP'} or MMDLamp.isMMDLamp(obj):
        return ('lamp',)
    if kind == 'ROOT':
        return ('bone', 'property', 'morph') if Model(obj).armature() else ('morph',)
    if obj.type == 'ARMATURE':
        return ('bone', 'property')
    if kind == 'PLACEHOLDER':
        return ('morph',)
    if obj.type == 'MESH' and kind == 'NONE':
        root = Model.findRoot(obj)
        if root:
            return capabilities(root)
        if getattr(obj.data, 'shape_keys', None):
            return ('morph',)
    return ()


def modes(channels):
    return tuple(mode for mode, tracks in (('MOTION', ('bone', 'property')), ('MORPH', ('morph',)),
                                           ('CAMERA', ('camera', 'lamp'))) if channels.intersection(tracks))


def selection_channels(context):
    return {track for obj in context.selected_objects for track in capabilities(obj)}


def route(context, path, requested='AUTO', *, strict=False):
    sections = file_sections(path, strict=strict)
    available = selection_channels(context) & sections
    if not (available - {'property'}) and 'camera' in sections and fallback_camera(context):
        available = {'camera'}
    candidates = modes(available)
    if requested != 'AUTO':
        return requested if requested in candidates else None
    preferred = modes(available.intersection(capabilities(context.active_object)))
    return next(iter(preferred or candidates), None)


def fallback_camera(context):
    camera = context.scene.camera
    if camera is None or camera.type != 'CAMERA' or context.view_layer.objects.get(camera.name) != camera:
        return None
    channels = selection_channels(context)
    return camera if not context.selected_objects or channels.intersection({'bone', 'morph', 'property'}) else None


def selection_for(context, mode):
    selected = set()
    for obj in context.selected_objects:
        if mode not in modes(set(capabilities(obj))):
            continue
        if obj.type == 'MESH' and obj.mmd_type == 'NONE':
            obj = Model.findRoot(obj) or obj
        selected.add(obj)
    if mode == 'CAMERA' and not any('camera' in capabilities(obj) for obj in selected):
        camera = fallback_camera(context)
        if camera:
            selected.add(camera)
    return selected


TRACKS = {'MOTION': {'bone', 'property', 'morph'}, 'MORPH': {'morph'}, 'CAMERA': {'camera', 'lamp'}}


def import_channels(context, paths, requested='AUTO'):
    profiles, channels = set(), set()
    for path in paths:
        mode = route(context, path, requested)
        if mode:
            profiles.add(mode)
            available = {c for obj in selection_for(context, mode) for c in capabilities(obj)}
            channels.update(available & file_sections(path) & TRACKS[mode])
    return profiles, channels


def unmatched_message(context, paths):
    sections = set().union(*(file_sections(path) for path in paths))
    if 'camera' in sections and not selection_for(context, 'CAMERA'):
        return '检测到镜头 VMD，请设置当前场景的活动相机，或选中要导入的相机'
    return 'VMD 中没有可导入当前对象的轨道'


def preferred_fps(context):
    addon = context.preferences.addons.get('mmd_tools')
    pref = addon.preferences.vmd_frame_preference if addon else 'SCENE'
    if pref == 'SCENE':
        return 60 if auto_scene_setup.is_60_fps(context.scene) else 30
    return int(pref)


def default_preset(operator, context):
    mode = operator_mode(operator)
    if mode == 'AUTO':
        return 'default_vmd_60_import_preset' if preferred_fps(context) == 60 else 'default_vmd_import_preset'
    return PREFERENCES[mode]


def operator_mode(operator):
    name = getattr(type(operator), 'bl_idname', '').split('.')[-1]
    return {'import_vmd_morph': 'MORPH', 'import_vmd_camera': 'CAMERA'}.get(name, 'AUTO')
