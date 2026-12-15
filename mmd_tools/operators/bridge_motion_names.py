"""Normalize input names only on a private copy. All non-name VMD bytes survive."""
from pathlib import Path
import struct
from ..core.vmd import bridge_timing as timing
from .bridge_model import key

_BONE = struct.Struct('<15s96x')


def normalize(path, folder, rig, aliases, options, wire=None, *, raw=None, require_match=False):
    """Validate names once per track. Only make a writable copy for a rename."""
    from .fileio import vmd_bone_mapper
    mapper=vmd_bone_mapper(options.get('bone_mapper','PMX'),options.get('rename_bones',True),
                           options.get('use_underscore',False),options.get('dictionary',''))
    names=mapper(rig.armature()) if mapper else rig.armature().pose.bones
    if raw is None:
        raw = Path(path).read_bytes()
    try:
        blocks, props = timing.split_character(memoryview(raw))
    except struct.error as exc:
        raise ValueError('VMD 动画段不完整') from exc
    private={v:k for k,v in (wire or {}).items()}
    cache={};owners={}
    def mapped(field):
        width=len(field);source=field.partition(b'\0')[0];tag=(width,source)
        if tag in cache:
            return cache[tag] or field
        name=source.decode('shift_jis','replace')
        p=names.get(name)
        choices=aliases.get(name,())
        # Exactly as in a normal VMD import: the explicitly selected mapper
        # owns exact live names. Historical aliases are fallback names only.
        exact_swap = p and name in getattr(aliases,'cycles',()) and key(p) in choices
        if not exact_swap and (len(choices)>1 or (p and choices and key(p) not in choices)):
            raise ValueError('动作中的骨骼名对应多个骨骼：'+name)
        target=key(p) if p else next(iter(choices),name)
        target=private.get(target,target)
        if target==name:value=None
        else:
            try:encoded=target.encode('shift_jis')
            except UnicodeError:encoded=None
            if not encoded or len(encoded)>width:
                raise ValueError('改名后的骨骼无法写入 VMD，请缩短名称并使用 MMD 可保存的字符：'+target)
            value=encoded.ljust(width,b'\0')
        index=(width,(value or field).partition(b'\0')[0])
        if index in owners and owners[index]!=source:raise ValueError('动作含有同一骨骼的新旧两种名称：'+target)
        owners[index]=source;cache[tag]=value
        return value or field

    # Repeated keys share a 15-byte name. Do not decode or slice the
    # remaining 96 bytes per frame, nor instantiate a second VMDImporter.
    fields = dict.fromkeys(_BONE.iter_unpack(blocks[0]))
    remap = {}
    for field, in fields:
        target = mapped(field)
        if target != field:
            remap[field] = target
    if require_match:
        from .fileio import bridge_wire_mapper
        from ..utils import makePmxBoneMap
        from ..core.vmd.importer import bone_targets
        lookup = bridge_wire_mapper(wire) if wire else makePmxBoneMap
        bones = bone_targets(rig.armature(), lookup, options.get('use_mirror', False))
        if not any(bones.get(remap.get(field, field).partition(b'\0')[0].decode('shift_jis', 'replace')) is not None
                   for field, in fields):
            raise ValueError('原 VMD 中没有匹配该角色的骨骼动作')

    # Patch offsets in the original layout, including optional/truncated-at-
    # section-boundary VMDs, IK records and any private trailing metadata.
    result = None
    if remap:
        result = bytearray(raw)
        offset = 54
        for field, in _BONE.iter_unpack(blocks[0]):
            target = remap.get(field)
            if target is not None:
                result[offset:offset + 15] = target
            offset += _BONE.size
    offset = 50 + sum(4 + len(block) for block in blocks) + 4
    for prop in props:
        for pos in range(9, len(prop), 21):
            field = bytes(prop[pos:pos + 20])
            target = mapped(field)
            if target != field:
                if result is None:
                    result = bytearray(raw)
                result[offset + pos:offset + pos + 20] = target
        offset += len(prop)
    if result is None:
        return Path(path)
    out = folder / 'names.vmd'
    out.write_bytes(result)
    return out
