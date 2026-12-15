# -*- coding: utf-8 -*-

import math

import bpy


class MMDCameraSensor(bpy.types.PropertyGroup):
    # Per child, not scene.camera: camera markers can change the active camera.
    camera: bpy.props.PointerProperty(type=bpy.types.Object, options={'HIDDEN'})

    def _height(self):
        data = getattr(self.camera, 'data', None)
        return data.sensor_height if isinstance(data, bpy.types.Camera) else 24.0

    height: bpy.props.FloatProperty(get=_height, options={'HIDDEN', 'SKIP_SAVE'})


class MMDCamera(bpy.types.PropertyGroup):
    sensors: bpy.props.CollectionProperty(type=MMDCameraSensor, options={'HIDDEN'})

    angle: bpy.props.FloatProperty(
        name='Angle',
        description='Camera lens field of view',
        subtype='ANGLE',
        min=math.radians(1),
        max=math.radians(180),
        soft_max=math.radians(125),
        step=100.0,
    )

    is_perspective: bpy.props.BoolProperty(
        name='Perspective',
        description='Is perspective',
        default=True,
    )
