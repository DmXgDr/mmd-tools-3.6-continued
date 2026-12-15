"""Apply the property-driver switch only after a successful character import."""
from ..model import Model

PATH = 'mmd_root.show_meshes'
STATIC = '_mmd_import_static_visibility'


def keyed_visibility(ad, path):
    if not ad:
        return False
    if ad.action and ad.action.fcurves.find(path):
        return True
    return any(strip.action and strip.action.fcurves.find(path)
               for track in ad.nla_tracks for strip in track.strips)


def retire_visibility(root, retired):
    # Never edit an Action shared by a second character or an NLA strip.
    ad = root.animation_data
    action = ad.action if ad else None
    if action and action.fcurves.find(PATH):
        if len(action.fcurves) == 1:
            ad.action = None
        else:
            current = action.copy()
            current.use_fake_user = False
            current.fcurves.remove(current.fcurves.find(PATH))
            ad.action = current
        retired.add(action)


def apply_policy(root, policy):
    animated, static_show, has_display = policy
    meshes = list(Model(root).meshes())
    settings = root.mmd_root
    previous = settings.use_property_driver
    channels = ('hide_viewport', 'hide_render')
    owned = set()
    for mesh in meshes:
        ad = mesh.animation_data
        mask = mesh.get(STATIC, 0)
        for bit, path in enumerate(channels):
            fc = ad.drivers.find(path) if ad else None
            if fc and fc.driver.type == 'SCRIPTED' and len(fc.driver.variables) == 1:
                v = fc.driver.variables[0]
                if v.name in ('show0', 'show1') and v.type == 'SINGLE_PROP' and v.targets[0].id == root and v.targets[0].data_path == PATH and fc.driver.expression == 'not ' + v.name:
                    owned.add((mesh, path))
            if mask & (1 << bit) and not fc:
                setattr(mesh, path, False)
        if mask:
            del mesh[STATIC]
    if previous != animated:
        settings.use_property_driver = animated
    if animated:
        return
    settings['show_meshes'] = static_show
    for mesh in meshes:
        ad = mesh.animation_data
        mask = 0
        for bit, path in enumerate(channels):
            if ad and (ad.drivers.find(path) or keyed_visibility(ad, path)):
                continue
            if (mesh, path) in owned:
                setattr(mesh, path, False)
            if not static_show and not getattr(mesh, path):
                setattr(mesh, path, True)
                mask |= 1 << bit
        if mask:
            mesh[STATIC] = mask
