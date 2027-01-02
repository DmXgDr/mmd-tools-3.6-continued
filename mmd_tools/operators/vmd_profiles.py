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


def preview_channels(context, requested='AUTO'):
    """Before the file is known, describe the selected receivers, not a fictitious VMD."""
    channels = selection_channels(context)
    if not channels and fallback_camera(context):
        channels = {'camera'}
    if requested != 'AUTO':
        channels &= TRACKS[requested]
    profiles = set(modes(channels))
    # A character has one combined motion+face panel, not two import buttons.
    if 'MOTION' in profiles and 'MORPH' in profiles:
        profiles.remove('MORPH')
    return profiles, channels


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


def mismatch_lines(context, path, requested='AUTO'):
    """Name the file first, then the receiver or the next useful action."""
    try:
        tracks = file_sections(path, strict=True)
    except ValueError:
        return ('无法读取这个 VMD 文件。', '请检查文件是否完整，或重新导出。')
    if not tracks:
        return ('这个 VMD 没有关键帧。', '请选择含有动作、表情或镜头的文件。')
    if tracks == {'shadow'}:
        return ('这个 VMD 只有自阴影关键帧。', '此导入器不支持自阴影动画。')
    caps = selection_channels(context)
    if requested != 'AUTO':
        caps &= TRACKS[requested]
    camera = 'camera' in tracks
    lamp = 'lamp' in tracks
    bone = bool(tracks & {'bone','property'})
    face = 'morph' in tracks
    if bone or face:
        title = '模型动作文件' if bone else '模型表情文件'
        help_ = ('请选中角色、角色网格或骨架。' if bone else
                 '请选中角色、角色网格或 .placeholder。')
        if not camera and not lamp:
            if 'camera' in caps or requested == 'CAMERA':
                return ('你导入的是'+title+'，不是镜头动作。',help_)
            if 'lamp' in caps:
                return ('你导入的是'+title+'，不是灯光动画。',help_)
            if bone and not face and 'morph' in caps:
                return ('这个文件是模型动作，不含表情。',help_)
            if face and not bone and 'bone' in caps:
                return ('这个文件是模型表情，不含骨骼动作。',help_)
            return ('你导入的是'+title+'。',help_)
    if camera and lamp:
        return ('这个文件含有镜头和灯光动画。','请选中相机或灯光，再导入。')
    if camera:
        if 'lamp' in caps:return ('这个文件是镜头动作，不是灯光动画。','请选中相机，再导入。')
        return ('你导入的是镜头动作文件。','请选中相机，或设置场景的活动相机。')
    if lamp:
        return ('这个文件是灯光动画，不是镜头动作。' if 'camera' in caps else '你导入的是灯光动画文件。',
                '请选中灯光，再导入。')
    return ('这个 VMD 不含可导入的动画。','请检查导出时勾选的内容。')


def unmatched_message(context, paths, requested='AUTO'):
    import os
    return '；'.join((os.path.basename(p)+'：' if len(paths)>1 else '')+
                    ''.join(mismatch_lines(context,p,requested)) for p in paths)


def preferred_fps(context):
    addon = context.preferences.addons.get('mmd_tools')
    pref = addon.preferences.vmd_frame_preference if addon else 'SCENE'
    if pref == 'SCENE':
        from . import bridge_bake
        return bridge_bake.pending_fps(context.scene) or (60 if auto_scene_setup.is_60_fps(context.scene) else 30)
    return int(pref)


def batch_timeline_60(context, modes, role, camera):
    """One destination clock per import. The two *source* rates remain independent."""
    if 'CAMERA' not in modes:
        return role.convert_to_60fps
    if not (modes & {'MOTION', 'MORPH'}) or camera.convert_to_60fps == role.convert_to_60fps:
        return camera.convert_to_60fps
    return preferred_fps(context) == 60


def default_preset(operator, context):
    mode = operator_mode(operator)
    if mode == 'AUTO':
        return 'default_vmd_60_import_preset' if preferred_fps(context) == 60 else 'default_vmd_import_preset'
    return PREFERENCES[mode]


def operator_mode(operator):
    name = getattr(type(operator), 'bl_idname', '').split('.')[-1]
    return {'import_vmd_morph': 'MORPH', 'import_vmd_camera': 'CAMERA'}.get(name, 'AUTO')
