"""Binary character-track timing shared by Blender and the standalone worker."""
import struct
import hashlib
import math
import sys
from array import array
from bisect import bisect_left
from functools import lru_cache
from itertools import groupby
from pathlib import Path


def motion_hash(data=b'', expected=''):
    # Blender's bundled Python can be slow at SHA-256 on large baked VMDs.
    # Read existing 64-character SHA-256 cache filenames as before.
    if len(expected) == 64:
        return hashlib.sha256(data)
    return hashlib.blake2b(data, digest_size=16)


def output_sample_rate(setting, convert_to_60fps):
    """Resolve the user's physical sampling choice on the import target's clock."""
    if setting == 'AUTO':
        return 60 if convert_to_60fps else 30
    return int(setting)


def split_character(data):
    if data[:25] != b'Vocaloid Motion Data 0002' or len(data) < 54:
        raise ValueError('无效的 VMD 文件')
    offset = 50
    blocks = []
    for stride in (111, 23, 61, 28, 9):
        if offset == len(data):
            blocks.append(b'')
            continue
        count, = struct.unpack_from('<I', data, offset)
        start = offset + 4
        offset = start + count * stride
        if offset > len(data):
            raise ValueError('VMD 动画段不完整')
        blocks.append(data[start:offset])
    properties = []
    if offset < len(data):
        count, = struct.unpack_from('<I', data, offset)
        offset += 4
        for _ in range(count):
            start = offset
            switches, = struct.unpack_from('<I', data, offset + 5)
            offset += 9 + switches * 21
            if offset > len(data):
                raise ValueError('VMD 的 IK 段不完整')
            properties.append(data[start:offset])
    return blocks, properties


def _section_names(path, size):
    # Seek past record payloads. The file browser can redraw on every mouse move.
    with open(path, 'rb') as stream:
        if stream.read(25) != b'Vocaloid Motion Data 0002' or size < 54:
            raise ValueError('VMD 文件头无效或不完整')
        stream.seek(50)
        names = set()
        for name, stride in zip(('bone', 'morph', 'camera', 'lamp', 'shadow'), (111, 23, 61, 28, 9)):
            header = stream.read(4)
            if header and len(header) != 4:
                raise ValueError('VMD 轨道计数不完整（%s）' % name)
            count = struct.unpack('<I', header)[0] if header else 0
            if stream.seek(count * stride, 1) > size:
                raise ValueError('VMD 轨道数据不完整（%s）' % name)
            if count:
                names.add(name)
        header = stream.read(4)
        if header and len(header) != 4:
            raise ValueError('VMD 显示与 IK 轨道计数不完整')
        count = struct.unpack('<I', header)[0] if header else 0
        if count:
            neutral_visibility = False
            for _ in range(count):
                entry = stream.read(9)
                if len(entry) != 9:
                    raise ValueError('VMD 显示与 IK 关键帧不完整')
                frame, visible, switches = struct.unpack('<IBI', entry)
                if stream.seek(switches * 21, 1) > size:
                    raise ValueError('VMD 的 IK 开关数据不完整')
                # Some writers append a neutral visibility key to expression or camera clips.
                neutral_visibility = (count == 1 and names.intersection({'morph', 'camera', 'lamp'}) and 'bone' not in names
                                and (frame, visible, switches) == (0, 1, 0))
            if not neutral_visibility:
                names.add('property')
        return frozenset(names)


@lru_cache(maxsize=48)
def _inspect_sections(path, size, stamp):
    try:
        return _section_names(path, size), None
    except (ValueError, struct.error) as error:
        return frozenset(), str(error)


def file_sections(filename, *, strict=False):
    try:
        path = Path(filename)
        info = path.stat()
        if path.suffix.lower() == '.vmd':
            names, error = _inspect_sections(str(path), info.st_size, info.st_mtime_ns)
            if error and strict:
                raise ValueError(error)
            return names
    except (OSError, ValueError, struct.error) as error:
        if strict:
            raise ValueError('%s：%s' % (Path(filename).name, error)) from error
    return frozenset()


