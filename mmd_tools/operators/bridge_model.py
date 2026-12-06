"""Resolve a per-character, verified physical input. Never write to a source model."""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import math
import os
import sqlite3
import struct

import bpy
from mathutils import Vector
from ..core import pmx, pmd
from ..core.model import Model
from ..core.pmx.bake_mesh import physics_only, IncompatiblePhysics

class NeedModel(ValueError):
    pass


def absolute(s, root):
    return Path(bpy.path.abspath(str(s),library=root.library)).resolve() if s else None


def bones(root):
    return [p for p in Model(root).armature().pose.bones if not p.is_mmd_shadow_bone]


def key(p):
    return p.mmd_bone.name_j or p.get('mmd_bone_name_j',p.get('name_j',p.name))


def memkey(root):
    project=bpy.data.filepath
    if not project:return None
    rows=sorted((key(b),b.parent.name if b.parent else '',*(round(v,5) for v in b.bone.head_local)) for b in bones(root))
    return sha256(repr((os.path.normcase(project),root.name,rows)).encode()).hexdigest()


def memory(root, path=None):
    k=memkey(root)
    if not k:return
    folder=Path(bpy.utils.user_resource('CONFIG'))/'mmd_tools_public'
    db=folder/'verified_bridge_paths.sqlite3'
    try:
        if path is None and not db.is_file():return
        folder.mkdir(parents=True,exist_ok=True)
        from contextlib import closing
        with closing(sqlite3.connect(str(db),timeout=.5)) as cx, cx:
            cx.execute('create table if not exists paths(k text primary key,path text not null)')
            if path:cx.execute('insert or replace into paths values(?,?)',(k,str(path)))
            else:
                row=cx.execute('select path from paths where k=?',(k,)).fetchone()
                return row[0] if row else None
    except (OSError,sqlite3.Error):
        return


def directories(root):
    """Search source, per-model textures and the project vicinity, not whole drives."""
    seen=set()
    def keep(p):
        if p and p not in seen and p.parent!=p and p.is_dir():
            seen.add(p)
            return [p]
        return []
    p=absolute(root.get('import_folder'),root)
    if dirs:=keep(p):yield dirs
    tex=[]
    for mesh in Model(root).meshes():
        for slot in mesh.material_slots:
            mat=slot.material
            if not mat or not mat.use_nodes:continue
            for n in mat.node_tree.nodes:
                im=getattr(n,'image',None)
                if im and im.filepath:
                    t=Path(bpy.path.abspath(im.filepath,library=im.library or root.library)).resolve().parent
                    tex+=keep(t)
                    if t.name.lower() in ('tex','texture','textures','toon','sph','贴图') or t.parent==p:tex+=keep(t.parent)
    if tex:yield tex
    blend=Path(bpy.data.filepath).parent if bpy.data.filepath else None
    if dirs:=keep(blend):yield dirs
    if blend and blend.is_dir() and blend.parent!=blend:
        group=[]
        for n in (root.name,root.mmd_root.name,'Model','Models','模型'):
            if n and Path(n).name==n:
                group+=keep(blend/n)
                if n in ('Model','Models','模型'):
                    for model in (root.name,root.mmd_root.name):
                        if model and Path(model).name==model:group+=keep(blend/n/model)
        if group:yield group


def library_matches(root,seen):
    import re,time
    prefs=bpy.context.preferences.addons['mmd_tools'].preferences
    directory=absolute(prefs.bridge_model_library,root)
    if not directory or not directory.is_dir():return []
    if directory==directory.parent:raise NeedModel('模型库不能是整个硬盘，请指定角色素材目录')
    names={re.sub(r'\.\d{3}$','',n).casefold() for n in
           (root.name,root.mmd_root.name,Path(root.mmd_root.bridge_model).stem,
            Path(root.get('import_folder','')).name) if n}
    result=[];start=time.monotonic()
    for i,(d,dirs,files) in enumerate(os.walk(directory,followlinks=False)):
        if i>2000 or time.monotonic()-start>2.5:
            raise NeedModel('模型库较大，未能排除同名版本，请指定原模型')
        dirs[:]=[n for n in dirs if not n.startswith('.') and not os.path.islink(os.path.join(d,n))
                 and not os.path.ismount(os.path.join(d,n))]
        folder=Path(d)
        for f in files:
            p=folder/f
            if p.suffix.lower() not in ('.pmx','.pmd') or p in seen:continue
            if p.stem.casefold() in names or folder.name.casefold() in names:
                result.append(p)
                if len(result)>32:raise NeedModel('找到多个同名模型，请指定原模型')
    return result


