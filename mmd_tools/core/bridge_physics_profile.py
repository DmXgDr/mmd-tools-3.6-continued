"""Comparable PMX physics data, in model rest space, independent of scene placement."""
from hashlib import sha256
from mathutils import Euler, Vector
from .model import Model

# Round at the boundary (PMX and RNA store floats at different precisions).
def q(value):
    return round(float(value),4) or 0.0

def vec(v):
    return tuple(map(q,v))

def rotation(quat):
    # Euler wraps and q / -q represent the same rotation.
    return vec(v for row in quat.to_matrix() for v in row)

def shape_size(kind,v):
    return vec(tuple(v)[:(1,3,2)[kind]])

def profile(rigids,joints):
    # Joint endpoints refer to rigid descriptors, not incidental list order.
    return (tuple(sorted(rigids)),tuple(sorted(joints)))

def disk_rows(rigids,joints,*,import_limits=False):
    if import_limits:
        import bpy
        rna=bpy.types.RigidBodyObject.bl_rna.properties
        limits=[(rna[n].hard_min,rna[n].hard_max) for n in
                ('mass','friction','restitution','linear_damping','angular_damping')]
    bodies=[]
    for r in rigids:
        kind=r.type
        rb=(r.mass,r.friction,r.bounce,r.velocity_attenuation,r.rotation_attenuation)
        if import_limits:rb=tuple(min(hi,max(lo,v)) for v,(lo,hi) in zip(rb,limits))
        bodies.append((r.name, -1 if r.bone is None else r.bone,r.mode,kind,
            shape_size(kind,r.size),vec(r.location),rotation(Euler(-Vector(r.rotation).xzy,'YXZ').to_quaternion()),
            r.collision_group_number,r.collision_group_mask,*vec(rb)))
    rows=[]
    for j in joints:
        rows.append((j.name,bodies[j.src_rigid],bodies[j.dest_rigid],vec(j.location),
            rotation(Euler(-Vector(j.rotation).xzy,'YXZ').to_quaternion()),
            vec(j.minimum_location),vec(j.maximum_location),vec(j.minimum_rotation),vec(j.maximum_rotation),
            vec(j.spring_constant),vec(j.spring_rotation_constant)))
    return profile(bodies,rows)

def scene_rows(root,scale,indices):
    rig=Model(root)
    bodies={};joints=[]
    origin=root.matrix_world.inverted_safe()
    def transform(o):
        t,r,s=(origin @ o.matrix_world).decompose()
        return vec(t.xzy/scale),rotation(r),sum(s)/(3*scale)
    for o in rig.rigidBodies():
        loc,rot,size=transform(o)
        m=o.mmd_rigid;rb=o.rigid_body
        kind=('SPHERE','BOX','CAPSULE').index(m.shape)
        v=Vector(m.size)*size
        mask=sum(1<<i for i,skip in enumerate(m.collision_group_mask) if not skip)
        bodies[o]=(m.name_j,indices.get(m.bone,-1),int(m.type),kind,
            shape_size(kind,v.xzy if kind==1 else v),loc,rot,
            m.collision_group_number,mask,q(rb.mass),q(rb.friction),q(rb.restitution),
            q(rb.linear_damping),q(rb.angular_damping))
    for o in rig.joints():
        loc,rot,size=transform(o)
        c=o.rigid_body_constraint;m=o.mmd_joint
        def limits(kind,end,factor):
            return vec(getattr(c,'limit_%s_%s_%s'%(kind,a,end))*factor for a in 'xzy')
        joints.append((m.name_j,bodies[c.object1],bodies[c.object2],loc,rot,
            limits('lin','lower',size),limits('lin','upper',size),limits('ang','upper',-1),
            limits('ang','lower',-1),vec(Vector(m.spring_linear).xzy),vec(Vector(m.spring_angular).xzy)))
    return profile(bodies.values(),joints)

def digest(rows):
    return sha256(repr(rows).encode('utf8')).hexdigest()

def record_import(root,source,pose_bones,scale):
    # Capture the *actual* imported values too: Blender clamps some PMX values.
    # Failure to sample optional provenance must not break PMX import.
    import bpy,logging
    try:
        rig=Model(root)
        if (not source.rigids or len(list(rig.rigidBodies()))!=len(source.rigids) or
                len(list(rig.joints()))!=len(source.joints)):return
        bpy.context.view_layer.update()
        indices={p.name:i for i,p in enumerate(pose_bones) if p}
        raw=digest(disk_rows(source.rigids,source.joints))
        local=digest(scene_rows(root,scale,indices))
        root['_bridge_physics_baseline_v1']=raw+':'+local
    except (AttributeError,KeyError,TypeError,ValueError,IndexError,RuntimeError):
        logging.debug('No bridge physics baseline; direct comparison will be used',exc_info=True)
