"""Static PMX solver fields in original bone-index space (never sample the pose)."""
import json
import struct
from .pmx.exporter import bridge_ik_records
from .model import Model

def vec(v):
    return tuple(round(float(x),6) for x in v)

def ik(b):
    if not b.isIK:return None
    return (b.target,b.loopCount,round(b.rotationConstraint,6),
            tuple((k.target, vec(k.minimumAngle) if k.minimumAngle is not None else None,
                   vec(k.maximumAngle) if k.maximumAngle is not None else None) for k in b.ik_links))

def disk_fields(b):
    a=b.additionalTransform
    return dict(order=b.transform_order,after=b.transAfterPhis,
                append=(b.hasAdditionalRotate,b.hasAdditionalLocation,a[0],round(a[1],6)) if a else None,
                axis=vec(b.axis) if b.axis is not None else None,
                axes=(vec(b.localCoordinate.x_axis),vec(b.localCoordinate.z_axis)) if b.localCoordinate else None,
                ik=ik(b))

def live_fields(root,pairs):
    names={p.name:i for i,p in pairs.items()}
    records=bridge_ik_records(root,Model(root).armature(),names)
    result={}
    for i,p in pairs.items():
        m=p.mmd_bone; a=m.has_additional_rotation; t=m.has_additional_location
        result[i]=dict(order=m.transform_order,after=m.transform_after_dynamics,
            append=(a,t,names.get(m.additional_transform_bone,-1),round(m.additional_transform_influence,6)) if a or t else None,
            axis=vec(m.fixed_axis) if m.enabled_fixed_axis else None,
            axes=(vec(m.local_axis_x),vec(m.local_axis_z)) if m.enabled_local_axes else None,ik=ik(records[i]))
    return result

def encoded(v):return json.dumps(v,separators=(',',':'),allow_nan=False)

BASELINE='_bridge_import_solver_v1'
def remember(root,source,pose_bones):
    # Only store lossy round-trip exceptions (e.g. PMX IK iteration clamping).
    pairs={i:p for i,p in enumerate(pose_bones) if p}
    if len(pairs)!=len(source.bones):return
    live=live_fields(root,pairs)
    for i,p in pairs.items():
        raw=disk_fields(source.bones[i])
        diff={k:[v,live[i][k]] for k,v in raw.items() if v!=live[i][k]}
        if diff:p[BASELINE]=encoded(diff)
        elif BASELINE in p:del p[BASELINE]

def changes(root,choice):
    live=live_fields(root,choice.pairs)
    edits={}
    for i,p in choice.pairs.items():
        raw=disk_fields(choice.info['bones'][i]);new=live[i]
        base=json.loads(p.get(BASELINE,'{}'))
        diff={k:v for k,v in new.items() if raw[k]!=v and
              (k not in base or encoded(base[k])!=encoded([raw[k],v]))}
        if diff:edits[i]=diff
    return edits

def bake_record(record,width,codec,name,edits):
    # Rebuild edited sections only. Keep unknown PMX flags, external parents,
    # display endpoints, index widths and every other original byte intact.
    index={1:'<b',2:'<h',4:'<i'}[width]
    def ix(v):return struct.pack(index,v)
    end=4+struct.unpack_from('<i',record)[0]
    pos=end+4+struct.unpack_from('<i',record,end)[0]+12+width
    order,flags=struct.unpack_from('<iH',record,pos)
    at=pos+6+(width if flags&1 else 12)
    tail=record[pos+6:at]
    extras=[]
    for field,mask,size in [('append',0x300,width+4),('axis',0x400,12),('axes',0x800,24),('external',0x2000,4),('ik',0x20,len(record))]:
        stop=min(len(record),at+size) if flags&mask else at
        blob=record[at:stop];at=stop
        if field in edits:
            v=edits[field];flags &= ~mask;blob=b''
            if v is not None:
                flags |= mask
                if field=='append':
                    rot,move,bone,weight=v
                    if bone<0:raise ValueError('追加变形缺少有效的来源骨骼：'+name)
                    flags=(flags&~mask)|(0x100 if rot else 0)|(0x200 if move else 0)
                    blob=ix(bone)+struct.pack('<f',weight)
                elif field=='axis':blob=struct.pack('<3f',*v)
                elif field=='axes':blob=struct.pack('<6f',*v[0],*v[1])
                elif field=='ik':
                    target,loops,angle,links=v
                    blob=ix(target)+struct.pack('<ifi',loops,angle,len(links))
                    for target,lo,hi in links:
                        blob+=ix(target)+(b'\0' if lo is None else b'\1'+struct.pack('<6f',*lo,*hi))
        extras.append(blob)
    if at!=len(record):raise ValueError('无法核对骨骼记录：'+name)
    if 'after' in edits:flags=(flags&~0x1000)|(0x1000 if edits['after'] else 0)
    n=name.encode(codec)
    return struct.pack('<i',len(n))+n+record[end:pos]+struct.pack('<iH',edits.get('order',order),flags)+tail+b''.join(extras)