def complete_for(root,choice):
    rig=Model(root)
    return (len(list(rig.rigidBodies()))>=len(choice.info['rigids']) and
            len(list(rig.joints()))>=len(choice.info['joints']))


def best_source(root,choice,local):
    # Never export an incomplete rig in preference to a verified complete PMX.
    from ..core.bridge_bones import changes
    choice.edits=changes(root,choice)
    if not local:return choice
    if not complete_for(root,choice):
        # Proven fully imported + still valid links: a removed part is a project
        # edit. Without that provenance don't bake a possibly partial old rig.
        return choice.for_scene() if root.get('_bridge_physics_baseline_v1') else choice
    from ..core.bridge_physics_profile import disk_rows,scene_rows,digest
    phys=choice.info
    indices={pb.name:i for i,pb in choice.pairs.items()}
    original=disk_rows(phys['rigids'],phys['joints'])
    current=scene_rows(root,phys['matched_scale'],indices)
    baseline=root.get('_bridge_physics_baseline_v1','')
    if baseline:
        unchanged=baseline==digest(original)+':'+digest(current)
    else:
        unchanged=(original==current or
                   current==disk_rows(phys['rigids'],phys['joints'],import_limits=True))
    return choice if unchanged and not choice.edits else choice.for_scene()


def scene_physics(root):
    rig=Model(root)
    rb=list(rig.rigidBodies()); joints=list(rig.joints())
    expected=root.get('_bridge_physics_counts')
    if not rb:return False
    if (expected and not root.get('_bridge_physics_baseline_v1') and
            (len(rb)<expected[0] or len(joints)<expected[1])):return False
    if not any(x.rigid_body and x.mmd_rigid.type in ('1','2') and x.mmd_rigid.bone for x in rb):return False
    objects=set(rb); arm=rig.armature()
    return (all(x.rigid_body and (not x.mmd_rigid.bone or x.mmd_rigid.bone in arm.pose.bones) for x in rb) and
            all(j.rigid_body_constraint and {j.rigid_body_constraint.object1,j.rigid_body_constraint.object2}<=objects for j in joints))


