# -*- coding: utf-8 -*-
""" MMDモデルパラメータ用Prop
"""
import bpy
import mmd_tools.core.model as mmd_model
from mmd_tools import utils
from mmd_tools.bpyutils import set_objects_hidden, SceneOp, activate_layer_collection
from mmd_tools.core.material import FnMaterial
from mmd_tools.core.sdef import FnSDEF
from mmd_tools.properties.morph import (BoneMorph, GroupMorph, MaterialMorph,
                                        UVMorph, VertexMorph)
from mmd_tools.properties.translations import MMDTranslation


def _property_link(owner, path, target, target_path, variable, invert, active):
    # Automatic imports must not replace or remove someone else's driver.
    ad = owner.id_data.animation_data
    full_path = owner.path_from_id(path) if owner != owner.id_data else path
    fc = ad.drivers.find(full_path) if ad else None
    expr = 'not ' if invert else ''
    if fc:
        d = fc.driver
        if len(d.variables) != 1 or d.type != 'SCRIPTED':
            return
        v = d.variables[0]
        if not (v.type == 'SINGLE_PROP' and v.name in (variable+'0', variable+'1') and
                v.targets[0].id == target and v.targets[0].data_path == target_path and d.expression == expr+v.name):
            return
        if not active:
            owner.driver_remove(path)
            if path == 'influence':
                owner.influence = float(bool(target.path_resolve(target_path)))
    elif active:
        if ad and ad.action and ad.action.fcurves.find(full_path):
            return
        d = owner.driver_add(path).driver
        v = d.variables.new()
        v.name = variable+'1'
        v.type = 'SINGLE_PROP'
        v.targets[0].id = target
        v.targets[0].data_path = target_path
        d.expression = expr + v.name


def _toggleUsePropertyDriver(self, context):
    root = self.id_data
    rig = mmd_model.Model(root)
    bones = getattr((rig.armature() or root).pose, 'bones', ())
    ik_map = {bones[c.subtarget]: (b, c) for b in bones for c in b.constraints if c.type == 'IK' and c.is_valid and c.subtarget in bones}
    for ik, (b, c) in ik_map.items():
        target_path = ik.path_from_id('mmd_ik_toggle')
        _property_link(c, 'influence', ik.id_data, target_path, 'use_ik', False, self.use_property_driver)
        b = b if c.use_tail else b.parent
        for b in ([b]+b.parent_recursive)[:c.chain_count]:
            c = next((c for c in b.constraints if c.type == 'LIMIT_ROTATION' and not c.mute), None)
            if c:
                _property_link(c, 'influence', ik.id_data, target_path, 'use_ik', False, self.use_property_driver)
    from ..core.vmd.display_import import keyed_visibility
    for mesh in rig.meshes():
        for path in ('hide_viewport', 'hide_render'):
            # A disabled part stays disabled. Only channels originally on
            # receive our driver, so disabling it can safely restore them.
            if self.use_property_driver and (getattr(mesh, path) or keyed_visibility(mesh.animation_data, path)):
                continue
            _property_link(mesh, path, root, 'mmd_root.show_meshes', 'show', True, self.use_property_driver)


# ===========================================
# Callback functions
# ===========================================


def _toggleUseToonTexture(self, context):
    root = self.id_data
    use_toon = self.use_toon_texture
    for i in mmd_model.Model(root).meshes():
        for m in i.data.materials:
            if m:
                FnMaterial(m).use_toon_texture(use_toon)


def _toggleUseSphereTexture(self, context):
    root = self.id_data
    use_sphere = self.use_sphere_texture
    for i in mmd_model.Model(root).meshes():
        for m in i.data.materials:
            if m:
                FnMaterial(m).use_sphere_texture(use_sphere, i)


def _toggleUseSDEF(self, context):
    root = self.id_data
    mute_sdef = not self.use_sdef
    for i in mmd_model.Model(root).meshes():
        FnSDEF.mute_sdef_set(i, mute_sdef)


def _toggleVisibilityOfMeshes(self, context):
    if self.use_property_driver:
        # The drivers already gate both render and viewport. Never flatten
        # the per-part switches or per-view-layer eye states as well.
        return
    root = self.id_data
    hide = not self.show_meshes
    meshes = list(mmd_model.Model(root).meshes())
    set_objects_hidden(context, meshes, hide)
    for i in meshes:
        i.hide_render = hide
    if hide and context.active_object is None:
        SceneOp(context).active_object = root


