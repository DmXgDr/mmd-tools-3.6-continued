"""Protect a smooth child orientation when just one local rotation looks like a cut."""
import math
from collections import defaultdict

from .motion_cuts import _angle, _unit_quaternion


_MIN_LOCAL_TURN = math.radians(24)
_MAX_REMAINING_FRACTION = 0.25


def _compose(parent, child):
    x, y, z, w = parent
    a, b, c, d = child
    return (w*a + x*d + y*c - z*b, w*b - x*c + y*d + z*a,
            w*c + x*b - y*a + z*d, w*d - x*a - y*b - z*c)


def compensated_turns(tracks, pose_bones, cuts_by_name, *, frame_step=1):
    """Return per-bone rotation cuts to skip, in the caller's source frame units.

    Raw VMD rotations are expressed in common MMD rest axes. The product of a
    parent's and child's rotations therefore includes their local compensation
    regardless of the target armature's edit-bone rolls. Untracked intermediate
    bones have no keyed VMD rotation. Mirroring both tracks preserves angles.
    """
    if not cuts_by_name or not any(cuts_by_name.values()):
        return {}
    names = {}
    mapped = {}
    for name, frames in tracks.items():
        if frames:
            bone = pose_bones.get(name)
            if bone is not None:
                names[bone.name] = name
                mapped[name] = bone

    pairs = []
    needed = defaultdict(set)
    for name, bone in mapped.items():
        parent = bone.parent
        while parent is not None and parent.name not in names:
            parent = parent.parent
        if parent is None:
            continue
        parent_name = names[parent.name]
        # If both tracks are repaired at the same moment their rotations stay
        # paired. A one-sided change is the case that could twist the child.
        events = cuts_by_name.get(parent_name, set()) ^ cuts_by_name.get(name, set())
        if events:
            pairs.append((parent_name, name, events))
            ticks = events | {t - frame_step for t in events}
            needed[parent_name].update(ticks)
            needed[name].update(ticks)

    rotations = {}
    for name, ticks in needed.items():
        samples = {}
        for key in tracks[name]:
            if key.frame_number in ticks:
                # Duplicate keys are ambiguous even when their values agree.
                samples[key.frame_number] = (None if key.frame_number in samples
                                             else _unit_quaternion(key.rotation))
        rotations[name] = samples

    skip = defaultdict(set)
    for parent_name, name, events in pairs:
        p, c = rotations[parent_name], rotations[name]
        for end in events:
            start = end - frame_step
            p0, p1, c0, c1 = p.get(start), p.get(end), c.get(start), c.get(end)
            if None in (p0, p1, c0, c1):
                continue
            local = min(_angle(p0, p1), _angle(c0, c1))
            if local < _MIN_LOCAL_TURN:
                continue
            combined = _angle(_compose(p0, c0), _compose(p1, c1))
            if combined <= local * _MAX_REMAINING_FRACTION:
                # The importer can merge candidates from the authored and
                # baked motions. Protect both ends of this relationship even
                # if the other file happened to flag the opposite bone.
                skip[parent_name].add(end)
                skip[name].add(end)
    return dict(skip)
