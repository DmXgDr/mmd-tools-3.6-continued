"""Create the private MMD inputs for a rigid-body VMD capture."""
import struct

from . import Bone, Display, FileReadStream, Header, Joint, Material, Rigid


class IncompatiblePhysics(RuntimeError):
    """MMD 9.32 cannot evaluate a required model feature."""


def _named_header(data):
    """Replace only the two PMX titles so MMD's legacy VMD name comparison is lossless."""
    if len(data) < 17 or data[:4] != b'PMX ' or data[8] != 8 or data[9] not in (0, 1):
        return None
    if data[4:8] not in (struct.pack('<f', 2.0), struct.pack('<f', 2.1)):
        return None
    pos = 17
    for _ in range(2):
        if pos + 4 > len(data):
            return None
        size, = struct.unpack_from('<i', data, pos)
        if not 0 <= size <= len(data) - pos - 4:
            return None
        pos += 4 + size
    title = 'MMDTools'.encode('utf-8' if data[9] else 'utf-16-le')
    field = struct.pack('<i', len(title)) + title
    return data[:17] + field + field, pos


def name_private_copy(path):
    data = path.read_bytes()
    header = _named_header(data)
    if header:
        named, end = header
        if named != data[:end]:
            with path.open('wb') as out:
                out.write(named)
                out.write(memoryview(data)[end:])


def physics_only(path, inspect=None):
    """Keep the exact bone, IK, group/bone morph, display, rigid and joint records."""
    data = path.read_bytes()
    named = _named_header(data)
    if not named:
        return None
    version21 = data[4:8] == struct.pack('<f', 2.1)
    view = memoryview(data)
    with FileReadStream(path) as stream:
        h = Header()
        if version21:
            # The header layout is identical. Enable 2.1 only for this reader.
            h.VERSION = struct.unpack_from('<f', data, 4)[0]
        h.load(stream)
        stream.setHeader(h)
        widths = (h.vertex_index_size, h.texture_index_size, h.material_index_size,
                  h.bone_index_size, h.morph_index_size, h.rigid_index_size)
        if any(width not in (1, 2, 4) for width in widths) or h.additional_uvs > 4:
            return None
        titles = [stream.readStr() for _ in range(4)]
        if inspect is not None:
            inspect.update(title=titles[0], bones=[], spans=[], ends=[], bone_width=h.bone_index_size, rigids=[], joints=[], codec=h.encoding.charset)
        geometry = stream.tell()
        verts = stream.readCount()
        at = stream.tell()
        attributes = 32 + h.additional_uvs * 16
        b = h.bone_index_size
        weights = (b, 2*b + 4, 4*b + 16, 2*b + 40)
        if version21:
            weights += (4*b + 16,)  # QDEF uses the same record size as BDEF4.
        for _ in range(verts):
            at += attributes
            if at >= len(data) or data[at] >= len(weights):
                return None
            at += 1 + weights[data[at]] + 4
        stream.readBytes(at - stream.tell())
        stream.readBytes(stream.readCount() * h.vertex_index_size)
        textures = stream.readCount()
        for _ in range(textures):
            stream.readStr()
        for _ in range(stream.readCount()):
            Material().load(stream, textures)
        bones = stream.tell()
        bone_count = stream.readCount()
        if not bone_count:
            raise IncompatiblePhysics('模型没有可烘焙的骨骼')
        for _ in range(bone_count):
            pos = stream.tell()
            item = Bone()
            item.load(stream)
            if inspect is not None:
                inspect['bones'].append(item)
                inspect['ends'].append(len(named[0])+geometry-named[1]+16+stream.tell()-bones)
                inspect['spans'].append(len(named[0])+geometry-named[1]+16+pos-bones)
        morph_count = stream.readCount()
        output = bytearray(named[0])
        output.extend(view[named[1]:geometry])
        output.extend(bytes(16))  # zero vertices, face indices, textures and materials
        output.extend(view[bones:stream.tell()])
        strides = (h.morph_index_size + 4, h.vertex_index_size + 12, b + 28,
                   *([h.vertex_index_size + 16] * 5), h.material_index_size + 113)
        if version21:
            strides += (h.morph_index_size + 4, h.rigid_index_size + 25)
        unsupported = set()
        for _ in range(morph_count):
            start = stream.tell()
            stream.readStr()
            stream.readStr()
            stream.readByte()
            kind = stream.readByte()
            count_at = stream.tell()
            n = stream.readCount()
            if kind >= len(strides):
                return None
            stream.readBytes(n * strides[kind])
            if kind in (0, 2):  # preserve group and bone morph offsets and indices
                output.extend(view[start:stream.tell()])
            elif kind in (9, 10):
                if n:
                    unsupported.add('翻转表情' if kind == 9 else '刚体冲量表情')
                # An unused, empty slot is representable as an empty group.
                output.extend(view[start:count_at-1])
                output.extend(bytes(5))
            else:
                output.extend(view[start:count_at])
                output.extend(bytes(4))
        tail = stream.tell()
        for section in (Display, Rigid):
            for _ in range(stream.readCount()):
                item = section()
                item.load(stream)
                if inspect is not None and section is Rigid:
                    inspect['rigids'].append(item)
        for _ in range(stream.readCount()):
            joint = Joint()
            joint.load(stream)
            if inspect is not None:
                inspect['joints'].append(joint)
            if joint.mode:
                unsupported.add('扩展关节（类型 %d）' % joint.mode)
        output.extend(view[tail:stream.tell()])
        if version21:
            for _ in range(stream.readCount()):
                stream.readStr()
                stream.readStr()
                # Shape, material, collision settings, solver and material parameters.
                stream.readBytes(125 + h.material_index_size)
                stream.readBytes(stream.readCount() * (h.rigid_index_size + h.vertex_index_size + 1))
                stream.readBytes(stream.readCount() * h.vertex_index_size)
            output[4:8] = struct.pack('<f', 2.0)
        elif len(data) - stream.tell() == 4 and data[-4:] == bytes(4):
            stream.readBytes(4)  # some 2.0 writers append an empty soft-body count
        if unsupported:
            raise IncompatiblePhysics('后台 MMD 9.32 无法计算' + '、'.join(sorted(unsupported)) +
                                      '，请使用该角色的 MMD 版 PMX')
        if stream.tell() != len(data):
            return None  # an unknown extension may depend on vertex indices
        return output