def _show_meshes_get(prop):
    return prop.get('show_meshes', True)


def _show_meshes_set(prop, v):
    if v != prop.get('show_meshes', None):
        prop['show_meshes'] = v
        _toggleVisibilityOfMeshes(prop, bpy.context)


def _toggleVisibilityOfRigidBodies(self, context):
    root = self.id_data
    hide = not self.show_rigid_bodies
    set_objects_hidden(context, mmd_model.Model(root).rigidBodies(), hide)
    if hide and context.active_object is None:
        SceneOp(context).active_object = root


def _toggleVisibilityOfJoints(self, context):
    root = self.id_data
    hide = not self.show_joints
    set_objects_hidden(context, mmd_model.Model(root).joints(), hide)
    if hide and context.active_object is None:
        SceneOp(context).active_object = root


def _toggleVisibilityOfTemporaryObjects(self, context):
    root = self.id_data
    hide = not self.show_temporary_objects
    with activate_layer_collection(root):
        set_objects_hidden(context, mmd_model.Model(root).temporaryObjects(), hide)
    if hide and context.active_object is None:
        SceneOp(context).active_object = root


def _toggleShowNamesOfRigidBodies(self, context):
    root = self.id_data
    for i in mmd_model.Model(root).rigidBodies():
        i.show_name = root.mmd_root.show_names_of_rigid_bodies


def _toggleShowNamesOfJoints(self, context):
    root = self.id_data
    for i in mmd_model.Model(root).joints():
        i.show_name = root.mmd_root.show_names_of_joints


def _setVisibilityOfMMDRigArmature(prop, v):
    root = prop.id_data
    arm = mmd_model.FnModel.find_armature(root)
    if arm:
        if not v and bpy.context.active_object == arm:
            SceneOp(bpy.context).active_object = root
        arm.hide = not v


def _getVisibilityOfMMDRigArmature(prop):
    if prop.id_data.mmd_type != 'ROOT':
        return False
    arm = mmd_model.FnModel.find_armature(prop.id_data)
    r = arm and not arm.hide
    # Returning the non-BOOL type will raise a exception in the library override mode.
    return bool(r)


def _setActiveRigidbodyObject(prop, v):
    objects = SceneOp(bpy.context).id_objects
    if 0 <= v < len(objects) and mmd_model.isRigidBodyObject(objects[v]):
        utils.selectAObject(objects[v])
    prop['active_rigidbody_object_index'] = v


def _getActiveRigidbodyObject(prop):
    scene = SceneOp(bpy.context)
    active_obj = scene.active_object
    if mmd_model.isRigidBodyObject(active_obj):
        prop['active_rigidbody_object_index'] = scene.id_objects.find(active_obj.name)
    return prop.get('active_rigidbody_object_index', 0)


def _setActiveJointObject(prop, v):
    objects = SceneOp(bpy.context).id_objects
    if 0 <= v < len(objects) and mmd_model.isJointObject(objects[v]):
        utils.selectAObject(objects[v])
    prop['active_joint_object_index'] = v


def _getActiveJointObject(prop):
    scene = SceneOp(bpy.context)
    active_obj = scene.active_object
    if mmd_model.isJointObject(active_obj):
        prop['active_joint_object_index'] = scene.id_objects.find(active_obj.name)
    return prop.get('active_joint_object_index', 0)


def _setActiveMorph(prop, v):
    if 'active_morph_indices' not in prop:
        prop['active_morph_indices'] = [0]*5
    prop['active_morph_indices'][prop.get('active_morph_type', 3)] = v


def _getActiveMorph(prop):
    if 'active_morph_indices' in prop:
        return prop['active_morph_indices'][prop.get('active_morph_type', 3)]
    return 0


def _setActiveMeshObject(prop, v):
    objects = SceneOp(bpy.context).id_objects
    if 0 <= v < len(objects):
        obj = objects[v]
        if obj.type == 'MESH' and obj.mmd_type == 'NONE':
            utils.selectAObject(obj)
    prop['active_mesh_index'] = v