def character_file(filename):
    sections = file_sections(filename)
    return bool(sections) and not sections.intersection(('camera', 'lamp', 'shadow'))


def bake_motion_file(filename):
    return 'bone' in file_sections(filename)


def retime(records, frame_offset, source_rate, target_rate, last=None):
    """Prefer the exact sample when two source times land on one output tick."""
    selected = {}
    for record in records:
        frame, = struct.unpack_from('<I', record, frame_offset)
        target = (2 * frame * target_rate + source_rate) // (2 * source_rate)
        if last is not None and target > last:
            continue
        key = record[:frame_offset], target
        distance = abs(target * source_rate - frame * target_rate)
        if key not in selected or distance <= selected[key][0]:
            changed = record[:frame_offset] + struct.pack('<I', target) + record[frame_offset+4:]
            selected[key] = distance, changed
    return b''.join(item[1] for item in selected.values())


def records(block, stride):
    return (block[i:i+stride] for i in range(0, len(block), stride))


def counted(block, stride):
    return struct.pack('<I', len(block)//stride) + block


def morph_times(block, source_rate, target_rate):
    if source_rate <= target_rate:
        return retime(records(block,23),15,source_rate,target_rate)
    tracks = {}
    for name, frame, weight in struct.iter_unpack('<15sIf',block):
        tracks.setdefault(name,{})[frame] = weight
    result = bytearray()
    for name, keys in tracks.items():
        if 0 not in keys:
            keys[0] = 0.
        frames = sorted(keys)
        # A piecewise linear track sampled on the coarser grid only needs
        # the two grid neighbours of each original bend.
        for tick in sorted({i for t in frames for i in (t//2,(t+1)//2)}):
            t = tick*2
            if t in keys:
                w = keys[t]
            elif t >= frames[-1]:
                w = keys[frames[-1]]
            else:
                i = bisect_left(frames,t)
                a,b = frames[i-1:i+1]
                w = keys[a]+(keys[b]-keys[a])*(t-a)/(b-a)
            result.extend(struct.pack('<15sIf',name,tick,w))
    return result


def _cubic(s, a, b):
    return 3*(1-s)**2*s*a + 3*(1-s)*s*s*b + s**3


def _bezier_parameter(x1, x2, t):
    lo,hi = 0.,1.
    for _ in range(32):
        mid = (lo+hi)*.5
        if _cubic(mid,x1,x2)<t:
            lo = mid
        else:
            hi = mid
    return (lo+hi)*.5


def _channel(curve, axis):
    # Each channel starts its own 16-byte row. The redundant values in
    # row zero can instead contain MMD's per-bone physics switch.
    start = 16 * axis
    return tuple(v/127. for v in curve[start:start+16:4])


def bezier_weight(curve, axis, t):
    x1, y1, x2, y2 = _channel(curve, axis)
    if x1 == y1 and x2 == y2:
        return t
    return _cubic(_bezier_parameter(x1, x2, t), y1, y2)


def _pack_curve(axes, physics_bytes):
    xy = bytes(axis[coord] for coord in range(4) for axis in axes)
    curve = bytearray(b''.join(xy[axis:] + bytes(axis) for axis in range(4)))
    curve[2:4] = physics_bytes
    return bytes(curve)


_PHYSICS_OFF = b'\x63\x0f'
_LINEAR = (20, 20, 107, 107)
_LINEAR_ON = _pack_curve([_LINEAR]*4, bytes(2))
_LINEAR_OFF = _pack_curve([_LINEAR]*4, _PHYSICS_OFF)


def _linear_interpolation(record):
    return _LINEAR_OFF if record[49:51] == _PHYSICS_OFF else _LINEAR_ON


def _has_eased_motion(previous, following):
    start = struct.unpack_from('<7f', previous, 19)
    end = struct.unpack_from('<7f', following, 19)
    changed = [start[i] != end[i] for i in range(3)]
    qa, qb = start[3:], end[3:]
    changed.append(qa != qb and qa != tuple(-v for v in qb))
    for axis, moving in enumerate(changed):
        row = 47 + 16 * axis
        if moving and (following[row] != following[row+4] or following[row+8] != following[row+12]):
            return True
    return False


def _right_controls(a, b, s):
    # de Casteljau's two right-hand controls, normalized from the split to
    # the endpoint. Work in distances from the endpoint to avoid cancellation.
    v = 1-s
    span = v*v + 3*v*s*(1-a) + 3*s*s*(1-b)
    first = 1-(v*(1-a) + 2*s*(1-b))/span
    second = 1-(1-b)/span
    return tuple(max(0, min(127, round(value*127))) for value in (first, second))


def _right_interpolation(following, position):
    axes = []
    for axis in range(4):
        x1, y1, x2, y2 = _channel(following[47:], axis)
        if x1 == y1 and x2 == y2:
            axes.append(_LINEAR)
        else:
            s = _bezier_parameter(x1, x2, position)
            x1, x2 = _right_controls(x1, x2, s)
            y1, y2 = _right_controls(y1, y2, s)
            axes.append((x1, y1, x2, y2))
    return _pack_curve(axes, _PHYSICS_OFF if following[49:51] == _PHYSICS_OFF else bytes(2))


def _interpolate_bone(previous, following, position, tick):
    va = struct.unpack_from('<7f',previous,19)
    vb = struct.unpack_from('<7f',following,19)
    weights = [bezier_weight(following[47:],axis,position) for axis in range(4)]
    xyz = [va[j]+(vb[j]-va[j])*weights[j] for j in range(3)]
    qa,qb = va[3:],vb[3:]
    dot = sum(x*y for x,y in zip(qa,qb))
    if dot < 0:
        qb,dot = tuple(-v for v in qb),-dot
    w = weights[3]
    if dot > .9995:
        u,v = 1-w,w
    else:
        ang = math.acos(max(-1.,min(1.,dot)))
        u,v = math.sin((1-w)*ang)/math.sin(ang),math.sin(w*ang)/math.sin(ang)
    q = [u*x+v*y for x,y in zip(qa,qb)]
    norm = math.sqrt(sum(x*x for x in q)) or 1.
    return struct.pack('<15sI7f64s',previous[:15],tick,*xyz,*(x/norm for x in q),_linear_interpolation(previous))


def half_rate_bones(block):
    tracks = {}
    for rec in records(block,111):
        frame, = struct.unpack_from('<I',rec,15)
        tracks.setdefault(rec[:15],{})[frame] = rec
    result = bytearray()
    for name, keys in tracks.items():
        if all(t%2==0 for t in keys):
            for frame, rec in keys.items():
                result.extend(_key_at(rec, 15, frame // 2))
            continue
        last = max(keys)
        if len(keys) == last + 1:
            # A Blender edit snapshot contains every source tick. Each 30 Hz
            # sample already exists; the last odd key holds to the next tick.
            result.extend(keys[0])
            for tick in range(1, (last + 1) // 2 + 1):
                rec = keys[min(tick * 2, last)]
                result.extend(name + struct.pack('<I', tick) + rec[19:47] + _linear_interpolation(rec))
            continue
        if 0 not in keys:
            keys[0] = struct.pack('<15sI7f64s',name,0,0,0,0,0,0,0,1,_LINEAR_ON)
        times = sorted(keys)
        # Only segments touching odd source keys require resampling. Integer-
        # aligned segments retain their original Bezier timing.
        samples = {n//2 for n in times if not n%2}
        for a,b in zip(times,times[1:]):
            if (a|b)&1:
                samples.update(range((a+1)//2,(b+1)//2+1))
        for tick in sorted(samples):
            t = tick*2
            i = bisect_left(times,t)
            if t in keys or i==len(times):
                rec = keys.get(t,keys[times[-1]])
                # Adjacent resampled points already include the curve shape.
                control = _linear_interpolation(rec) if i and times[i-1]%2 else rec[47:]
                result.extend(name+struct.pack('<I',tick)+rec[19:47]+control)
                continue
            a,b = times[i-1:i+1]
            result.extend(_interpolate_bone(keys[a], keys[b], (t-a)/(b-a), tick))
    return result


def _property_frame(record):
    return struct.unpack_from('<I', record)[0]


def _merged_property(tick, events):
    # VMD property records update only the named IK switches. Later events
    # replace visibility and any switch they explicitly mention.
    switches = {}
    for event in events:
        visibility = event[4]
        for switch in records(event[9:], 21):
            switches[switch[:20].split(b'\0', 1)[0]] = switch
    return struct.pack('<IBI', tick, visibility, len(switches)) + b''.join(switches.values())


def restore_display(authored, captured, source_rate, output_rate):
    """The user's display keys and the bridge's baked IK share *one* VMD track."""
    if not authored:
        return captured
    if source_rate not in (30, 60) or output_rate not in (30, 60):
        raise ValueError('不支持的模型表示帧率')
    # Same-rate keys, including deliberately repeated values, keep their ticks.
    # Downsampling a step takes effect at the first representable output time.
    display = {}
    for rec in sorted(authored, key=_property_frame):
        frame = _property_frame(rec)
        display[(frame * output_rate + source_rate - 1) // source_rate] = rec[4]
    baked = {}
    for rec in captured:  # IK updates at the same tick may mention different names.
        baked.setdefault(_property_frame(rec), []).append(rec)
    ticks = display.keys() | baked.keys()
    if min(ticks) > 0 and display[min(display)] == 0:
        ticks.add(0)  # Do not extrapolate the first OFF key backwards.
    visible, switches = 1, {}
    result = []
    for tick in sorted(ticks):
        visible = display.get(tick, visible)
        for rec in baked.get(tick, ()):
            for raw in records(rec[9:], 21):
                switch = bytes(raw)
                switches[switch[:20].partition(b'\0')[0]] = switch
        # MMD readers expect a consistent IK table. Never re-enable a solver
        # from the source VMD on already baked bones.
        result.append(struct.pack('<IBI', tick, visible, len(switches)) + b''.join(switches.values()))
    return result


def native_input(data, source_rate):
    blocks, props = split_character(memoryview(data) if source_rate == 30 else data)
    bone, morph = blocks[:2]
    if not bone:
        raise ValueError('物理烘焙需要含骨骼关键帧的角色动作')
    if any(blocks[2:]):
        # MMD must receive only the character tracks of a mixed file.
        data = b''.join((data[:50], counted(bone, 111), counted(morph, 23), bytes(12),
                         struct.pack('<I', len(props)), *props))
    # MMD 9.32 can crash loading display-only records with zero IK entries,
    # not just a neutral frame zero. Display is restored from the untouched
    # source on publication; the simulator only needs the real IK switches.
    if any(len(rec) == 9 for rec in props):
        last_show = max(_property_frame(rec) for rec in props)
        props = [bytes(rec[:4]) + bytes((1,)) + bytes(rec[5:]) for rec in props if len(rec) > 9]
        if last_show > max((_property_frame(rec) for rec in props), default=0):
            # Deleting the display track must not shorten physics or its tail.
            last_morph = max((t for t, in struct.iter_unpack('<15xI4x', morph)), default=0)
            if last_show > last_morph:
                idx, (last_bone,) = max(enumerate(struct.iter_unpack('<15xI92x', bone)), key=lambda pair: pair[1])
                if last_show > last_bone:
                    held = bytes(bone[idx*111:(idx+1)*111])
                    bone = b''.join((bone, _key_at(held, 15, last_show)))
        data = b''.join((data[:50], counted(bone, 111), counted(morph, 23), bytes(12),
                         struct.pack('<I', len(props)), *props))
    if source_rate == 30:
        return data if len(data) > 54+len(bone) else data + bytes(20)
    bone = half_rate_bones(bone)
    morph = morph_times(morph,source_rate,30)
    pairs = groupby(sorted(props, key=_property_frame), key=lambda rec: (_property_frame(rec)+1)//2)
    events = [_merged_property(tick, group) for tick, group in pairs]
    return data[:50] + counted(bone,111) + counted(morph,23) + bytes(12) + struct.pack('<I',len(events)) + b''.join(events)


def _key_at(record, offset, frame):
    return record[:offset] + struct.pack('<I', frame) + record[offset+4:]


DEFAULT_PREROLL = 120  # 30 fps VMD frames
# Bound the amount of new animation data per bone when cutting sparse output.
_MAX_EXACT_CUT_SAMPLES = 256


def preroll_approach(frames):
    """Frames spent moving from PMX rest into the first pose, before settling."""
    return 3 * frames // 4


def _write_ticks(block, stride, ticks):
    # VMD stores little-endian uint32 frame numbers in otherwise fixed records.
    if sys.byteorder != 'little':
        ticks.byteswap()
    packed = ticks.tobytes()
    for byte in range(4):
        block[15 + byte::stride] = packed[byte::4]


def with_preroll(data, frames, approach=None):
    """Give MMD real simulation ticks before the first delivered pose (30 Hz)."""
    if not frames:
        return data
    if approach is None:
        approach = preroll_approach(frames)
    blocks, props = split_character(memoryview(data))
    if any(blocks[2:]) or not 0 <= approach < frames:
        raise ValueError('Invalid character preroll')
    result = bytearray(data[:50])
    for block, stride in zip(blocks[:2], (111, 23)):
        first = {}
        shifted = bytearray(block)
        ticks = array('I')
        header = '<15sI92x' if stride == 111 else '<15sI4x'
        for index, (name, tick) in enumerate(struct.iter_unpack(header, block)):
            if name not in first or tick < first[name][0]:
                first[name] = tick, index * stride
            ticks.append(tick + frames)
        _write_ticks(shifted, stride, ticks)
        for name, (tick, offset) in first.items():
            rec = bytes(block[offset:offset + stride])
            if stride == 111:
                # Incoming timing on the original first key can be a step or
                # a sharp easing curve. Use a separate linear transition key,
                # preserving every byte of the shifted original recording.
                curve = _linear_interpolation(rec) if tick == 0 else _LINEAR_ON
                neutral = struct.pack('<15sI7f64s', name, 0, 0, 0, 0, 0, 0, 0, 1, curve)
                first_pose = rec[:47] + curve
            else:
                neutral = name + bytes(8)
                first_pose = rec
            if tick:
                shifted.extend(neutral + _key_at(neutral, 15, frames))
            elif approach:
                shifted.extend(neutral + _key_at(first_pose, 15, approach))
            else:
                shifted.extend(_key_at(rec, 15, 0))
        result.extend(struct.pack('<I', len(shifted) // stride))
        result.extend(shifted)
    switches = [rec for rec in props if _property_frame(rec) == 0]
    switches.extend(_key_at(bytes(rec), 0, frames + _property_frame(rec))
                    for rec in sorted(props, key=_property_frame))
    return b''.join((result, bytes(12), struct.pack('<I', len(switches)), *switches))


# Same digest as the optional math helper used by Blender. The worker
# receives bytes only, not Blender objects or user-provided library paths.
DENSE_DIGEST = "2152672333557ac3648066873dbe3b575b91960767bb8a80ca19bcdde9d9454b"

def _sorted_prefix(baked, block, cutoff, trim):
    """Return the same ordered boundary keys as the general VMD walker."""
    import ctypes as ct
    count = len(block)//111
    if not 32768 <= count <= 16000000 or type(baked) is not bytes or not 0 < cutoff <= 0xffffffff:
        return None
    # The split_character header and bounds have already been checked.
    # Binary search only sizes the scratch buffer; the kernel checks every
    # tick against the proposed split, including duplicate/out-of-order keys.
    lo, hi = 0, count
    while lo < hi:
        i = (lo+hi)//2
        if struct.unpack_from('<I',block,i*111+15)[0] < cutoff:
            lo = i+1
        else:
            hi = i
    if lo == 0 or lo == count:
        return None
    bones = bytearray((count-lo)*111)
    edges = (ct.c_uint32 * (32768*2))()
    try:
        total = trim(baked, len(baked), cutoff, lo, (ct.c_char * len(bones)).from_buffer(bones), len(bones), edges, len(edges))
    except (ct.ArgumentError, TypeError, OSError, ValueError):
        return None
    if not 0 < total <= 32768:
        return None
    before, after = {}, {}
    for i in range(total):
        left, right = edges[2*i], edges[2*i+1]
        if not (left < lo <= right <= count):
            return None
        name, tick = struct.unpack_from('<15sI',block,left*111)
        before[name] = tick, left*111
        if right < count:
            stop = struct.unpack_from('<I',block,right*111+15)[0]
            after[name] = stop, right*111, (right-lo)*111
    return bones, before, after


def trimmed_tracks(baked, cutoff, *, trim=None):
    """Return track blocks trimmed in bridge sample units, preserving pose and IK."""
    blocks, props = split_character(memoryview(baked))
    if not cutoff:
        return blocks, props
    block = blocks[0]
    compact = _sorted_prefix(baked, block, cutoff, trim) if trim else None
    if compact is not None:
        bones, before, after = compact
    else:
        before, after = {}, {}
        bones = bytearray()
        shifted_ticks = array('I')
        run_start = 0
        for index, (name, tick) in enumerate(struct.iter_unpack('<15sI92x', block)):
            if tick < cutoff:
                offset = index * 111
                if run_start < offset:
                    bones.extend(block[run_start:offset])
                run_start = offset + 111
                if name not in before or tick > before[name][0]:
                    before[name] = tick, offset
            else:
                if name not in after or tick < after[name][0]:
                    after[name] = tick, index * 111, len(shifted_ticks) * 111
                shifted_ticks.append(tick - cutoff)
        bones.extend(block[run_start:])
        # Copy entire record runs and update only their four timestamp bytes. A
        # dense native recording can contain over a million 111-byte records.
        _write_ticks(bones, 111, shifted_ticks)
    for name, (tick, prev_offset) in before.items():
        if name not in after:
            previous = bytes(block[prev_offset:prev_offset + 111])
            bones.extend(_key_at(previous, 15, 0))
        elif after[name][0] > cutoff:
            stop, next_offset, offset = after[name]
            previous = bytes(block[prev_offset:prev_offset + 111])
            following = bytes(block[next_offset:next_offset + 111])
            position = (cutoff-tick)/(stop-tick)
            bones.extend(_interpolate_bone(previous, following, position, 0))
            # The incoming Bezier belongs to the full original interval. After
            # trimming it, preserve the bridge's remaining integer samples.
            if _has_eased_motion(previous, following):
                if stop-cutoff > _MAX_EXACT_CUT_SAMPLES:
                    bones[offset+47:offset+111] = _right_interpolation(following, position)
                else:
                    bones[offset+47:offset+111] = _linear_interpolation(following)
                    for sample in range(cutoff+1, stop):
                        bones.extend(_interpolate_bone(previous, following, (sample-tick)/(stop-tick), sample-cutoff))

    # IK keyframes can update only a subset of switches. Collect their state
    # through the cut, including any switches already written on the boundary.
    prefix, remaining = [], []
    for rec in sorted(map(bytes, props), key=_property_frame):
        tick = _property_frame(rec)
        if tick > cutoff:
            remaining.append(_key_at(rec, 0, tick-cutoff))
        else:
            prefix.append(rec)
    if prefix:
        remaining.insert(0, _merged_property(0, prefix))
    # The caller reinstates the original sparse morphs. The private bridge
    # handles character motions only, so camera/light/shadow blocks are empty.
    return (memoryview(bones), b'', b'', b'', b''), remaining


def remove_preroll(baked, cutoff):
    if not cutoff:
        return baked
    blocks, props = trimmed_tracks(baked, cutoff)
    bones = blocks[0]
    return b''.join((baked[:50], struct.pack('<I', len(bones)//111), bones, bytes(16),
                     struct.pack('<I', len(props)), *props))
