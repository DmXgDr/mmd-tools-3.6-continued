"""Identify physics on the playing armature, not the last job of a character."""
from pathlib import Path

BRIDGE = "mmd_bridge_bake"
STATION = "mmd932_bake"
PREVIEW = "mmd932_timeline_preview"


def clear_source(action):
    # A replacement VMD can inherit a copy of object-level curves. Its pose
    # channels, including any physics, have been removed from that private copy.
    for key in (BRIDGE, STATION, PREVIEW, "mmd932_preview_source",
                "mmd932_preview_pose", "mmd932_preview_created_animdata"):
        if key in action:
            del action[key]


def has_station(action):
    return bool(action and (action.get(STATION) or action.get(PREVIEW)))


def nla_uses(ad, predicate):
    if not ad or not ad.use_nla:
        return False

    def contains(strips):
        return any((contains(s.strips) if s.type == "META" else s.action and predicate(s.action))
                   for s in strips if not s.mute)

    return any(not t.mute and contains(t.strips) for t in ad.nla_tracks)


def has_bridge(root, action):
    if not action:
        return False
    if action.get(BRIDGE):
        return True
    # Older versions named the returned Action after the published VMD.
    # Loading an ordinary motion clears _bridge_baked_end but deliberately
    # retains the file for the "load last result" button.
    last = root.get("_bridge_last_file")
    if not last or "_bridge_baked_end" not in root:
        return False
    name = Path(last).stem + "_bone"
    base, _, suffix = action.name.rpartition(".")
    return action.name == name or (base == name and suffix.isdigit())


def station_blocker(root, arm):
    ad = arm and arm.animation_data
    if not ad:
        return ""
    if nla_uses(ad, lambda action: has_bridge(root, action)):
        return "请先静音 NLA 中的内置桥烘焙片段"
    source = ad.action
    if source and source == root.mmd_root.physics932_result:
        source = root.mmd_root.physics932_original
    if has_bridge(root, source) or has_bridge(root, ad.action):
        return "已用内置桥，请先普通导入原动作"
    return ""


def bridge_blocker(arm, *, replace=False):
    ad = arm and arm.animation_data
    if nla_uses(ad, has_station):
        return "请先静音 NLA 中的 MMD-Station 烘焙片段"
    if ad and not replace and has_station(ad.action):
        return "请先在 MMD-Station 中恢复原动作"
    return ""