def _getActiveMeshObject(prop):
    scene = SceneOp(bpy.context)
    active_obj = scene.active_object
    if active_obj and active_obj.type == 'MESH' and active_obj.mmd_type == 'NONE':
        prop['active_mesh_index'] = scene.id_objects.find(active_obj.name)
    return prop.get('active_mesh_index', -1)

# ===========================================
# Property classes
# ===========================================


class MMDDisplayItem(bpy.types.PropertyGroup):
    """ PMX 表示項目(表示枠内の1項目)
    """
    type: bpy.props.EnumProperty(
        name='Type',
        description='Select item type',
        items=[
            ('BONE', 'Bone', '', 1),
            ('MORPH', 'Morph', '', 2),
        ],
    )

    morph_type: bpy.props.EnumProperty(
        name='Morph Type',
        description='Select morph type',
        items=[
            ('material_morphs', 'Material', 'Material Morphs', 0),
            ('uv_morphs', 'UV', 'UV Morphs', 1),
            ('bone_morphs', 'Bone', 'Bone Morphs', 2),
            ('vertex_morphs', 'Vertex', 'Vertex Morphs', 3),
            ('group_morphs', 'Group', 'Group Morphs', 4),
        ],
        default='vertex_morphs',
    )


class MMDDisplayItemFrame(bpy.types.PropertyGroup):
    """ PMX 表示枠

     PMXファイル内では表示枠がリストで格納されています。
    """
    name_e: bpy.props.StringProperty(
        name='Name(Eng)',
        description='English Name',
        default='',
    )

    # 特殊枠フラグ
    # 特殊枠はファイル仕様上の固定枠(削除、リネーム不可)
    is_special: bpy.props.BoolProperty(
        name='Special',
        description='Is special',
        default=False,
    )

    # 表示項目のリスト
    data: bpy.props.CollectionProperty(
        name='Display Items',
        type=MMDDisplayItem,
    )

    # 現在アクティブな項目のインデックス
    active_item: bpy.props.IntProperty(
        name='Active Display Item',
        min=0,
        default=0,
    )


def _set_bridge_preroll(root, value):
    # Older bridge previews shared this value with local physics. Preserve
    # that legacy value before the first independent bridge edit in 3.1.
    if 'physics932_preroll_frames' not in root:
        root['physics932_preroll_frames'] = root.get('bridge_preroll', 120)
    root['bridge_preroll'] = value


