# -*- coding: utf-8 -*-

import math
import bpy

def _scene_animation_owners(scene):
    """Only IDs reachable from this scene; orphan Actions never enter the scan."""
    seen, collections = set(), set()
    pending = [scene, scene.world] + list(scene.objects)
    while pending:
        owner = pending.pop()
        if owner is None or owner in seen:
            continue
        seen.add(owner)
        yield owner
        for name in ('data', 'shape_keys', 'node_tree'):
            related = getattr(owner, name, None)
            if isinstance(related, bpy.types.ID):
                pending.append(related)
        if isinstance(owner, bpy.types.NodeTree):
            pending.extend(node.node_tree for node in owner.nodes if node.type == 'GROUP' and node.node_tree)
        if isinstance(owner, bpy.types.Object):
            pending.extend(slot.material for slot in owner.material_slots if slot.material)
            collection = owner.instance_collection
            if owner.instance_type == 'COLLECTION' and collection and collection not in collections:
                collections.add(collection)
                pending.extend(collection.all_objects)


def _animation_ends(owner):
    animation = getattr(owner, 'animation_data', None)
    if not animation:
        return
    tracks = list(animation.nla_tracks) if animation.use_nla else []
    solo = any(t.is_solo for t in tracks)
    if animation.action and not solo:
        for curve in animation.action.fcurves:
            if curve.mute or (curve.group and curve.group.mute):
                continue
            if curve.keyframe_points or curve.sampled_points:
                yield curve.range()[1]
    for track in tracks:
        if track.mute or (solo and not track.is_solo):
            continue
        for strip in track.strips:
            if not strip.mute:
                # Includes offsets, repeat, scale, animated time and meta bounds.
                yield strip.frame_end


def _playback_objects(view_layer):
    """Collect render-enabled paths. A second visible link still counts.

    Do not test visible_get() on a character: a VMD display key can hide it
    at the current frame without changing the duration of the performance.
    """
    objects = set()
    def visit(layer):
        if layer.exclude or layer.collection.hide_render:
            return
        objects.update(layer.collection.objects)
        for child in layer.children:
            visit(child)
    visit(view_layer.layer_collection)
    # An instanced collection may itself be excluded from the view layer.
    seen = set()
    def instance(collection):
        if collection is None or collection in seen or collection.hide_render:
            return
        seen.add(collection)
        for obj in collection.objects:
            objects.add(obj)
            if obj.instance_type == 'COLLECTION' and not obj.hide_render:
                instance(obj.instance_collection)
        for child in collection.children:
            instance(child)
    for obj in tuple(objects):
        if obj.instance_type == 'COLLECTION' and not obj.hide_render:
            instance(obj.instance_collection)
    return objects


def _playback_owners(scene, view_layer, imported):
    """Pick the performers and shot, not every keyed ID in a stage file."""
    from .core.model import Model

    objects = _playback_objects(view_layer)
    cameras = {marker.camera for marker in scene.timeline_markers if marker.camera}
    if scene.camera:
        cameras.add(scene.camera)
    # Include a camera/light that was explicitly targeted, even if it isn't
    # currently the active shot. Only use final bindings after a batch import.
    objects.update(imported)
    roots = {obj for obj in objects if obj.mmd_type == 'ROOT'}
    shot = any(cam.parent and cam.parent.mmd_type == 'CAMERA' for cam in cameras)
    if not (imported or roots or shot or any(o.mmd_type == 'LIGHT' for o in objects)):
        # Preserve the general range tool for projects without MMD animation.
        return _scene_animation_owners(scene)

    owners = set()
    def add(obj):
        owners.add(obj)
        if obj.data:
            owners.add(obj.data)
            keys = getattr(obj.data, 'shape_keys', None)
            if keys:
                owners.add(keys)

    for cam in cameras:
        add(cam)
        if cam.parent and cam.parent.mmd_type == 'CAMERA':
            add(cam.parent)
    for obj in objects:
        if obj in imported:
            add(obj)
            if obj.parent and obj.parent.mmd_type in {'CAMERA', 'LIGHT'}:
                add(obj.parent)
        if obj.mmd_type in {'ROOT', 'LIGHT'}:
            add(obj)
        elif obj.type in {'LIGHT', 'LAMP'} and obj.parent and obj.parent.mmd_type == 'LIGHT':
            add(obj)
        elif obj.type in {'MESH', 'ARMATURE'}:
            root = Model.findRoot(obj)
            if root in roots:
                add(obj)
            elif root is None and not obj.hide_render and (not shot or obj.type == 'ARMATURE'):
                # Standalone model/prop editing also uses regular Blender
                # objects. A staged MMD shot is timed by actors and cameras.
                add(obj)
    return owners


def setupFrameRanges(end_only=True, skip_unused=True, *, imported=()):
    """Both entry points use the same playback clock and retain start frames."""
    scene = bpy.context.scene
    owners = _playback_owners(scene, bpy.context.view_layer, imported)
    end = max((frame for owner in owners for frame in _animation_ends(owner)), default=scene.frame_start)
    set_scene_end(scene, end)


def set_scene_end(scene, end):
    scene.frame_end = max(scene.frame_start, math.ceil(end))
    if scene.rigidbody_world:
        cache = scene.rigidbody_world.point_cache
        cache.frame_end = max(cache.frame_start, scene.frame_end)

def setupLighting():
    bpy.context.scene.world.light_settings.use_ambient_occlusion = True
    bpy.context.scene.world.light_settings.use_environment_light = True
    bpy.context.scene.world.light_settings.use_indirect_light = True

def is_60_fps(scene):
    return math.isclose(scene.render.fps / scene.render.fps_base, 60.0, rel_tol=1e-6)


def setupFps(preserve_60=True, *, convert_to_60fps=False):
    scene = bpy.context.scene
    if not convert_to_60fps and preserve_60 and is_60_fps(scene):
        return
    scene.render.fps = 60 if convert_to_60fps else 30
    scene.render.fps_base = 1
