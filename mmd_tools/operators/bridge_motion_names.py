"""Normalize input names only on a private copy. All non-name VMD bytes survive."""
from pathlib import Path
import struct
from ..core.vmd import bridge_timing as timing
from .bridge_model import key

def normalize(path, folder, rig, aliases, options, wire=None):
    from .fileio import vmd_bone_mapper
    mapper=vmd_bone_mapper(options.get('bone_mapper','PMX'),options.get('rename_bones',True),
                           options.get('use_underscore',False),options.get('dictionary',''))
    names=mapper(rig.armature()) if mapper else rig.armature().pose.bones
    raw=Path(path).read_bytes()
    blocks, props=timing.split_character(raw)
    private={v:k for k,v in (wire or {}).items()}
    changed=False
    cache={};owners={}
    def mapped(field):
        nonlocal changed
        width=len(field);source=field.partition(b'\0')[0];tag=(width,source)
        if tag in cache:return cache[tag]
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
        if target==name:value=field
        else:
            try:encoded=target.encode('shift_jis')
            except UnicodeError:encoded=None
            if not encoded or len(encoded)>width:
                raise ValueError('改名后的骨骼无法写入 VMD，请缩短名称并使用 MMD 可保存的字符：'+target)
            value=encoded.ljust(width,b'\0');changed=True
        index=(width,value.partition(b'\0')[0])
        if index in owners and owners[index]!=source:raise ValueError('动作含有同一骨骼的新旧两种名称：'+target)
        owners[index]=source;cache[tag]=value
        return value
    frames=bytearray(blocks[0])
    for off in range(0,len(frames),111):frames[off:off+15]=mapped(bytes(frames[off:off+15]))
    outprops=[]
    for prop in props:
        v=bytearray(prop)
        for pos in range(9,len(v),21):v[pos:pos+20]=mapped(bytes(v[pos:pos+20]))
        outprops.append(v)
    if not changed:return Path(path)
    blocks[0]=frames
    out=folder/'names.vmd'
    with out.open('wb') as f:
        f.write(raw[:50])
        for b,stride in zip(blocks,(111,23,61,28,9)):f.write(timing.counted(b,stride))
        f.write(struct.pack('<I',len(props)))
        for b in outprops:f.write(b)
    return out