class MMDRoot(bpy.types.PropertyGroup):
    bridge_model: bpy.props.StringProperty(name='原模型', subtype='FILE_PATH',
        description='后台 MMD 读取的 PMX / PMD 文件')
    bridge_motion: bpy.props.StringProperty(name='原动作', subtype='FILE_PATH',
        description='后台 MMD 读取的 VMD 文件')
    # Blender stores enum numbers in .blend files. Existing 30/60 choices use 0/1.
    bridge_rate: bpy.props.EnumProperty(
        name='物理采样率',
        items=[('AUTO', '自动（跟随动作时间轴）', '动作时间轴选 30 fps 时桥烘 30 fps，选 60 fps 时桥烘 60 fps', 2),
               ('30', '固定 30 fps', '每秒烘焙 30 次，60 fps 播放时由 Blender 插值', 0),
               ('60', '固定 60 fps', '每秒烘焙 60 次，保留半个 MMD 帧之间的物理运动', 1)],
        default='AUTO')
    bridge_input_rate: bpy.props.EnumProperty(name='原 VMD 帧率', items=[('30','30 fps','标准 MMD 动作'),('60','60 fps','按 60 fps 采样的 VMD')], default='30')
    bridge_cut_buffer: bpy.props.BoolProperty(
        name='瞬切缓冲', default=False,
        description='骨骼瞬切时，临时加 30～50 帧让角色慢慢切换姿势，减少头发和衣摆突然甩飞。烘完自动删掉缓冲帧，动作时长不变')
    bridge_tail: bpy.props.IntProperty(name='尾部补帧', default=30, min=0, max=10000,
        description='在 MMD 动作末帧后继续模拟的帧数（30 fps）')
    """ MMDモデルデータ

     モデルルート用に作成されたEmtpyオブジェクトで使用します
    """
    name: bpy.props.StringProperty(
        name='Name',
        description='The name of the MMD model',
        default='',
    )

    name_e: bpy.props.StringProperty(
        name='Name (English)',
        description='The english name of the MMD model',
        default='',
    )

    comment_text: bpy.props.StringProperty(
        name='Comment',
        description='The text datablock of the comment',
        default='',
    )

    comment_e_text: bpy.props.StringProperty(
        name='Comment (English)',
        description='The text datablock of the english comment',
        default='',
    )

    ik_loop_factor: bpy.props.IntProperty(
        name='MMD IK Loop Factor',
        description='Scaling factor of MMD IK loop',
        min=1,
        soft_max=10,
        max=100,
        default=1,
    )

    # TODO: Replace to driver for NLA
    show_meshes: bpy.props.BoolProperty(
        name='Show Meshes',
        description='Show all meshes of the MMD model',
        # get=_show_meshes_get,
        # set=_show_meshes_set,
        update=_toggleVisibilityOfMeshes,
        default=True,
    )

    show_rigid_bodies: bpy.props.BoolProperty(
        name='Show Rigid Bodies',
        description='Show all rigid bodies of the MMD model',
        update=_toggleVisibilityOfRigidBodies,
    )

    show_joints: bpy.props.BoolProperty(
        name='Show Joints',
        description='Show all joints of the MMD model',
        update=_toggleVisibilityOfJoints,
    )

    show_temporary_objects: bpy.props.BoolProperty(
        name='Show Temps',
        description='Show all temporary objects of the MMD model',
        update=_toggleVisibilityOfTemporaryObjects,
    )

    show_armature: bpy.props.BoolProperty(
        name='Show Armature',
        description='Show the armature object of the MMD model',
        get=_getVisibilityOfMMDRigArmature,
        set=_setVisibilityOfMMDRigArmature,
    )

    show_names_of_rigid_bodies: bpy.props.BoolProperty(
        name='Show Rigid Body Names',
        description='Show rigid body names',
        update=_toggleShowNamesOfRigidBodies,
    )

    show_names_of_joints: bpy.props.BoolProperty(
        name='Show Joint Names',
        description='Show joint names',
        update=_toggleShowNamesOfJoints,
    )

    use_toon_texture: bpy.props.BoolProperty(
        name='Use Toon Texture',
        description='Use toon texture',
        update=_toggleUseToonTexture,
        default=True,
    )

    use_sphere_texture: bpy.props.BoolProperty(
        name='Use Sphere Texture',
        description='Use sphere texture',
        update=_toggleUseSphereTexture,
        default=True,
    )

    use_sdef: bpy.props.BoolProperty(
        name='Use SDEF',
        description='Use SDEF',
        update=_toggleUseSDEF,
        default=True,
    )

    use_property_driver: bpy.props.BoolProperty(
        name='Use Property Driver',
        description='Setup drivers for MMD property animation (Visibility and IK toggles)',
        update=_toggleUsePropertyDriver,
        default=False,
    )

    physics932_original: bpy.props.PointerProperty(name='Original Action', type=bpy.types.Action)
    physics932_result: bpy.props.PointerProperty(name='Baked Action', type=bpy.types.Action)
    physics932_use_history: bpy.props.BoolProperty(
        name='从动作开头推演', default=True,
        description='从骨架或父级动画的首帧推进物理，只输出所选片段；关闭可从片段起始姿势快速试算',
    )
    physics932_stabilize_joints: bpy.props.BoolProperty(
        name='防止饰带关节过度拉伸', default=True,
        description='悬挂的物理链严重拉开时，收回锁定位移关节上超出的距离，保留摆动与旋转',
    )
    bridge_preroll: bpy.props.IntProperty(name='首姿预热', default=120, min=0, max=900,
        get=lambda self: self.get('bridge_preroll', 120), set=_set_bridge_preroll,
        description='以 30 fps 计。默认先用 3 秒从模型静止姿势进入动作首姿，再用 1 秒让物理稳定。填 0 关闭预热')
    # Read old per-character ID properties until a local value is explicitly set.
    physics932_preroll_frames: bpy.props.IntProperty(
        name='首姿预热', default=120, min=0, max=900,
        description='以 30 fps 计。默认先用 3 秒从模型静止姿势进入动作首姿，再用 1 秒让物理稳定。填 0 关闭预热',
        get=lambda self: self.get('physics932_preroll_frames', self.get('bridge_preroll', 120)),
        set=lambda self, value: self.__setitem__('physics932_preroll_frames', value),
    )
    physics932_use_rest_transition: bpy.props.BoolProperty(
        name='从静止姿势进入动作',
        description='在后台从模型静止姿势逐步过渡到动作首姿，让头发、裙摆和饰品跟随身体就位',
        get=lambda self: self.get('physics932_use_rest_transition',
                                  self.get('physics932_bridge_start', self.physics932_warmup_seconds == 0.0)),
        set=lambda self, value: self.__setitem__('physics932_use_rest_transition', value),
    )
    # Old bridge-preview scripts may still use this RNA identifier.
    physics932_bridge_start: bpy.props.BoolProperty(
        name='本地首姿过渡（旧名称）', options={'HIDDEN'},
        get=lambda self: self.physics932_use_rest_transition,
        set=lambda self, value: setattr(self, 'physics932_use_rest_transition', value),
    )
    physics932_warmup_seconds: bpy.props.FloatProperty(
        name='首帧预热（秒）',
        description='保持起始姿势，让物理先运行这段时间；预览和烘焙共用，不移动动作时间',
        default=0.0, min=0.0, soft_max=5.0, max=60.0, precision=2,
    )
    show_legacy_physics: bpy.props.BoolProperty(name='旧版物理', description='展开或收起 Blender 刚体物理的装配与解除按钮', default=False)

    is_built: bpy.props.BoolProperty(
        name='Is Built',
    )

    active_rigidbody_index: bpy.props.IntProperty(
        name='Active Rigidbody Index',
        min=0,
        get=_getActiveRigidbodyObject,
        set=_setActiveRigidbodyObject,
    )

    active_joint_index: bpy.props.IntProperty(
        name='Active Joint Index',
        min=0,
        get=_getActiveJointObject,
        set=_setActiveJointObject,
    )

    # *************************
    # Display Items
    # *************************
    display_item_frames: bpy.props.CollectionProperty(
        name='Display Frames',
        type=MMDDisplayItemFrame,
    )

    active_display_item_frame: bpy.props.IntProperty(
        name='Active Display Item Frame',
        min=0,
        default=0,
    )

    # *************************
    # Morph
    # *************************
    material_morphs: bpy.props.CollectionProperty(
        name='Material Morphs',
        type=MaterialMorph,
    )
    uv_morphs: bpy.props.CollectionProperty(
        name='UV Morphs',
        type=UVMorph,
    )
    bone_morphs: bpy.props.CollectionProperty(
        name='Bone Morphs',
        type=BoneMorph,
    )
    vertex_morphs: bpy.props.CollectionProperty(
        name='Vertex Morphs',
        type=VertexMorph
    )
    group_morphs: bpy.props.CollectionProperty(
        name='Group Morphs',
        type=GroupMorph,
    )
    active_morph_type: bpy.props.EnumProperty(
        name='Active Morph Type',
        description='Select current morph type',
        items=[
            ('material_morphs', 'Material', 'Material Morphs', 0),
            ('uv_morphs', 'UV', 'UV Morphs', 1),
            ('bone_morphs', 'Bone', 'Bone Morphs', 2),
            ('vertex_morphs', 'Vertex', 'Vertex Morphs', 3),
            ('group_morphs', 'Group', 'Group Morphs', 4),
        ],
        default='vertex_morphs',
    )
    active_morph: bpy.props.IntProperty(
        name='Active Morph',
        min=0,
        set=_setActiveMorph,
        get=_getActiveMorph,
    )
    morph_panel_show_settings: bpy.props.BoolProperty(
        name='Morph Panel Show Settings',
        description='Show Morph Settings',
        default=True,
    )
    active_mesh_index: bpy.props.IntProperty(
        name='Active Mesh',
        min=0,
        set=_setActiveMeshObject,
        get=_getActiveMeshObject,
    )

    # *************************
    # Translation
    # *************************
    translation: bpy.props.PointerProperty(
        name='Translation',
        type=MMDTranslation,
    )

    show_japanese_name: bpy.props.BoolProperty(
        name="Japanese name",
        description="Toggle Japanese name display",
        default=True,
    )

    show_english_name: bpy.props.BoolProperty(
        name="English name",
        description="Toggle English name display",
        default=True,
    )