def match(root, source):
    live=bones(root);disk=source['bones']
    if len(live)!=len(disk) or not live:raise NeedModel('骨骼数量与工程不一致')
    current={key(p):p for p in live}
    if len(current)!=len(live):raise NeedModel('工程中存在重名的 MMD 骨骼，无法可靠回导')
    if len(set(b.name for b in disk))!=len(disk):raise NeedModel('原模型有重名骨骼，无法可靠对应')
    byname={p.name:p for p in live}
    coords=[Vector(b.location).xzy for b in disk]
    if not all(math.isfinite(v) for c in coords for v in c):raise NeedModel('原模型的静置位置无效')
    # Poor name-only guesses must not poison the scale estimate after a name swap.
    from statistics import median
    stored=root.get('mmd932_import_scale')
    scales=[stored] if stored else [root.empty_display_size*.2]
    if not stored:
        for names in (byname,current):
            ratios=[names[b.name].bone.head_local.dot(c)/c.length_squared
                    for b,c in zip(disk,coords) if b.name in names and c.length_squared>1e-6]
            if ratios:scales.append(median(ratios))
    children={}
    for p in live:children.setdefault(p.parent,[]).append(p)
    def solve(scale):
        pairs={};used=set();pending=set(range(len(disk)))
        while pending:
            ready=[i for i in sorted(pending) if disk[i].parent in (-1,None) or disk[i].parent in pairs]
            if not ready:raise NeedModel('骨骼父子关系与工程不一致')
            def candidates(i):
                return [p for p in children.get(pairs.get(disk[i].parent),()) if p not in used and
                        (coords[i]*scale-p.bone.head_local).length<=max(.00001,scale*.025)]
            before=len(pending)
            for by_name in (True,False):
                # Resolve only forced, one-to-one matches in a single round.
                proposed={}
                for i in ready:
                    if i not in pending:continue
                    c=candidates(i)
                    if not c:raise NeedModel('骨骼静置位置或父子关系与工程不一致：'+disk[i].name)
                    if by_name:c=[p for p in c if disk[i].name in (key(p),p.name)]
                    if len(c)==1:proposed.setdefault(c[0],[]).append(i)
                for p,indices in proposed.items():
                    if len(indices)==1:
                        i=indices[0];pairs[i]=p;used.add(p);pending.remove(i)
                if len(pending)<before:break
            if before==len(pending):raise NeedModel('无法唯一对应骨骼：'+'、'.join(disk[i].name for i in ready[:5]))
        return pairs
    found=None;error='骨架比例不一致'
    for scale in dict.fromkeys(scales):
        if not math.isfinite(scale) or scale<=0:continue
        try:match_pairs=solve(scale)
        except NeedModel as e:error=str(e);continue
        if found and found[0]!=match_pairs:raise NeedModel('骨架比例与骨骼对应不唯一')
        if not found:found=(match_pairs,scale)
    if not found:raise NeedModel(error)
    pairs,scale=found

    if not any(r.mode in (1,2) and r.bone is not None and 0<=r.bone<len(disk) for r in source['rigids']):
        raise NeedModel('文件没有可驱动骨骼的动态刚体')
    if any(r.bone not in (-1,None) and not 0<=r.bone<len(disk) for r in source['rigids']):
        raise NeedModel('刚体绑定的骨骼无效')
    if any(any(i is None or not 0<=i<len(source['rigids']) for i in (j.src_rigid,j.dest_rigid)) for j in source['joints']):
        raise NeedModel('关节引用的刚体无效')
    source['matched_scale']=scale
    return pairs


@dataclass
class Choice:
    path: object=None
    data: object=None
    info: object=None
    pairs: object=None
    edits: object=None

    def for_scene(self):
        # Keep verified old names to translate incoming VMDs even when using the
        # edited scene physics. Never pass the disk model to the worker here.
        return Choice(info=self.info,pairs=self.pairs)


def examine(root,path,folder):
    if not path or not path.is_file() or path.suffix.lower() not in ('.pmx','.pmd'):raise NeedModel('没有找到原模型')
    try:
        src=path
        if path.suffix.lower()=='.pmd':
            from ..core.pmd.importer import import_pmd_to_pmx
            src=folder/'converted.pmx';pmx.save(str(src),import_pmd_to_pmx(str(path)))
        info={}
        data=physics_only(src,info)
        if not data:raise NeedModel('模型格式无法安全核对')
        pairs=match(root,info)
        return Choice(path,data,info,pairs)
    except NeedModel:raise
    except (OSError,ValueError,RuntimeError,IndexError,struct.error,pmx.InvalidFileError,pmx.UnsupportedVersionError,pmd.InvalidFileError,pmd.UnsupportedVersionError) as e:
        raise NeedModel('无法读取模型：'+str(e)) from e


