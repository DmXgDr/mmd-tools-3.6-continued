"""Temporary 30 Hz simulation time for bone cuts. No Blender dependency."""
from bisect import bisect_right, bisect_left
from collections import namedtuple
import math
import struct

from . import bridge_timing as timing
from .motion_cuts import detect_bone_cuts, _angle, _unit_quaternion


# Tick is the first *new* pose on the native MMD clock. An odd 60 Hz cut
# needs the half-step before that tick on the new side of the transition.
Buffer = namedtuple('Buffer', 'tick frames early')
_Key = namedtuple('_Key', 'frame_number location rotation')
_U32 = struct.Struct('<I')
_HEADER = {111: struct.Struct('<15sI92x'), 23: struct.Struct('<15sI4x')}
_EASE = (42, 0, 85, 127)


def _tracks(block, stride):
    groups = {}
    for index, (name, frame) in enumerate(_HEADER[stride].iter_unpack(block)):
        groups.setdefault(name.partition(b'\0')[0], []).append((frame, index * stride))
    for name, items in groups.items():
        items.sort()
        yield name, items


def plan(source, source_rate, model=None, half_steps=None):
    """Use the import detector on authored keys, before downsampling or preroll."""
    if source_rate not in (30, 60):
        raise ValueError('不支持的 VMD 帧率')
    allowed = None
    if model and model.get('bones'):
        dynamic = {r.bone for r in model['rigids'] if r.mode in (1, 2)}
        allowed = {b.name for i, b in enumerate(model['bones']) if i not in dynamic}
    blocks, _ = timing.split_character(memoryview(source))
    block = blocks[0]
    events = {}
    for name, items in _tracks(block, 111):
        if allowed is not None and name.decode('shift_jis', 'replace') not in allowed:
            continue
        if half_steps is not None:
            # Only authored, non-physical tracks have a known in-between
            # policy. Never synthesize a blend on simulated hair or cloth.
            half_steps[name] = {}
        if len(items) < 4 or not any(b[0] == a[0]+1 for a, b in zip(items, items[1:])):
            continue
        keys = []
        for tick, offset in items:
            values = struct.unpack_from('<7f', block, offset + 19)
            keys.append(_Key(tick, values[:3], values[3:]))
        cuts = detect_bone_cuts(keys)
        if not cuts:
            continue
        for a, b in zip(keys, keys[1:]):
            if b.frame_number not in cuts:
                continue
            tick = (b.frame_number + 1) // 2 if source_rate == 60 else b.frame_number
            early = source_rate == 60 and bool(b.frame_number % 2)
            if half_steps is not None:
                half_steps[name][tick] = early
            distance = math.dist(a.location, b.location)
            turn = _angle(_unit_quaternion(a.rotation), _unit_quaternion(b.rotation))
            # A large displacement (10 MMD units) or a half-turn gets the
            # full 50 ticks. Simultaneous channels share the longest window.
            strength = min(1.0, max(distance / 10, turn / math.pi))
            frames = 30 + round(20 * strength)
            prior = events.get(tick)
            if prior:
                frames, early = max(prior.frames, frames), prior.early or early
            events[tick] = Buffer(tick, frames, early)
    return [events[t] for t in sorted(events)]


def _subcurve(record, start, stop):
    """Reparameterize the original incoming Bezier on a sparse subinterval."""
    axes = []
    for axis in range(4):
        x1, y1, x2, y2 = timing._channel(record[47:], axis)
        if x1 == y1 and x2 == y2:
            axes.append(timing._LINEAR)
            continue
        a = timing._bezier_parameter(x1, x2, start) if start else 0.
        b = timing._bezier_parameter(x1, x2, stop) if stop < 1. else 1.

        def split(c1, c2):
            def tangent(u):
                v = 1 - u
                return v*v*c1 + 2*v*u*(c2-c1) + u*u*(1-c2)
            span = timing._cubic(b, c1, c2) - timing._cubic(a, c1, c2)
            if abs(span) < 1e-12:
                return 20, 107
            factor = (b-a) / span
            return tuple(max(0, min(127, round(v*127))) for v in
                         (factor*tangent(a), 1 - factor*tangent(b)))

        u, v = split(x1, x2)
        s, t = split(y1, y2)
        axes.append((u, s, v, t))
    return timing._pack_curve(axes, timing._linear_interpolation(record)[2:4])