def resolve(root, folder, explicit=None):
    bpy.context.view_layer.update()
    local=scene_physics(root)
    if explicit:return best_source(root,examine(root,absolute(explicit,root),folder),local)
    seen=set();reason=''
    for s in (root.mmd_root.bridge_model,memory(root)):
        p=absolute(s,root)
        if not p or p in seen:continue
        seen.add(p)
        try:
            c=examine(root,p,folder)
            return best_source(root,c,local)
        except NeedModel as e:reason=str(e)
    from itertools import chain
    for dirs in chain(directories(root),(None,)):
        # A self-contained imported rig needs no slow library search to bake.
        if dirs is None and local and root.get('_bridge_physics_baseline_v1'):
            return Choice()
        try:candidates=library_matches(root,seen) if dirs is None else []
        except NeedModel:
            if local:return Choice()
            raise
        for d in dirs or ():
            try:
                for p in d.iterdir():
                    if p.suffix.lower() in ('.pmx','.pmd') and p not in seen and p.is_file():
                        candidates.append(p);seen.add(p)
                        if len(candidates)>32:
                            if local:return Choice()
                            raise NeedModel('这个目录里模型较多，请指定原模型')
            except OSError:continue
        winner=None;digest=None;ambiguous=False;enough=local;common_names=True
        for p in candidates:
            try:choice=examine(root,p,folder)
            except NeedModel as e:reason=str(e);continue
            # A shared standard skeleton alone does not identify another outfit.
            if (choice.info['title'] not in (root.mmd_root.name,root.name) and
                p.stem.casefold()!=root.name.casefold() and
                not (root.mmd_root.bridge_model and p.name.casefold()==Path(root.mmd_root.bridge_model).name.casefold())):
                reason='骨架相符，但模型名称不同，请手动确认来源'
                continue
            h=sha256(choice.data).digest()
            enough=enough and (bool(root.get('_bridge_physics_baseline_v1')) or complete_for(root,choice))
            if winner and digest!=h:
                ambiguous=True
                common_names=common_names and source_aliases(winner)==source_aliases(choice)
            if not winner:winner=choice;digest=h
        if ambiguous:
            if enough:return winner.for_scene() if common_names else Choice()
            raise NeedModel('有多个模型的骨架与工程相符；请选择要使用的版本')
        if winner:return best_source(root,winner,local)
    if local:return Choice()
    raise NeedModel((reason+'；' if reason else '')+'工程里没有可用的完整物理；请选择带物理的原 PMX / PMD')


def wire_names(root,choice):
    # The VMD bone field is 15 Shift-JIS bytes. Use the original name whenever
    # possible; otherwise use a reversible private name, not a lossy truncation.
    poses=bones(root)
    def fits(n):
        try:return bool(n) and '\0' not in n and len(n.encode('shift_jis'))<=15
        except UnicodeEncodeError:return False
    occupied={key(p) for p in poses}
    if len(occupied)!=len(poses):raise ValueError('角色含重名的 MMD 骨骼，无法可靠回导')
    old={p.name:choice.info['bones'][i].name for i,p in (choice.pairs or {}).items()}
    result={};serial=0
    for p in sorted(poses,key=key):
        target=key(p)
        if fits(target):continue
        alias=old.get(p.name)
        while not fits(alias) or alias in occupied:
            serial+=1;alias='MB%07d'%serial
        result[alias]=target;occupied.add(alias)
    return result


class _Aliases(dict):
    pass


def source_aliases(choice):
    aliases=_Aliases()
    renames={}
    for i,p in (choice.pairs or {}).items():
        target=key(p)
        original=choice.info['bones'][i].name
        if original!=target:renames[original]=target
        for source in (original,p.name,target):
            aliases.setdefault(source,set()).add(target)
            short=source.encode('shift_jis','replace')[:15].decode('shift_jis','replace')
            aliases.setdefault(short,set()).add(target)
    # A verified A->B->A permutation is NOT the same as an ambiguous
    # truncation or an unrelated historical alias. Only the former can
    # safely defer to the active importer's current-name convention.
    aliases.cycles=set();visited=set()
    for start in renames:
        path=set();n=start
        while n in renames and n not in visited and n not in path:
            path.add(n);n=renames[n]
        if n==start:
            aliases.cycles.update(k for k in path if aliases[k]=={k,renames[k]})
        visited.update(path)
    return aliases


def prepare(choice,folder,wire=None):
    from ..core.bridge_bones import bake_record
    data=choice.data;meta=choice.info;codec=meta['codec'];edits=choice.edits or {}
    aliases=source_aliases(choice)
    private_names={v:k for k,v in (wire or {}).items()}
    chunks=[];offset=0
    for i,b in enumerate(meta['bones']):
        target=key(choice.pairs[i]);target=private_names.get(target,target)
        if b.name!=target or i in edits:
            pos,end=meta['spans'][i],meta['ends'][i]
            n,=struct.unpack_from('<i',data,pos)
            if data[pos+4:pos+4+n].decode(codec)!=b.name:raise ValueError('无法核对骨骼：'+b.name)
            chunks.extend((memoryview(data)[offset:pos],bake_record(data[pos:end],meta['bone_width'],codec,target,edits.get(i,{}))))
            offset=end
    path=folder/'verified.pmx'
    with path.open('wb') as f:
        for chunk in chunks:f.write(chunk)
        f.write(memoryview(data)[offset:])
    return path,aliases