def _at(left, right, fraction, frame):
    if fraction == 1:
        return timing._key_at(right, 15, frame)
    if len(left) == 111:
        return timing._interpolate_bone(left, right, fraction, frame)
    a, = struct.unpack_from('<f', left, 19)
    b, = struct.unpack_from('<f', right, 19)
    return struct.pack('<15sIf', left[:15], frame, a+(b-a)*fraction)


def _expanded(block, stride, cuts, ticks, shifts):
    """Split only segments crossed by a cut; never stretch neighbouring motion."""
    result = bytearray()
    for name, items in _tracks(block, stride):
        previous = None
        for tick, offset in items:
            key = bytes(block[offset:offset+stride])
            if previous is None and tick >= ticks[0]:
                # Before a channel's first authored key MMD starts at rest.
                previous = (struct.pack('<15sI7f64s', name, 0, 0, 0, 0, 0, 0, 0, 1, timing._LINEAR_ON)
                            if stride == 111 else struct.pack('<15sIf', name, 0, 0.))
                last = 0
                result.extend(previous)
            end = bisect_right(ticks, tick)
            start = bisect_right(ticks, last) if previous is not None else end
            finish = tick + shifts[end]
            if start == end or (previous[19:47] == key[19:47] and previous[49:51] == key[49:51]):
                result.extend(timing._key_at(key, 15, finish))
            else:
                # Anchor BOTH sides for all moving channels, including bones
                # with no key at the instant of another bone's hard cut.
                lo = last
                for i in range(start, end):
                    t, n, _ = cuts[i]
                    left_tick = t-1 + shifts[i]
                    a, b = (t-1-last)/(tick-last), (t-last)/(tick-last)
                    left = previous if t-1 == last else _at(previous, key, a, left_tick)
                    right = _at(previous, key, b, t + shifts[i+1])
                    if lo < t-1:
                        if stride == 111:
                            left = left[:47] + _subcurve(key, (lo-last)/(tick-last), a)
                        result.extend(left)
                    # The first tick holds the outgoing pose. Move with zero
                    # endpoint speed, then let the rigid bodies settle at B.
                    hold = timing._key_at(left, 15, left_tick+1)
                    arrival = timing._key_at(right, 15, t+shifts[i+1]-n//5)
                    if stride == 111:
                        hold = hold[:47] + timing._linear_interpolation(left)
                        arrival = arrival[:47] + timing._pack_curve(
                            [_EASE]*4, timing._linear_interpolation(right)[2:4])
                    result.extend(hold)
                    result.extend(arrival)
                    result.extend(right)
                    lo = t
                if lo < tick:
                    final = timing._key_at(key, 15, finish)
                    if stride == 111:
                        final = final[:47] + _subcurve(key, (lo-last)/(tick-last), 1.)
                    result.extend(final)
            previous, last = key, tick
    return result


def insert(native, cuts):
    """Insert time on the private simulation VMD only. Source keys stay intact."""
    if not cuts:
        return native
    blocks, props = timing.split_character(memoryview(native))
    ticks, shifts = [], [0]
    for cut in cuts:
        if cut.tick <= (ticks[-1] if ticks else 0) or not 30 <= cut.frames <= 50:
            raise ValueError('瞬切缓冲时间无效')
        ticks.append(cut.tick)
        shifts.append(shifts[-1]+cut.frames)
    result = bytearray(native[:50])
    for block, stride in zip(blocks[:2], (111, 23)):
        data = _expanded(block, stride, cuts, ticks, shifts)
        result.extend(_U32.pack(len(data)//stride))
        result.extend(data)
    result.extend(bytes(12))
    result.extend(_U32.pack(len(props)))
    for prop in props:
        tick = timing._property_frame(prop)
        index = bisect_right(ticks, tick)
        shifted = tick + shifts[index]
        if index and ticks[index-1] == tick:
            shifted -= cuts[index-1].frames // 5  # switch IK at arrival, before settling
        result.extend(_U32.pack(shifted))
        result.extend(prop[4:])
    return bytes(result)


def remove(blocks, props, cuts, output_rate, half_steps=None):
    """Remove the simulator-only windows AFTER warmup trim, before publication."""
    if not cuts:
        return blocks, props
    factor = output_rate // 30
    starts, stops, shifts = [], [], [0]
    for tick, frames, early in cuts:
        begin = tick*factor + shifts[-1] - int(early and factor == 2)
        starts.append(begin)
        stops.append(begin + frames*factor)
        shifts.append(shifts[-1]+frames*factor)

    def original(tick):
        index = bisect_right(starts, tick)
        if index and tick < stops[index-1]:
            return None
        return tick - shifts[index]

    bones = bytearray()
    block = blocks[0]
    for name, items in _tracks(block, 111):
        # The bridge usually writes dense samples. A held pose can end with
        # its last key inside the gap, so pin missing edges before discarding it.
        remaining = {}
        for t, offset in items:
            out = original(t)
            if out is not None:
                remaining[out] = offset
        anchors = {}

        def key_at(tick):
            if tick in anchors:
                return anchors[tick]
            offset = remaining[tick]
            return bytes(block[offset:offset+111])

        for i in range(bisect_right(stops, items[0][0]), bisect_right(starts, items[-1][0])):
            # Don't densify idle tracks that didn't move in this window.
            first = bisect_left(items, (starts[i], -1))
            if first == len(items) or items[first][0] >= stops[i]:
                continue
            left = (cuts[i].tick-1)*factor + shifts[i]
            right = cuts[i].tick*factor + shifts[i+1]
            for edge in {starts[i]-1, stops[i], left, right}:
                out = original(edge)
                if out in remaining or out in anchors or out is None:
                    continue
                at = bisect_left(items, (edge, -1))
                if not at:
                    continue
                t, offset = items[at-1]
                key = bytes(block[offset:offset+111])
                if at < len(items):
                    end, next_offset = items[at]
                    next_key = bytes(block[next_offset:next_offset+111])
                    anchors[out] = _at(key, next_key, (edge-t)/(end-t), out)
                else:
                    anchors[out] = timing._key_at(key, 15, out)
            if factor == 2 and half_steps is not None and name in half_steps:
                # A 60 Hz bake has one real half sample between the two 30 Hz
                # poses. Preserve an odd cut on its own side, not the side of
                # some other bone cutting in the same native interval. Smooth
                # channels may keep moving across a different bone's cut.
                post = cuts[i].tick * 2
                if ((post - 2 not in remaining and post - 2 not in anchors) or
                        (post not in remaining and post not in anchors)):
                    continue
                a, b = key_at(post-2), key_at(post)
                early = half_steps[name].get(cuts[i].tick)
                if early is None:
                    anchors[post-1] = timing._interpolate_bone(a, b, .5, post-1)
                else:
                    anchors[post-1] = timing._key_at(b if early else a, 15, post-1)
        for tick in sorted(remaining.keys() | anchors.keys()):
            if tick in anchors:
                bones.extend(anchors[tick])
            else:
                offset = remaining[tick]
                bones.extend(block[offset:offset+15])
                bones.extend(_U32.pack(tick))
                bones.extend(block[offset+19:offset+111])

    # IK switches are deltas. Keep the final state of any changes during a
    # discarded interval at the first delivered post-cut tick. Facial and
    # display keys are separately restored from the untouched authored VMD.
    events = {}
    for record in sorted(props, key=timing._property_frame):
        t = timing._property_frame(record)
        tick = original(t)
        if tick is None:
            tick = original(stops[bisect_right(starts, t)-1])
        events.setdefault(tick, []).append(bytes(record))
    restored = [timing._merged_property(tick, records) for tick, records in events.items()]
    return [memoryview(bones), *blocks[1:]], restored
